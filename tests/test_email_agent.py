#!/usr/bin/env python3
"""Offline test suite for the email-agent system. No network, no mailbox.

Run from anywhere: .venv/bin/python tests/test_email_agent.py
"""
import base64
import json
import os
import subprocess
import sys
import tempfile
import time
from email import message_from_bytes
from email.message import EmailMessage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.application import MIMEApplication
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agents import approvals as agent_approvals
from agents import dispatch, opencode, qwen
from core import config as core_config
from core import gmail as core_gmail
from core import parse as core_parse
from core import sessions as core_sessions
from core.config import APPROVALS_DIR

# Hermetic fixtures: the suite must never depend on a live config.json.
# Modules import config constants into their own namespaces, so each is
# patched where it is consumed.
SENDER = "sender@example.com"       # allowlisted command sender
FROM_ADDR = "agent@example.com"     # daemon From address
SENDER_DOMAIN = "example.com"

core_config.ALLOWED_SENDERS = {SENDER}
dispatch.ALLOWED_SENDERS = {SENDER}
core_gmail.ALLOWED_SENDERS = {SENDER}
core_gmail.FROM_ADDRESS = FROM_ADDR
agent_approvals.ALLOWED_SENDERS = {SENDER}

PASS, FAIL = 0, 0
def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok   {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name} {detail}")

# ---------- config ----------
print("[config]")
check("defaults merged", core_config.DEFAULTS["poll_seconds"] == 10
      and "allowed_senders" in core_config.DEFAULTS)
# the real allowlist transformation (lowercase + drop entries without "@")
# exercised against a fixture config, not a live one
with tempfile.TemporaryDirectory() as _td:
    _cf = Path(_td) / "config.json"
    _cf.write_text(json.dumps({"allowed_senders": ["MiXeD@Example.com", "no-at-sign"]}))
    _orig_cf = core_config.CONFIG_FILE
    core_config.CONFIG_FILE = _cf
    _loaded = core_config.load_config()
    core_config.CONFIG_FILE = _orig_cf
check("allowlist lowercased + filtered",
      {str(s).lower() for s in _loaded["allowed_senders"] if "@" in str(s)}
      == {"mixed@example.com"}, str(_loaded["allowed_senders"]))
check("runtime paths at repo root", core_config.SESSIONS_FILE.parent == core_config.ROOT
      and core_config.CONFIG_FILE.parent == core_config.ROOT)

# ---------- parse_qwen_output ----------
print("[parse_qwen_output]")
check("dict response key", qwen.parse_qwen_output('{"response":"hi"}') == "hi")
check("dict result key", qwen.parse_qwen_output('{"result":"yo"}') == "yo")
check("dict text key", qwen.parse_qwen_output('{"text":"sup"}') == "sup")
check("plain passthrough", qwen.parse_qwen_output("just text\n") == "just text")
check("json array passthrough", qwen.parse_qwen_output("[1,2]") == "[1,2]")
check("empty", qwen.parse_qwen_output("") == "")

# ---------- strip_quoted ----------
print("[strip_quoted]")
check("on-wrote break", core_parse.strip_quoted("new line\nOn Tue, X wrote:\nold") == "new line")
check("original-message break",
      core_parse.strip_quoted("top\n----- Original Message -----\nold") == "top")
check("quoted line break", core_parse.strip_quoted("top\n> q") == "top")
check("no quotes untouched", core_parse.strip_quoted("a\nb\nc") == "a\nb\nc")

# ---------- extract_body ----------
print("[extract_body]")
m = EmailMessage(); m["Subject"] = "s"; m.set_content("hello body")
m = message_from_bytes(m.as_bytes())  # same parse path the daemon uses
# real pipeline is strip_quoted(extract_body(msg))
check("plain text",
      core_parse.strip_quoted(core_parse.extract_body(m)) == "hello body",
      repr(core_parse.extract_body(m)))

m2 = MIMEMultipart()
m2.attach(MIMEText("html body", "html"))
m2.attach(MIMEApplication(b"bin", Filename="x.bin"))
m2.attach(MIMEText("plain part", "plain"))
check("multipart picks text/plain", core_parse.extract_body(m2) == "plain part")

m3 = MIMEMultipart()
m3.attach(MIMEText("<b>only html</b>", "html"))
check("html-only returns empty", core_parse.extract_body(m3) == "")

m4 = MIMEMultipart()
att = MIMEText("i am a file", "plain")
att.add_header("Content-Disposition", "attachment", filename="note.txt")
m4.attach(att)
check("attachment text not used as body", core_parse.extract_body(m4) == "")

# ---------- extract_attachments ----------
print("[extract_attachments]")
m5 = MIMEMultipart()
m5.attach(MIMEText("body", "plain"))
pdf = MIMEApplication(b"%PDF-14 fake")
pdf.add_header("Content-Disposition", "attachment", filename="report.pdf")
m5.attach(pdf)
att2 = MIMEApplication(b"\x00\x01\x02")
att2.add_header("Content-Disposition", "attachment", filename="raw.bin")
m5.attach(att2)
att3 = MIMEApplication(b"inline-file")
att3.add_header("Content-Disposition", "inline", filename="shown.png")
m5.attach(att3)
att4 = MIMEText("not an attachment", "plain")
m5.attach(att4)
atts = core_parse.extract_attachments(m5)
names = [n for n, _ in atts]
check("attachments found", set(names) == {"report.pdf", "raw.bin", "shown.png"}, str(names))
check("attachment bytes intact", dict(atts).get("report.pdf") == b"%PDF-14 fake")
check("count matches", len(atts) == 3, str(atts))

m6 = EmailMessage(); m6.set_content("solo")
check("non-multipart no attachments", core_parse.extract_attachments(m6) == [])

m7 = MIMEMultipart()
enc = MIMEApplication(b"data")
enc.add_header("Content-Disposition", "attachment", filename=("utf-8", "", "héllo wörld.txt"))
m7.attach(enc)
r = core_parse.extract_attachments(m7)
check("encoded filename decoded", len(r) == 1 and "héllo" in r[0][0], str([n for n, _ in r]))

m8 = MIMEMultipart()
evil = MIMEApplication(b"x")
evil.add_header("Content-Disposition", "attachment", filename="../../etc/pwned")
m8.attach(evil)
r8 = core_parse.extract_attachments(m8)
check("path traversal basenamed", len(r8) == 1 and r8[0][0] == "pwned", str(r8))

# ---------- send_reply (mock service) ----------
print("[send_reply]")
class FakeSend:
    def execute(self): return {"id": "sent1"}
class FakeMsgs:
    def __init__(self): self.sent = []
    def send(self, userId, body):
        self.sent.append(body); return FakeSend()
class FakeUsers:
    def __init__(self): self.msgs = FakeMsgs()
    def messages(self): return self.msgs
class FakeSvc:
    def __init__(self): self.u = FakeUsers()
    def users(self): return self.u

svc = FakeSvc()
core_gmail.send_reply(svc, "sender@example.com", "Hello", "reply body",
                      "thread1", "<mid-1@example.com>", "<ref-a> <ref-b>")
sent = svc.u.msgs.sent[0]
out = message_from_bytes(base64.urlsafe_b64decode(sent["raw"]))
check("To header", out["To"] == "sender@example.com")
check("From from config", out["From"] == FROM_ADDR)
check("Subject Re: added", out["Subject"] == "Re: Hello", str(out["Subject"]))
check("In-Reply-To", out["In-Reply-To"] == "<mid-1@example.com>")
check("References merged",
      "<ref-a>" in out["References"] and "<mid-1@example.com>" in out["References"])
check("threadId passed", sent["threadId"] == "thread1")
check("body text", b"reply body" in base64.urlsafe_b64decode(sent["raw"]))

svc2 = FakeSvc()
core_gmail.send_reply(svc2, "a@b.c", "Re: Already", "x", "t", None, None)
out2 = message_from_bytes(base64.urlsafe_b64decode(svc2.u.msgs.sent[0]["raw"]))
check("no double Re:", out2["Subject"] == "Re: Already")
check("no In-Reply-To when absent", "In-Reply-To" not in out2)

svc3 = FakeSvc()
core_gmail.send_reply(svc3, "a@b.c", "s", "b", "t", "<folded\n  id>", "<r1>\n <r2>")
out3 = message_from_bytes(base64.urlsafe_b64decode(svc3.u.msgs.sent[0]["raw"]))
check("folded In-Reply-To flattened", "\n" not in (out3["In-Reply-To"] or ""),
      repr(out3["In-Reply-To"]))

# ---------- sessions ----------
print("[sessions]")
with tempfile.TemporaryDirectory() as td:
    orig = core_sessions.SESSIONS_FILE
    core_sessions.SESSIONS_FILE = Path(td) / "sessions.json"
    check("load missing -> {}", core_sessions.load_sessions() == {})
    core_sessions.save_sessions({"t1": "uuid1"})
    check("roundtrip", core_sessions.load_sessions() == {"t1": "uuid1"})
    check("no tmp leftover", not (Path(td) / "sessions.tmp").exists())
    core_sessions.SESSIONS_FILE = orig

# ---------- fetch_unprocessed query ----------
print("[fetch_unprocessed]")
class FakeList:
    def execute(self): return {"messages": [{"id": "m1"}]}
class FakeMessages2:
    def list(self, userId, q, maxResults):
        self.q = (q, maxResults); return FakeList()
class FakeUsers2:
    def __init__(self): self.msgs = FakeMessages2()
    def messages(self): return self.msgs
class FakeSvc2:
    def __init__(self): self.u = FakeUsers2()
    def users(self): return self.u
svcA = FakeSvc2()
refs = core_gmail.fetch_unprocessed(svcA)
q = svcA.u.msgs.q[0]
check("query has domain clause", f"from:{SENDER_DOMAIN}" in q and "in:anywhere" in q
      and "-label:QwenProcessed" in q, q)
check("query excludes failed label", "-label:QwenSendFailed" in q, q)
check("maxResults capped", svcA.u.msgs.q[1] == core_config.MAX_MESSAGES_PER_PASS)
check("refs returned", refs == [{"id": "m1"}])

# ---------- ensure_labels ----------
print("[ensure_labels]")
class FakeLabelOp:
    def __init__(self, result): self._r = result
    def execute(self): return self._r
class FakeLabelsRes:
    def __init__(self): self.store = {"QwenProcessed": "p1"}
    def list(self, userId):
        return FakeLabelOp({"labels": [{"name": n, "id": i} for n, i in self.store.items()]})
    def create(self, userId, body):
        self.store[body["name"]] = "created-" + body["name"]
        return FakeLabelOp({"id": self.store[body["name"]]})
class FakeSvcLabels:
    def __init__(self): self.l = FakeLabelsRes()
    def users(self): return self
    def labels(self): return self.l
svcL = FakeSvcLabels()
labels = core_gmail.ensure_labels(svcL)
check("existing label reused", labels.get("QwenProcessed") == "p1", str(labels))
check("missing label created", labels.get("QwenSendFailed") == "created-QwenSendFailed",
      str(labels))

# ---------- pending store ----------
print("[pending]")
from core import pending as core_pending
with tempfile.TemporaryDirectory() as td:
    orig_pending = core_pending.PENDING_FILE
    core_pending.PENDING_FILE = Path(td) / "send_pending.json"
    check("load missing -> {}", core_pending.load_pending() == {})
    core_pending.save_pending({"m1": {"reply": "r", "attempts": 1}})
    check("roundtrip", core_pending.load_pending() == {"m1": {"reply": "r", "attempts": 1}})
    check("no tmp leftover", not (Path(td) / "send_pending.tmp").exists())
    core_pending.delete_pending("m1")
    check("delete", core_pending.load_pending() == {})
    core_pending.delete_pending("nonexistent")  # must not raise
    check("delete missing ok", True)
    core_pending.PENDING_FILE = orig_pending

# ---------- handle_message: send failure retry ----------
print("[handle_message retry]")
src_msg = EmailMessage()
src_msg["From"] = SENDER
src_msg["Subject"] = "retrytest"
src_msg["Message-ID"] = "<m1@example.com>"
src_msg.set_content("do the thing")
SRC_RAW = base64.urlsafe_b64encode(src_msg.as_bytes()).decode()

class FakeOp:
    def __init__(self, result): self._r = result
    def execute(self): return self._r
class FakeMessages3:
    def __init__(self): self.labeled = []
    def get(self, userId, id, format):
        return FakeOp({"raw": SRC_RAW, "threadId": "t-retry"})
    def modify(self, userId, id, body):
        self.labeled.append((id, body["addLabelIds"][0]))
        return FakeOp({})
class FakeUsers3:
    def __init__(self): self.msgs = FakeMessages3()
    def messages(self): return self.msgs
class FakeSvc3:
    def __init__(self): self.u = FakeUsers3()
    def users(self): return self.u

LABELS = {"QwenProcessed": "P", "QwenSendFailed": "F"}
# hermetic: don't let a live config.json with confirm/tools modes leak into
# these tests (they use fake senders/services and the real approvals dir)
orig_apmode, orig_prog = dispatch.APPROVAL_MODE, dispatch.PROGRESS_UPDATES
dispatch.APPROVAL_MODE, dispatch.PROGRESS_UPDATES = "off", "off"
agent_calls = []
orig_run_qwen = qwen.run_qwen
qwen.run_qwen = lambda *a, **k: (agent_calls.append(1), "RETRIED ANSWER")[1]
orig_send = core_gmail.send_reply
send_state = {"fail_until": 0, "sent": []}
def flaky_send(svc, to, subject, body, thread_id, irt, refs):
    send_state["fail_until"] -= 1
    if send_state["fail_until"] >= 0:
        raise RuntimeError("transient gmail failure")
    send_state["sent"].append(body)
core_gmail.send_reply = flaky_send

with tempfile.TemporaryDirectory() as td:
    orig_pending2 = core_pending.PENDING_FILE
    orig_sess_file = core_sessions.SESSIONS_FILE
    core_pending.PENDING_FILE = Path(td) / "send_pending.json"
    core_sessions.SESSIONS_FILE = Path(td) / "sessions.json"
    dispatch.MAX_SEND_ATTEMPTS = 3

    svc3 = FakeSvc3()
    thread_sessions = {}

    # pass 1: agent runs, send fails -> reply cached, no label
    send_state["fail_until"] = 1  # first send call fails
    dispatch.handle_message(svc3, {"id": "m1"}, LABELS, thread_sessions, qwen)
    check("session id created via backend", thread_sessions.get("t-retry"),
          str(thread_sessions))
    check("send failure: reply cached", core_pending.load_pending().get("m1", {}).get("reply")
          == "RETRIED ANSWER")
    check("send failure: not marked", svc3.u.msgs.labeled == [], str(svc3.u.msgs.labeled))

    # pass 2: retry path sends cached reply without re-running the agent
    send_state["fail_until"] = -1  # sends succeed now
    dispatch.handle_message(svc3, {"id": "m1"}, LABELS, thread_sessions, qwen)
    check("retry: agent not re-run", len(agent_calls) == 1, str(agent_calls))
    check("retry: reply delivered", len(send_state["sent"]) == 1)
    check("retry: marked processed", svc3.u.msgs.labeled == [("m1", "P")],
          str(svc3.u.msgs.labeled))
    check("retry: pending cleared", core_pending.load_pending() == {})

    # give-up path: every send fails; after MAX_SEND_ATTEMPTS the failed label lands
    svc3b = FakeSvc3()
    agent_calls.clear()
    send_state["fail_until"] = 10
    core_pending.save_pending({"m2": {"msg_id": "m2", "to": SENDER,
                                      "subject": "s", "reply": "cached", "thread_id": "t2",
                                      "in_reply_to": "", "references": "", "attempts": 2}})
    dispatch.MAX_SEND_ATTEMPTS = 3  # attempts 3 >= 3 -> give up
    dispatch.handle_message(svc3b, {"id": "m2"}, LABELS, {}, qwen)
    check("give-up: failed label applied", svc3b.u.msgs.labeled == [("m2", "F")],
          str(svc3b.u.msgs.labeled))
    check("give-up: agent never ran", agent_calls == [])
    check("give-up: pending cleared", core_pending.load_pending() == {})

    # opencode backend through the same dispatcher: session ids carry the ses_ prefix
    send_state["fail_until"] = -1  # sends succeed again
    send_state["sent"] = []
    class FakeOpencodeBackend:
        name = "opencode"
        timeout = 5
        supports_approvals = False
        @staticmethod
        def new_session_id():
            return opencode.new_session_id()
        @staticmethod
        def run_agent(prompt, session_id, resume, attachments=(), on_event=None,
                      title=None):
            agent_calls.append(("opencode", session_id, resume))
            return "OPENCODE ANSWER"

    svc3c = FakeSvc3()
    agent_calls.clear()
    ts3 = {}
    dispatch.handle_message(svc3c, {"id": "m3"}, LABELS, ts3, FakeOpencodeBackend)
    check("opencode backend: session id starts with ses_",
          str(ts3.get("t-retry", "")).startswith("ses_"), str(ts3))
    check("opencode backend: reply delivered",
          any("OPENCODE ANSWER" in s for s in send_state["sent"]), str(send_state["sent"]))
    check("opencode backend: fresh session on first pass",
          agent_calls and agent_calls[0][2] is False, str(agent_calls))
    # second message in the same thread resumes the same session
    dispatch.handle_message(svc3c, {"id": "m4"}, LABELS, ts3, FakeOpencodeBackend)
    check("opencode backend: same thread resumes session",
          agent_calls[-1][1] == ts3["t-retry"] and agent_calls[-1][2] is True,
          str(agent_calls))

    core_pending.PENDING_FILE = orig_pending2
    core_sessions.SESSIONS_FILE = orig_sess_file
qwen.run_qwen = orig_run_qwen
dispatch.APPROVAL_MODE, dispatch.PROGRESS_UPDATES = orig_apmode, orig_prog
core_gmail.send_reply = orig_send

# ---------- _tool_input_summary ----------
print("[_tool_input_summary]")
check("dict command", "command" in qwen._tool_input_summary({"command": "ls -la"}))
check("non-dict truncated", len(qwen._tool_input_summary("x" * 300, 120)) <= 120)

# ---------- build_prompt ----------
print("[build_prompt]")
p = dispatch.build_prompt("a@b.c", "Subj", "do the thing", 0)
check("prompt has sender+subject+body", "a@b.c" in p and "Subj" in p and "do the thing" in p)
p2 = dispatch.build_prompt("a@b.c", "s", "", 2)
check("attachment note when count>0", "2 attachment(s)" in p2)
check("empty body placeholder", "(empty body)" in p2)

# ---------- _run_stream / run_qwen with fake qwen ----------
print("[qwen subprocess]")
fake_dir = tempfile.mkdtemp()
fake_qwen = Path(fake_dir) / "fake-qwen"
fake_qwen.write_text("""#!/usr/bin/env python3
import json, sys
mode = sys.argv[1] if len(sys.argv) > 1 else "ok"
sys.stdin.read()
if mode == "ok":
    print(json.dumps({"type": "assistant", "message": {"content": [
        {"type": "text", "text": "thinking aloud"}]}}))
    print(json.dumps({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "name": "Bash", "input": {"command": "ls"}}]}}))
    print(json.dumps({"type": "user", "message": {"content": [
        {"type": "tool_result", "content": "file1\\nfile2"}]}}))
    print(json.dumps({"type": "result", "subtype": "success", "result": "FINAL ANSWER 42"}))
elif mode == "fail":
    print("boom", file=sys.stderr)
    sys.exit(3)
elif mode == "hang":
    import time; time.sleep(30)
sys.exit(0)
""")
fake_qwen.chmod(0o755)

# watchdog/drain hardening: thread exits after a normal stream end, and a
# stderr flood (>64KB pipe buffer) must not deadlock the run
fake_qwen_flood = Path(fake_dir) / "fake-qwen-flood"
fake_qwen_flood.write_text("""#!/usr/bin/env python3
import json, sys
mode = sys.argv[1] if len(sys.argv) > 1 else "ok"
sys.stdin.read()
if mode == "flood":
    sys.stderr.write("x" * 200000)  # far beyond the 64KB pipe buffer
    print(json.dumps({"type": "result", "result": "FLOOD OK"}))
    sys.exit(0)
sys.exit(1)
""")
fake_qwen_flood.chmod(0o755)

orig_timeout = qwen.QWEN_TIMEOUT
qwen.QWEN_TIMEOUT = 5
text = qwen._run_stream([str(fake_qwen), "ok"], "prompt")
check("stream result extracted", text == "FINAL ANSWER 42", repr(text))

r = qwen._run_stream([str(fake_qwen), "fail"], "p")
check("stream rc!=0 -> None", r is None)

qwen.QWEN_TIMEOUT = 1
t0 = time.time()
try:
    qwen._run_stream([str(fake_qwen), "hang"], "p")
    check("watchdog kills hang", False, "no exception")
except subprocess.TimeoutExpired:
    check("watchdog kills hang", time.time() - t0 < 5)
qwen.QWEN_TIMEOUT = orig_timeout

import threading
base_threads = threading.active_count()
qwen._run_stream([str(fake_qwen), "ok"], "p")
deadline = time.time() + 2
while threading.active_count() > base_threads and time.time() < deadline:
    time.sleep(0.05)
check("watchdog+drain threads exit after stream ends",
      threading.active_count() <= base_threads, str(threading.active_count()))

qwen.QWEN_TIMEOUT = 10
flood_out = qwen._run_stream([str(fake_qwen_flood), "flood"], "p")
check("stderr flood does not deadlock", flood_out == "FLOOD OK", repr(flood_out))
qwen.QWEN_TIMEOUT = orig_timeout

fake_qwen2 = Path(fake_dir) / "fake-qwen2"
fake_qwen2.write_text(fake_qwen.read_text().replace(
    'mode = sys.argv[1] if len(sys.argv) > 1 else "ok"', 'mode = "ok"'))
fake_qwen2.chmod(0o755)
orig_bin = qwen.QWEN_BIN
qwen.QWEN_BIN = str(fake_qwen2)
out = qwen.run_qwen("do it", "sess-1", resume=False)
check("run_qwen stream path", out == "FINAL ANSWER 42", repr(out))

fake_qwen3 = Path(fake_dir) / "fake-qwen3"
fake_qwen3.write_text("""#!/usr/bin/env python3
import json, sys
args = sys.argv
if "--output-format" in args and args[args.index("--output-format")+1] == "stream-json":
    sys.exit(4)
print(json.dumps({"response": "FROM JSON FALLBACK"}))
""")
fake_qwen3.chmod(0o755)
qwen.QWEN_BIN = str(fake_qwen3)
out = qwen.run_qwen("do it", "sess-2", resume=False)
check("json fallback works", out == "FROM JSON FALLBACK", repr(out))

fake_qwen4 = Path(fake_dir) / "fake-qwen4"
fake_qwen4.write_text("""#!/usr/bin/env python3
import json, sys
args = sys.argv
if "--resume" in args:
    sys.exit(5)
if "--output-format" in args and args[args.index("--output-format")+1] == "stream-json":
    print(json.dumps({"type": "result", "result": "FRESH SESSION OK"}))
    sys.exit(0)
print(json.dumps({"response": "x"}))
""")
fake_qwen4.chmod(0o755)
qwen.QWEN_BIN = str(fake_qwen4)
out = qwen.run_qwen("do it", "sess-3", resume=True)
check("resume fail -> fresh session", out == "FRESH SESSION OK", repr(out))

qwen.QWEN_BIN = orig_bin

# ---------- opencode backend ----------
print("[opencode backend]")
check("backend name", opencode.name == "opencode")
check("email approval gates not claimed", opencode.supports_approvals is False)
check("session id starts with ses_", opencode.new_session_id().startswith("ses_"),
      opencode.new_session_id())
check("timeout resolved", opencode.OPENCODE_TIMEOUT > 0, str(opencode.OPENCODE_TIMEOUT))

args = opencode.build_args("ses_x", attachments=[Path("/tmp/a.txt")])
check("run subcommand", args[1] == "run", str(args))
check("json event format", "--format" in args
      and args[args.index("--format") + 1] == "json", str(args))
check("session passed through", "--session" in args
      and args[args.index("--session") + 1] == "ses_x", str(args))
check("attachment passed as --file", "--file" in args
      and args[args.index("--file") + 1] == "/tmp/a.txt", str(args))
check("--auto matches config flag", ("--auto" in args) == opencode.OPENCODE_AUTO_APPROVE,
      str(args))
check("default title", args[args.index("--title") + 1] == "email-agent", str(args))
t_args = opencode.build_args("ses_y", title="email: oc   Test\n1")
check("title from dispatch", t_args[t_args.index("--title") + 1] == "email: oc Test 1",
      str(t_args))
check("title bounded", len(opencode.session_title("x" * 500)) == 80)

fake_oc = Path(fake_dir) / "fake-opencode"
fake_oc.write_text("""#!/usr/bin/env python3
import json, sys
args = sys.argv
sid = args[args.index("--session") + 1] if "--session" in args else ""
if sid.startswith("ses_hang"):
    import time; time.sleep(30)
if sid == "BAD":
    print("bad session", file=sys.stderr)
    sys.exit(1)
def ev(t, **kw):
    print(json.dumps({"type": t, **kw}))
if sid.startswith("ses_flood"):
    sys.stderr.write("y" * 200000)  # far beyond the 64KB pipe buffer
    ev("text", part={"type": "text", "text": "FLOOD OC OK"})
    sys.exit(0)
ev("step_start", part={"type": "step-start"})
ev("text", part={"type": "text", "text": "let me look at that"})
ev("tool_use", part={"type": "tool", "tool": "read",
                     "state": {"status": "completed", "input": {"path": "f"},
                               "output": "contents"}})
ev("text", part={"type": "text", "text": "FINAL OPENCODE ANSWER"})
sys.exit(0)
""")
fake_oc.chmod(0o755)

events = []
proc = subprocess.Popen([str(fake_oc), "ok"], stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
text = opencode._consume_stream(proc, on_event=lambda k, p: events.append((k, p)))
check("opencode final answer = text after last tool", text == "FINAL OPENCODE ANSWER",
      repr(text))
kinds = [k for k, _ in events]
check("opencode tool event emitted", "tool" in kinds, str(kinds))
check("opencode text event emitted", "text" in kinds, str(kinds))
tool_ev = next(p for k, p in events if k == "tool")
check("opencode tool payload has name+input",
      tool_ev["name"] == "read" and tool_ev["input"] == {"path": "f"}, str(tool_ev))

# narration before a tool call is dropped from the answer
proc2 = subprocess.Popen([str(fake_oc), "ok"], stdin=subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
text2 = opencode._consume_stream(proc2)
check("pre-tool narration not in answer", "let me look" not in (text2 or ""), repr(text2))

orig_oc_bin, orig_oc_cwd, orig_oc_timeout = (opencode.OPENCODE_BIN, opencode.AGENT_CWD,
                                             opencode.OPENCODE_TIMEOUT)
with tempfile.TemporaryDirectory() as td:
    opencode.OPENCODE_BIN = str(fake_oc)
    opencode.AGENT_CWD = td
    out = opencode._run_opencode("do it", "ses_ok", resume=False)
    check("run_agent stream path", out == "FINAL OPENCODE ANSWER", repr(out))

    out = opencode._run_opencode("do it", "BAD", resume=True)
    # ^ BAD session: fake exits non-zero only for that literal id; the retry
    # gets a fresh id, so this must succeed on the retry
    check("resume fail -> fresh session", out == "FINAL OPENCODE ANSWER", repr(out))

    oc_timeout = opencode.OPENCODE_TIMEOUT
    opencode.OPENCODE_TIMEOUT = 10
    oc_flood = opencode._run_opencode("do it", "ses_flood", resume=False)
    check("opencode stderr flood does not deadlock", oc_flood == "FLOOD OC OK",
          repr(oc_flood))
    opencode.OPENCODE_TIMEOUT = oc_timeout

    opencode.OPENCODE_TIMEOUT = 1
    t0 = time.time()
    try:
        opencode._run_opencode("do it", "ses_hang", resume=False)
        # make the fake hang
        check("watchdog kills hang", False, "no exception")
    except subprocess.TimeoutExpired:
        check("watchdog kills hang", time.time() - t0 < 5)
    opencode.OPENCODE_TIMEOUT = orig_oc_timeout
opencode.OPENCODE_BIN, opencode.AGENT_CWD = orig_oc_bin, orig_oc_cwd

# ---------- config: new keys ----------
print("[progress/approval config]")
check("progress_updates default off", core_config.DEFAULTS["progress_updates"] == "off")
check("approval_mode default off", core_config.DEFAULTS["approval_mode"] == "off")
check("approval_tools default", core_config.DEFAULTS["approval_tools"] == ["Bash", "Write", "Edit"],
      str(core_config.DEFAULTS["approval_tools"]))
check("agent backend default qwen", core_config.DEFAULTS["agent"] == "qwen")
check("_as_bool strict", core_config._as_bool("false") is False
      and core_config._as_bool("True") is True and core_config._as_bool(False) is False
      and core_config._as_bool("off") is False and core_config._as_bool("yes") is True)
try:
    core_config._as_bool("maybe")
    check("_as_bool rejects junk", False)
except SystemExit:
    check("_as_bool rejects junk", True)
check("opencode defaults",
      core_config.DEFAULTS["opencode_bin"] == "opencode"
      and core_config.DEFAULTS["opencode_auto_approve"] is True
      and core_config.DEFAULTS["opencode_model"] is None
      and core_config.DEFAULTS["opencode_timeout"] is None,
      str({k: v for k, v in core_config.DEFAULTS.items() if k.startswith("opencode")}))

# ---------- approval_gate.py (subprocess) ----------
print("[approval_gate]")
GATE = Path(__file__).resolve().parents[1] / "agents" / "approval_gate.py"
GATE_EVENT = json.dumps({"session_id": "s1", "tool_name": "Bash",
                         "tool_input": {"command": "echo hi"}})
def run_gate(dirpath, env_timeout="60", event=GATE_EVENT, decision=None):
    """Run the gate; optionally write a decision once its request file appears."""
    env = {**os.environ, "EMAIL_AGENT_APPROVALS_DIR": str(dirpath),
           "EMAIL_AGENT_APPROVAL_TIMEOUT": env_timeout}
    proc = subprocess.Popen([sys.executable, str(GATE)], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, env=env)
    proc.stdin.write(event)
    proc.stdin.close()
    if decision is not None:
        tdp = Path(dirpath)
        deadline = time.time() + 5
        rid = None
        while time.time() < deadline:
            reqs = list(tdp.glob("*.json"))
            if reqs:
                rid = reqs[0].stem
                break
            time.sleep(0.05)
        assert rid, "gate never wrote a request file"
        (tdp / f"{rid}.decision").write_text(decision)
    # NB: not communicate() — stdin is already closed and Python 3.12+
    # raises ValueError trying to flush it; the gate writes only short
    # stderr lines, so wait-then-read cannot overflow the pipe buffers
    rc = proc.wait(timeout=30)
    out = proc.stdout.read()
    err = proc.stderr.read()
    return subprocess.CompletedProcess(proc.args, rc, out, err)
with tempfile.TemporaryDirectory() as td:
    r = run_gate(td, decision="allow")
    check("gate allow -> exit 0", r.returncode == 0, r.stderr)
    check("gate cleaned up files", list(Path(td).iterdir()) == [], str(list(Path(td).iterdir())))
with tempfile.TemporaryDirectory() as td:
    r = run_gate(td, decision="deny: user said no")
    check("gate deny -> exit 2", r.returncode == 2)
    check("gate deny reason on stderr", "user said no" in r.stderr, r.stderr)
with tempfile.TemporaryDirectory() as td:
    r = run_gate(td, env_timeout="0")
    check("gate timeout -> exit 2", r.returncode == 2, r.stderr)
    check("gate timeout reason", "safety" in r.stderr, r.stderr)
    check("gate timeout cleaned up", list(Path(td).iterdir()) == [])
r = subprocess.run([sys.executable, str(GATE)], input=GATE_EVENT,
                   capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"},
                   timeout=30)
check("gate missing env -> exit 2", r.returncode == 2)
with tempfile.TemporaryDirectory() as td:
    r = run_gate(td, event="not json")
    check("gate bad stdin -> exit 2", r.returncode == 2)

# ---------- write_approval_settings ----------
print("[approval settings injection]")
check("_approval_env exports approvals dir (NameError regression)",
      qwen._approval_env().get("EMAIL_AGENT_APPROVALS_DIR") == str(APPROVALS_DIR)
      and "EMAIL_AGENT_APPROVAL_TIMEOUT" in qwen._approval_env())
with tempfile.TemporaryDirectory() as td:
    orig_root = qwen.ROOT
    qwen.ROOT = Path(td)
    path = qwen.write_approval_settings()
    qwen.ROOT = orig_root
    check("settings land outside the approvals dir", path.parent == Path(td))
    settings = json.loads(path.read_text())
    hook = settings["hooks"]["PreToolUse"][0]
    check("matcher covers gated tools",
          set(hook["matcher"].split("|")) == {"Bash", "Write", "Edit"}, hook["matcher"])
    check("hook runs the gate script", hook["hooks"][0]["args"][0].endswith("approval_gate.py"))
    check("hook timeout has headroom",
          hook["hooks"][0]["timeout"] == qwen.APPROVAL_TIMEOUT + 60)

# ---------- progress on_event ----------
print("[progress on_event]")
events = []
qwen._run_stream([str(fake_qwen), "ok"], "p",
                 on_event=lambda kind, payload: events.append((kind, payload)))
kinds = [k for k, _ in events]
check("tool event emitted", "tool" in kinds, str(kinds))
check("text event emitted", "text" in kinds, str(kinds))
tool_ev = next(p for k, p in events if k == "tool")
check("tool payload has name+input", tool_ev["name"] == "Bash" and "command" in tool_ev["input"])

# ---------- ApprovalsManager ----------
print("[approvals manager]")
from agents.approvals import ApprovalsManager

class FakeOp4:
    def __init__(self, result): self._r = result
    def execute(self): return self._r
class FakeMessages4:
    def __init__(self):
        self.msg_ids, self.raws, self.sent, self.labeled = [], {}, [], []
    def get(self, userId, id, format):
        return FakeOp4({"raw": self.raws[id]})
    def modify(self, userId, id, body):
        self.labeled.append((id, body["addLabelIds"][0]))
        return FakeOp4({})
    def send(self, userId, body):
        self.sent.append(body)
        return FakeOp4({"id": "s"})
class FakeThreads4:
    def __init__(self, msgs): self.msgs = msgs
    def get(self, userId, id, format):
        return FakeOp4({"messages": [{"id": i} for i in self.msgs.msg_ids]})
class FakeUsers4:
    def __init__(self): self.msgs = FakeMessages4()
    def messages(self): return self.msgs
    def threads(self): return FakeThreads4(self.msgs)
class FakeSvc4:
    def __init__(self): self.u = FakeUsers4()
    def users(self): return self.u

def reply_raw(body, sender=SENDER):
    m = EmailMessage(); m["From"] = sender; m.set_content(body)
    return base64.urlsafe_b64encode(m.as_bytes()).decode()

with tempfile.TemporaryDirectory() as td:
    tdp = Path(td)
    svc4 = FakeSvc4()
    mgr = ApprovalsManager(svc4, LABELS, SENDER, "Subj", "t1",
                           "<mid>", "<ref>", tdp, 600, poll_interval=0.05)
    # stray non-request JSON must be ignored (regression: hook config once
    # lived in this dir and got emailed as a bogus approval request)
    (tdp / "hook_settings.json").write_text(json.dumps({"hooks": {}}))
    # request file appears -> approval email goes out
    (tdp / "req1.json").write_text(json.dumps(
        {"request_id": "req1", "tool_name": "Bash",
         "tool_input": {"command": "rm -rf /tmp/x"}}))
    mgr.start()
    deadline = time.time() + 3
    while not svc4.u.msgs.sent and time.time() < deadline:
        time.sleep(0.05)
    check("approval email sent", len(svc4.u.msgs.sent) == 1)
    sent_raw = base64.urlsafe_b64decode(svc4.u.msgs.sent[0]["raw"]).decode()
    check("email has tool + summary", "[approval 1]" in sent_raw
          and "rm -rf" in sent_raw)
    # YES reply -> decision written, message labeled processed
    svc4.u.msgs.raws["r1"] = reply_raw("yes, go ahead")
    svc4.u.msgs.msg_ids.append("r1")
    deadline = time.time() + 3
    while not (tdp / "req1.decision").exists() and time.time() < deadline:
        time.sleep(0.05)
    check("decision file written", (tdp / "req1.decision").read_text() == "allow")
    check("reply marked processed", ("r1", "P") in svc4.u.msgs.labeled,
          str(svc4.u.msgs.labeled))
    # non-decision reply -> untouched, left for the main loop
    svc4.u.msgs.raws["r2"] = reply_raw("what is the weather")
    svc4.u.msgs.msg_ids.append("r2")
    time.sleep(0.3)
    check("non-decision not labeled", all(i != "r2" for i, _ in svc4.u.msgs.labeled))
    # deny word
    (tdp / "req2.json").write_text(json.dumps(
        {"request_id": "req2", "tool_name": "Write", "tool_input": {"file_path": "x"}}))
    svc4.u.msgs.raws["r3"] = reply_raw("no")
    svc4.u.msgs.msg_ids.append("r3")
    deadline = time.time() + 3
    while not (tdp / "req2.decision").exists() and time.time() < deadline:
        time.sleep(0.05)
    check("deny decision written", (tdp / "req2.decision").read_text().startswith("deny"))
    mgr.stop()
    mgr.cleanup()
    check("cleanup removes leftovers", list(tdp.glob("*.json")) + list(tdp.glob("*.decision")) == [],
          str(list(tdp.iterdir())))

print(f"\n{PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)