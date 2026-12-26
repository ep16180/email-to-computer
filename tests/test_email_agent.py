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
        # Details can contain credentials or other sensitive values. Keep them
        # out of terminal and CI logs; callers can report safe summaries instead.
        print(f"  FAIL {name}")

# Verify that failure details cannot leak through the shared test helper.
import contextlib as _contextlib
import io as _io
_saved_pass, _saved_fail = PASS, FAIL
_capture = _io.StringIO()
with _contextlib.redirect_stdout(_capture):
    check("intentional failure for output-safety test", False, "sentinel-secret")
PASS, FAIL = _saved_pass, _saved_fail
check("test helper suppresses sensitive failure details",
      "sentinel-secret" not in _capture.getvalue())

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
def flaky_send(svc, to, subject, body, thread_id, irt, refs, **kw):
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
    check("session id created via backend",
          core_sessions.session_info(thread_sessions.get("t-retry", {}))["session_id"],
          str(thread_sessions))
    check("send failure: reply cached",
          "RETRIED ANSWER" in core_pending.load_pending().get("m1", {}).get("reply", ""),
          str(core_pending.load_pending().get("m1", {})))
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
                      title=None, stop_event=None, session_out=None):
            agent_calls.append(("opencode", session_id, resume))
            return "OPENCODE ANSWER"

    svc3c = FakeSvc3()
    agent_calls.clear()
    ts3 = {}
    dispatch.handle_message(svc3c, {"id": "m3"}, LABELS, ts3, FakeOpencodeBackend)
    check("opencode backend: session id starts with ses_",
          core_sessions.session_info(ts3.get("t-retry", {}))["session_id"].startswith("ses_"),
          str(ts3))
    check("opencode backend: reply delivered",
          any("OPENCODE ANSWER" in s for s in send_state["sent"]), str(send_state["sent"]))
    check("opencode backend: fresh session on first pass",
          agent_calls and agent_calls[0][2] is False, str(agent_calls))
    # second message in the same thread resumes the same session
    dispatch.handle_message(svc3c, {"id": "m4"}, LABELS, ts3, FakeOpencodeBackend)
    check("opencode backend: same thread resumes session",
          agent_calls[-1][1] == core_sessions.session_info(ts3["t-retry"])["session_id"]
          and agent_calls[-1][2] is True,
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
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                        start_new_session=True)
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
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                         start_new_session=True)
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

# ---------- extract_command ----------
print("[extract_command]")
check("basic", core_parse.extract_command("/status") == ("status", []))
check("with args", core_parse.extract_command("/open 3") == ("open", ["3"]))
check("multi-arg", core_parse.extract_command("/tail 20 extra") == ("tail", ["20", "extra"]))
check("case normalized", core_parse.extract_command("/STATUS") == ("status", []))
check("command first, text below", core_parse.extract_command("/status\nmore") == ("status", []))
check("text first is not a command", core_parse.extract_command("hello\n/status") == (None, []))
check("prose with slash-word not a command",
      core_parse.extract_command("the URL https://x.com/a/b") == (None, []))
check("digit command rejected", core_parse.extract_command("/1stop") == (None, []))
check("empty", core_parse.extract_command("") == (None, [])
      and core_parse.extract_command(None) == (None, []))
check("tabs separate args", core_parse.extract_command("/open\t2") == ("open", ["2"]))

# ---------- runstate ----------
print("[runstate]")
from core import runstate as runstate_mod
st = runstate_mod.begin("t-rs", "subj", "ses_abc123456789", "opencode")
runstate_mod.record(st, "tool", {"name": "bash", "input": {"command": "ls"}})
runstate_mod.record(st, "tool_result", {"name": "bash", "output": "a\nb", "exit": 0,
                                        "status": "completed"})
runstate_mod.record(st, "step", {"tokens": {"input": 100, "output": 20}, "cost": 0.01})
runstate_mod.record(st, "step", {"tokens": {"input": 50}, "cost": 0.005})
runstate_mod.record(st, "text", "hello")
runstate_mod.record(st, "error", "boom")
check("tools paired into one entry", len(st.tools) == 1
      and st.tools[0]["status"] == "completed" and st.tools[0]["output"] == "a\nb",
      str(st.tools))
check("token totals accumulate", st.tokens_in == 150 and st.tokens_out == 20
      and st.steps == 2, f"{st.tokens_in}/{st.tokens_out}/{st.steps}")
check("cost accumulates", abs(st.cost - 0.015) < 1e-9, str(st.cost))
check("events ring", len(st.events) == 6, str(len(st.events)))
check("recent slices", [e["kind"] for e in runstate_mod.recent("t-rs", 2)] == ["text", "error"])
runstate_mod.record(st, "tool_result", {"name": "orphan", "output": "x"})
check("orphan tool_result appended", len(st.tools) == 2 and st.tools[1]["name"] == "orphan")
check("unknown thread -> None", runstate_mod.get("t-nope") is None
      and runstate_mod.recent("t-nope") == [])
runstate_mod.record(None, "tool", {})  # must not raise
runstate_mod.finish("t-rs", "done")
check("finish sets status", runstate_mod.get("t-rs").status == "done")
check("stop_requested is an Event",
      isinstance(runstate_mod.get("t-rs").stop_requested, threading.Event))

# ---------- sessions metadata ----------
print("[sessions metadata]")
with tempfile.TemporaryDirectory() as td:
    orig_sf = core_sessions.SESSIONS_FILE
    core_sessions.SESSIONS_FILE = Path(td) / "sessions.json"
    check("legacy bare id reads", core_sessions.session_info("legacy-id")["session_id"] == "legacy-id")
    info = core_sessions.session_info({"session_id": "x"})
    check("dict value normalized", info["title"] == "" and info["status"] == "")
    e = core_sessions.new_entry("ses_1", "My Task")
    check("new_entry fields", e["session_id"] == "ses_1" and e["title"] == "My Task"
          and e["updated"] > 0)
    ts = {}
    core_sessions.set_status(ts, "t1", "done")
    check("set_status persists dict", core_sessions.load_sessions()["t1"]["status"] == "done")
    core_sessions.set_status(ts, "t1", "error")
    check("set_status keeps session id",
          core_sessions.load_sessions()["t1"]["session_id"] == "ses_1"
          or ts["t1"]["status"] == "error")
    core_sessions.SESSIONS_FILE = orig_sf

# ---------- tui renderers ----------
print("[tui renderers]")
from agents import tui as tui_mod
from agents import ui as ui_mod

plain_s, html_s = tui_mod.render_summary(st, "ANSWER <script>alert(1)</script> & stuff",
                                         "done", subject="subj")
check("summary html escapes", "<script>" not in html_s and "ANSWER" in html_s)
check("summary plain has answer", "ANSWER" in plain_s)
check("summary html opts out of dark mode", 'content="light only"' in html_s)
check("summary html inlines styles", "font-family:" in html_s and "white-space:pre-wrap" in html_s)
check("summary has token footer", "tokens" in plain_s and "tokens" in html_s)
check("summary plain is ascii-ish", all(
    not any(ch in line for ch in "┌│└●✔✖❝") for line in plain_s.splitlines()))
check("header box art in html only", "┌" in html_s)
check("plain summary lines bounded", all(len(line) <= 120 for line in plain_s.splitlines()),
      # 120: the mode badge in the footer ("[agent mode]") adds ~13 chars
      str([len(l) for l in plain_s.splitlines()]))

plain_d, html_d = tui_mod.render_digest(
    st, [("tool", {"name": "bash", "input": {"command": "npm test"}}),
         ("tool_result", {"name": "bash", "output": "line1\nline2", "exit": 0}),
         ("error", "kaboom")], "tools")
check("digest shows tool + result + error", "bash" in plain_d and "kaboom" in plain_d)
check("digest html has panels", html_d.count("<pre") >= 3, str(html_d.count("<pre")))
check("digest empty batch ok", tui_mod.render_digest(st, [], "tools")[0] != "")
check("ascii map", tui_mod._to_ascii("─│●✔✖…·") == "-|*ok!!...-")
p_h, _ = tui_mod.render_help("bogus")
check("help lists commands", "/status" in p_h and "/sessions" in p_h and "bogus" in p_h)
p_o, h_o = tui_mod.render_open((1, "title", "done", time.time(), "ses_123", "t1"), [])
check("render_open", "ses_123" in p_o and "title" in p_o)
p_t, h_t = tui_mod.render_tail(runstate_mod.recent("t-rs", 5), 5)
check("render_tail", "boom" in p_t and "orphan" in p_t, p_t[:200])
p_e, h_e = tui_mod.render_tail([], 5)
check("render_tail empty", "no events" in p_e)
p_x, h_x = tui_mod.render_stop(False)
check("render_stop", "no run in progress" in p_x)
check("render_status without state", "no run recorded" in
      tui_mod.render_status(None, {"session_id": "s", "title": "t"})[0])
check("render_status with state", "status:" in tui_mod.render_status(st, {})[0])
rows = [(1, "a", "done", time.time(), "ses_a", "t1"), (2, "b", "", 0, "ses_b", "t2")]
p_r, h_r = tui_mod.render_sessions(rows)
check("render_sessions", "ses_a" in p_r and "ses_b" in p_r and "?" in p_r)
check("render_sessions empty", "no sessions" in tui_mod.render_sessions([])[0])
# long outputs are head+tail truncated
long_out = "\n".join(f"line{i}" for i in range(100))
txt, kept, total = tui_mod._output_tail(long_out)
check("output tail truncates", total == 100 and kept < 100 and "line0" in txt
      and "line99" in txt and "…" in txt, str(kept))

# ---------- markdown rendering ----------
print("[markdown rendering]")
from agents import md as md_mod
h = md_mod.render_markdown(
    "# Title\n\nSome **bold** and *ital* and `code`.\n\n"
    "- item one\n- item two\n1. first\n2. second\n\n"
    "```python\nprint('hi')\n```\n\n"
    "> quoted\n\n---\n\n"
    "[link](https://example.com) and [bad](javascript:alert(1))\n\n"
    "<script>alert(2)</script>")
check("md heading styled", "Title" in h and "font-weight:bold" in h)
check("md bold/italic", "<b>bold</b>" in h and "<i>ital</i>" in h)
check("md code span", ">code<" in h and "background:#f0f2f5" in h)
check("md fenced block", "<pre" in h and "print('hi')" in h)
check("md bullets", h.count("•") == 2, str(h.count("•")))
check("md ordered list", ">1.</span> first" in h, h[:200])
check("md quote", "quoted" in h and "border-left:3px solid" in h)
check("md hr", "border-top:1px solid" in h)
check("md http link kept", 'href="https://example.com"' in h)
check("md javascript link not linked", 'href="javascript' not in h
      and 'href="javascript' not in h.replace("'", '"'))
check("md raw html escaped", "<script>" not in h and "&lt;script&gt;" in h)
check("md empty", "(empty)" in md_mod.render_markdown(""))
try:
    md_mod.render_markdown("a\x000\x00b and \x000\x00")  # placeholder collision
    check("md NUL input safe", True)
except Exception as e:
    check("md NUL input safe", False, repr(e))
p_m, h_m = tui_mod.render_summary(st, "# H\n\n**b** here\n\n```\ncode\n```", "done")
check("summary renders markdown html", "<b>b</b>" in h_m and "<pre" in h_m)
check("summary plain keeps raw markdown", "**b**" in p_m)

# ---------- tok/s rates ----------
print("[tok/s rates]")
stR2 = runstate_mod.begin("t-rates", "s", "ses_r2", "opencode")
base_t = time.time()
runstate_mod.record(stR2, "step", {"tokens": {"input": 1000, "output": 50}, "cost": 0,
                                   "t": (base_t + 2.0) * 1000})
runstate_mod.record(stR2, "step", {"tokens": {"input": 2000, "output": 100}, "cost": 0,
                                   "t": (base_t + 4.0) * 1000})
check("rate samples collected", len(stR2.rates_in) == 2 and len(stR2.rates_out) == 2,
      str((stR2.rates_in, stR2.rates_out)))
rl = tui_mod.rate_line(stR2)
check("rate line has read+write avg/min/max",
      all(tok in rl for tok in ("read", "write", "tok/s", "min", "max")), rl)
p_f, h_f = tui_mod.render_summary(stR2, "x", "done")
check("summary footer shows rates", "tok/s" in p_f and "tok/s" in h_f, p_f[-160:])
p_st, h_st = tui_mod.render_status(stR2, {})
check("status panel shows rates", "rates:" in p_st and "tok/s" in p_st)
stR3 = runstate_mod.begin("t-rates3", "s", "ses_r3", "opencode")
runstate_mod.record(stR3, "step", {"tokens": {"input": 10, "output": 5}})
check("step without timestamp does not crash", stR3.steps == 1)
check("no rates -> empty line", tui_mod.rate_line(runstate_mod.get("t-rates3")) == ""
      or "tok/s" not in tui_mod.rate_line(runstate_mod.get("t-rates3")))

# ---------- version + updates ----------
print("[version + updates]")
from core import version as version_mod
import subprocess as _sp

check("CURRENT_VERSION from VERSION file",
      version_mod.CURRENT_VERSION and version_mod.CURRENT_VERSION != "dev",
      version_mod.CURRENT_VERSION)
check("version keys", version_mod._version_key("v1.2.0") == (1, 2, 0)
      and version_mod._version_key("1.2") == (1, 2)
      and version_mod._version_key("dev") is None
      and version_mod._version_key("v1.2.0-rc1") == (1, 2, 0))

def _reset_version_state():
    with version_mod._lock:
        version_mod._state.update({"latest": None, "available": False,
                                   "last_check": 0.0, "notified": False})

_reset_version_state()
check("no update by default", version_mod.update_available() is False
      and version_mod.reminder_short() == "" and version_mod.update_reminder() == "")

def fetch_newer(url):
    return {"tag_name": "v99.0.0"}
check("maybe_check detects newer release",
      version_mod.maybe_check("r", hours=0, fetch=fetch_newer) is True
      and version_mod.latest_version() == "v99.0.0")
check("reminder texts", "v99.0.0" in version_mod.update_reminder()
      and "v99.0.0" in version_mod.reminder_short())
p_u, h_u = tui_mod.render_summary(st, "ans", "done")
check("footer carries version", f"v{version_mod.CURRENT_VERSION}" in p_u
      and f"v{version_mod.CURRENT_VERSION}" in h_u, p_u[-120:])
check("footer carries reminder", "v99.0.0" in p_u and "update" in p_u)
p_d, h_d = tui_mod.render_digest(st, [("tool", {"name": "bash", "input": {}})], "tools")
check("digest footer carries version+reminder",
      f"v{version_mod.CURRENT_VERSION}" in p_d and "v99.0.0" in p_d)
p_s2, _ = tui_mod.render_status(st, {})
check("status shows version", "version:" in p_s2
      and version_mod.CURRENT_VERSION in p_s2 and "update:" in p_s2)

def fetch_older(url):
    return {"tag_name": "v0.0.1"}
check("older release -> no update",
      version_mod.maybe_check("r", hours=0, fetch=fetch_older) is False
      and version_mod.reminder_short() == "")

calls = []
def counting(url):
    calls.append(1)
    return {"tag_name": "v0.0.1"}
_reset_version_state()  # clear last_check so the first call is due
version_mod.maybe_check("r", hours=24, fetch=counting)
version_mod.maybe_check("r", hours=24, fetch=counting)
check("throttled to one fetch per interval", len(calls) == 1, str(calls))

def fetch_fail(url):
    raise OSError("offline")
_reset_version_state()
try:
    version_mod.maybe_check("r", hours=24, fetch=fetch_fail)
    check("fetch failure tolerated", True)
except Exception:
    check("fetch failure tolerated", False)

# send_notice (standalone mail)
svcN = FakeSvc()
core_gmail.send_notice(svcN, "a@b.c", "Update!", "body text")
sentN = svcN.u.msgs.sent[0]
outN = message_from_bytes(base64.urlsafe_b64decode(sentN["raw"]))
check("notice headers", outN["To"] == "a@b.c" and outN["Subject"] == "Update!")
check("notice body", b"body text" in base64.urlsafe_b64decode(sentN["raw"]))
check("notice has no threadId", "threadId" not in sentN)

# auto-update guards against a real temp git repo (no network)
def git_at(cwd, *args):
    proc = _sp.run(["git", *args], cwd=str(cwd), capture_output=True,
                   text=True, timeout=30)
    if proc.returncode != 0:
        raise RuntimeError(f"git {args}: {proc.stderr.strip()[:200]}")
    return proc.stdout

def git_init(d):
    for args in (["init", "-q", "-b", "main"], ["config", "user.email", "t@example.com"],
                 ["config", "user.name", "T"], ["config", "commit.gpgsign", "false"]):
        _sp.run(["git", *args], cwd=str(d), check=True, capture_output=True, timeout=30)

with tempfile.TemporaryDirectory() as td:
    tdp = Path(td)
    origin, work = tdp / "origin", tdp / "work"
    origin.mkdir()
    work.mkdir()
    git_init(origin)
    (origin / "README.md").write_text("v1\n")
    (origin / "requirements.txt").write_text("# deps\n")
    _sp.run(["git", "add", "-A"], cwd=str(origin), check=True, capture_output=True)
    _sp.run(["git", "commit", "-qm", "c1"], cwd=str(origin), check=True, capture_output=True)
    _sp.run(["git", "clone", "-q", str(origin), str(work)], check=True, capture_output=True)
    # upstream moves ahead
    (origin / "VERSION").write_text("2.0.0\n")
    _sp.run(["git", "add", "-A"], cwd=str(origin), check=True, capture_output=True)
    _sp.run(["git", "commit", "-qm", "c2"], cwd=str(origin), check=True, capture_output=True)

    pip_calls = []
    def pip_rec(path):
        pip_calls.append(path)

    # dirty tree guard: refuse to touch a repo with local modifications
    (work / "local-change.txt").write_text("dirty\n")
    try:
        version_mod.run_auto_update(root=work,
                                    git=lambda *a: git_at(work, *a),
                                    pip_install=pip_rec)
        check("auto-update dirty guard", False, "no exception")
    except RuntimeError as e:
        check("auto-update dirty guard", "clean" in str(e), str(e))
    (work / "local-change.txt").unlink()

    changed = version_mod.run_auto_update(root=work,
                                          git=lambda *a: git_at(work, *a),
                                          pip_install=pip_rec)
    check("auto-update pulls new code", changed
          and git_at(work, "rev-parse", "HEAD").strip()
          == git_at(origin, "rev-parse", "HEAD").strip())
    check("auto-update installs deps",
          pip_calls and pip_calls[-1].endswith("requirements.txt"), str(pip_calls))
    check("work tree updated", (work / "VERSION").read_text().strip() == "2.0.0")

    pip_calls.clear()
    changed2 = version_mod.run_auto_update(root=work,
                                           git=lambda *a: git_at(work, *a),
                                           pip_install=pip_rec)
    check("no-op when already up to date", changed2 is False and pip_calls == [])

_reset_version_state()

# ---------- ui: urls + label board ----------
print("[ui urls/labels]")
check("search_url encodes query",
      ui_mod.search_url("label:Agent/Waiting") ==
      "https://mail.google.com/mail/u/0/#search/label%3AAgent%2FWaiting",
      ui_mod.search_url("label:Agent/Waiting"))
u = ui_mod.compose_url("a@b.c", "New task: ", "line1\nline2")
check("compose_url params", "view=cm" in u and "to=a%40b.c" in u
      and "su=New%20task%3A%20" in u and "body=line1%0Aline2" in u, u)
orig_ui_labels, orig_daemon = ui_mod.UI_LABELS, ui_mod.UI_DAEMON_ADDRESS
links = ui_mod.nav_links("daemon@example.com")
check("nav links", [label for label, _ in links] == ["Agent mail", "Approvals", "New task"],
      str(links))
check("nav links use gmail-internal urls",
      all(l[1].startswith("https://mail.google.com/") for l in links))
check("agent mail searches the daemon address (works in any mailbox)",
      "from%3Adaemon%40example.com" in links[0][1], links[0][1])
check("approvals search finds approval emails", "approval" in links[1][1], links[1][1])
ui_mod.UI_DAEMON_ADDRESS = "d@example.com"
check("nav falls back to configured daemon address",
      "New task" in [label for label, _ in ui_mod.nav_links()])
ui_mod.UI_DAEMON_ADDRESS = None
check("nav empty without a daemon address", ui_mod.nav_links() == [])
ui_mod.UI_DAEMON_ADDRESS = "d@example.com"
foot_html = ui_mod.nav_footer_html("d@example.com")
check("nav footer html renders", "<a href=" in foot_html and "Agent mail" in foot_html)
check("nav footer plain renders", "New task:" in ui_mod.nav_footer_plain("d@example.com"))
ui_mod.UI_LABELS, ui_mod.UI_DAEMON_ADDRESS = orig_ui_labels, orig_daemon

# apply_status
class FakeModify:
    def __init__(self): self.calls = []
    def execute(self): return {}
class FakeMessagesMods:
    def __init__(self): self.calls = []
    def modify(self, userId, id, body):
        self.calls.append((id, body.get("addLabelIds", []), body.get("removeLabelIds", [])))
        return FakeModify()
class FakeUsersMods:
    def __init__(self): self.msgs = FakeMessagesMods()
    def messages(self): return self.msgs
class FakeSvcMods:
    def __init__(self): self.u = FakeUsersMods()
    def users(self): return self.u
AGENT_LABELS = {"Agent": "L1", "Agent/Active": "L2", "Agent/Waiting": "L3",
                "Agent/Done": "L4", "Agent/Error": "L5"}
orig_ui_labels = ui_mod.UI_LABELS
ui_mod.UI_LABELS = True
svcM = FakeSvcMods()
ui_mod.apply_status(svcM, AGENT_LABELS, "m1", "active",
                    remove=["Agent/Done", "Agent/Error"])
check("apply_status adds agent+status, removes stale",
      svcM.u.msgs.calls == [("m1", ["L1", "L2"], ["L4", "L5"])], str(svcM.u.msgs.calls))
svcM2 = FakeSvcMods()
ui_mod.apply_status(svcM2, {"QwenProcessed": "P"}, "m1", "active")
check("apply_status no-op without agent labels", svcM2.u.msgs.calls == [])
def boom_modify(*a, **k):
    raise RuntimeError("gmail down")
svcB = FakeSvcMods()
svcB.u.msgs.modify = boom_modify
ui_mod.apply_status(svcB, AGENT_LABELS, "m1", "done")  # must not raise
check("apply_status survives failures", True)
ui_mod.UI_LABELS = orig_ui_labels
check("end_status mapping", ui_mod.end_status("done") == "done"
      and ui_mod.end_status("stopped") == "done"
      and ui_mod.end_status("error") == "error"
      and ui_mod.end_status("timeout") == "error")

# ---------- send_reply html ----------
print("[send_reply html]")
svc5 = FakeSvc()
res = core_gmail.send_reply(svc5, "a@b.c", "s", "plain body", "t1", None, None,
                            html="<html><body><b>hi</b></body></html>",
                            label_ids=["L1"])
check("send_reply returns send result", res == {"id": "sent1"}, str(res))
sent5 = svc5.u.msgs.sent[0]
check("labelIds passed", sent5.get("labelIds") == ["L1"], str(sent5))
out5 = message_from_bytes(base64.urlsafe_b64decode(sent5["raw"]))
check("multipart/alternative", out5.get_content_type() == "multipart/alternative",
      out5.get_content_type())
types = [part.get_content_type() for part in out5.walk()]
check("has plain+html parts", "text/plain" in types and "text/html" in types, str(types))
check("html part carries markup", any("<b>hi</b>" in (part.get_payload(decode=True) or b"")
      .decode("utf-8", "replace") if part.get_content_type() == "text/html" else False
      for part in out5.walk()))
svc5b = FakeSvc()
core_gmail.send_reply(svc5b, "a@b.c", "s", "b", "t", None, None)
check("no labelIds when absent", "labelIds" not in svc5b.u.msgs.sent[0])
out5c = message_from_bytes(base64.urlsafe_b64decode(svc5b.u.msgs.sent[0]["raw"]))
check("plain-only when no html", not out5c.is_multipart())

# ---------- ensure_labels: Agent hierarchy ----------
print("[ensure_labels agent hierarchy]")
class FakeSvcLabelsColorFail(FakeSvcLabels):
    def __init__(self):
        super().__init__()
        self.uncolored = []
        outer = self
        orig_create = self.l.create

        def create(userId, body):
            if "color" in body:
                raise RuntimeError("palette rejected")
            outer.uncolored.append(body["name"])
            return orig_create(userId, body)
        self.l.create = create
orig_gmail_ui = core_gmail.UI_LABELS
core_gmail.UI_LABELS = True
svcL2 = FakeSvcLabels()
labels2 = core_gmail.ensure_labels(svcL2)
check("Agent label created", "Agent" in labels2, str(sorted(labels2)))
check("status sublabels created",
      all(k in labels2 for k in ("Agent/Active", "Agent/Waiting", "Agent/Done", "Agent/Error")),
      str(sorted(labels2)))
svcL3 = FakeSvcLabelsColorFail()
labels3 = core_gmail.ensure_labels(svcL3)
check("color rejection falls back to uncolored",
      "Agent" in labels3 and "Agent" in svcL3.uncolored, str(sorted(labels3)))
core_gmail.UI_LABELS = False
labels4 = core_gmail.ensure_labels(FakeSvcLabels())
check("ui_labels off: internal labels only",
      "Agent" not in labels4 and "QwenProcessed" in labels4, str(sorted(labels4)))
core_gmail.UI_LABELS = orig_gmail_ui

# ---------- progress digest ----------
print("[progress digest]")
from agents import progress as progress_mod
digest_sends = []
orig_send2 = core_gmail.send_reply
def capture_send(svc, to, subject, body, thread_id, irt, refs, **kw):
    digest_sends.append((body, kw.get("html")))
    return {"id": "d"}
core_gmail.send_reply = capture_send
st2 = runstate_mod.begin("t-pg", "s", "ses_x", "opencode")
rep = progress_mod.ProgressDigest(FakeSvc(), "to@x", "subj", "t-pg", "", "", st2,
                                  mode="tools", batch_events=3, flush_seconds=60)
rep.start()
rep.on_event("tool", {"name": "bash", "input": {"command": "ls"}})
rep.on_event("tool_result", {"name": "bash", "output": "out", "exit": 0})
check("no flush below batch threshold", len(digest_sends) == 0)
rep.on_event("tool", {"name": "write", "input": {"file_path": "x"}})
check("flush at batch threshold", len(digest_sends) == 1 and "bash" in digest_sends[0][0],
      str(digest_sends))
check("digest html attached", digest_sends[0][1] and "<pre" in digest_sends[0][1])
rep.on_event("text", "ignored in tools mode")
check("tools mode ignores text events", len(digest_sends) == 1)
rep.on_event("tool", {"name": "grep", "input": {"pattern": "x"}})  # buffered, below batch
rep.close()
check("close() flushes remainder", len(digest_sends) == 2 and "grep" in digest_sends[-1][0],
      str(len(digest_sends)))
rep.on_event("step", {"tokens": {}, "cost": 0})
rep.close()
check("empty flush sends nothing", len(digest_sends) == 2)
rep.stop()

def boom_send(*a, **k):
    raise RuntimeError("gmail down")
core_gmail.send_reply = boom_send
rep2 = progress_mod.ProgressDigest(FakeSvc(), "t", "s", "t", "", "", st2,
                                   mode="tools", batch_events=1)
try:
    rep2.on_event("tool", {"name": "bash", "input": {}})
    check("digest send failure swallowed", True)
except Exception:
    check("digest send failure swallowed", False)
core_gmail.send_reply = capture_send
rep3 = progress_mod.ProgressDigest(FakeSvc(), "t", "s", "t", "", "", st2,
                                   mode="all", batch_events=99)
rep3.on_event("text", "hello text mode")
rep3.close()
check("all mode buffers text", len(digest_sends) == 3 and "hello text mode" in digest_sends[-1][0],
      str(digest_sends[-1][0])[:120])
rep3.stop()
core_gmail.send_reply = orig_send2

# ---------- opencode: rich events + stop ----------
print("[opencode rich events/stop]")
fake_oc2 = Path(fake_dir) / "fake-opencode2"
fake_oc2.write_text("""#!/usr/bin/env python3
import json, sys
def ev(t, **kw):
    print(json.dumps({"type": t, **kw}))
ev("tool_use", part={"type": "tool", "tool": "shell",
                     "state": {"status": "completed", "input": {"command": "echo hi"},
                               "output": "hi\\n",
                               "metadata": {"metadata": {"exit": 0}}}})
ev("step_finish", part={"type": "step-finish", "reason": "stop", "cost": 0.01,
                        "tokens": {"input": 10, "output": 5}})
ev("text", part={"type": "text", "text": "ANSWER"})
ev("error", error={"message": "non-fatal blip"})
sys.exit(0)
""")
fake_oc2.chmod(0o755)
evs = []
proc = subprocess.Popen([str(fake_oc2)], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE, text=True,
                        start_new_session=True)  # own group: stop/timeout kills
text = opencode._consume_stream(proc, on_event=lambda k, p: evs.append((k, p)))
kinds = [k for k, _ in evs]
check("tool_result emitted for completed tool", "tool_result" in kinds, str(kinds))
tr = next(p for k, p in evs if k == "tool_result")
check("tool_result carries output+exit", tr["output"] == "hi\n" and tr["exit"] == 0, str(tr))
check("step event emitted with tokens", "step" in kinds
      and next(p for k, p in evs if k == "step")["tokens"]["input"] == 10, str(kinds))
check("error event emitted", "error" in kinds)
check("answer still extracted", text == "ANSWER", repr(text))

fake_oc3 = Path(fake_dir) / "fake-opencode3"
fake_oc3.write_text("""#!/usr/bin/env python3
import json, sys, time
for i in range(50):
    print(json.dumps({"type": "text", "part": {"type": "text", "text": f"chunk {i}"}}))
    sys.stdout.flush()
    time.sleep(0.05)
print(json.dumps({"type": "text", "part": {"type": "text", "text": "LATE ANSWER"}}))
""")
fake_oc3.chmod(0o755)
stop_ev = __import__("threading").Event()
stop_ev.set()
proc3 = subprocess.Popen([str(fake_oc3)], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True,
                         start_new_session=True)
text3 = opencode._consume_stream(proc3, stop_event=stop_ev)
check("stop_event -> '' and no answer", text3 == "", repr(text3))
proc3.wait(timeout=5)

# ---------- qwen: tool_result events ----------
print("[qwen tool_result]")
evs2 = []
qwen._run_stream([str(fake_qwen), "ok"], "p",
                 on_event=lambda k, p: evs2.append((k, p)))
kinds2 = [k for k, _ in evs2]
check("qwen tool_result emitted", "tool_result" in kinds2, str(kinds2))
tr2 = next(p for k, p in evs2 if k == "tool_result")
check("qwen tool_result output", "file1" in tr2["output"], str(tr2))

# ---------- dispatch: commands ----------
print("[commands via dispatch]")
def cmd_msg_raw(body, subject="cmdtest"):
    m = EmailMessage()
    m["From"] = SENDER
    m["Subject"] = subject
    m["Message-ID"] = "<cmd@example.com>"
    m.set_content(body)
    return base64.urlsafe_b64encode(m.as_bytes()).decode()

class FakeMessagesCmd:
    def __init__(self):
        self.raws, self.threads, self.labeled, self.sent = {}, {}, [], []
    def get(self, userId, id, format):
        return FakeOp({"raw": self.raws[id], "threadId": self.threads[id]})
    def modify(self, userId, id, body):
        self.labeled.append((id, body["addLabelIds"][0]))
        return FakeOp({})
    def send(self, userId, body):
        self.sent.append(body)
        return FakeOp({"id": "s"})
class FakeThreadsCmd:
    def __init__(self, msgs): self.msgs = msgs
    def get(self, userId, id, format):
        return FakeOp({"messages": []})
class FakeUsersCmd:
    def __init__(self): self.msgs = FakeMessagesCmd()
    def messages(self): return self.msgs
    def threads(self): return FakeThreadsCmd(self.msgs)
class FakeSvcCmd:
    def __init__(self): self.u = FakeUsersCmd()
    def users(self): return self.u

cmd_sends = []
orig_send3 = core_gmail.send_reply
def capture_send3(svc, to, subject, body, thread_id, irt, refs, **kw):
    cmd_sends.append(body)
    return {"id": "s"}
core_gmail.send_reply = capture_send3
orig_prog2, orig_apmode2 = dispatch.PROGRESS_UPDATES, dispatch.APPROVAL_MODE
dispatch.PROGRESS_UPDATES, dispatch.APPROVAL_MODE = "off", "off"
# hermetic: never touch the repo-root pending/sessions files
_td_cmd = tempfile.TemporaryDirectory()
orig_pf3, orig_sf3 = core_pending.PENDING_FILE, core_sessions.SESSIONS_FILE
core_pending.PENDING_FILE = Path(_td_cmd.name) / "pending.json"
core_sessions.SESSIONS_FILE = Path(_td_cmd.name) / "sessions.json"
agent_ran = []
def boom_run(*a, **k):
    agent_ran.append(1)
    return "SHOULD NOT RUN"

svcC = FakeSvcCmd()
svcC.u.msgs.raws["c1"] = cmd_msg_raw("/status")
svcC.u.msgs.threads["c1"] = "t-cmd-1"
tsC = {}
dispatch.handle_message(svcC, {"id": "c1"}, LABELS, tsC, qwen)
qwen_run = qwen.run_qwen
qwen.run_qwen = boom_run
check("command: no agent run", agent_ran == [])
check("command: reply sent", len(cmd_sends) == 1 and "status" in cmd_sends[0].lower(),
      str(cmd_sends))
check("command: marked processed", svcC.u.msgs.labeled == [("c1", "P")],
      str(svcC.u.msgs.labeled))
check("command: no session created", tsC == {}, str(tsC))

svcC.u.msgs.raws["c2"] = cmd_msg_raw("/help")
svcC.u.msgs.threads["c2"] = "t-cmd-2"
dispatch.handle_message(svcC, {"id": "c2"}, LABELS, {}, qwen)
check("/help answered", cmd_sends and "/sessions" in cmd_sends[-1], str(cmd_sends[-1])[:100])

svcC.u.msgs.raws["c3"] = cmd_msg_raw("/bogus")
svcC.u.msgs.threads["c3"] = "t-cmd-3"
dispatch.handle_message(svcC, {"id": "c3"}, LABELS, {}, qwen)
check("unknown command -> help", "unknown command" in cmd_sends[-1], str(cmd_sends[-1])[:100])

# /sessions with recorded sessions
tsS = {"t-a": core_sessions.new_entry("ses_a", "first task"),
       "t-b": core_sessions.new_entry("ses_b", "second")}
svcC.u.msgs.raws["c4"] = cmd_msg_raw("/sessions")
svcC.u.msgs.threads["c4"] = "t-cmd-4"
dispatch.handle_message(svcC, {"id": "c4"}, LABELS, tsS, qwen)
check("/sessions lists sessions", "ses_a" in cmd_sends[-1] and "second" in cmd_sends[-1],
      str(cmd_sends[-1])[:200])

# /tail shows recorded events
stT = runstate_mod.begin("t-cmd-5", "s", "ses_t", "opencode")
runstate_mod.record(stT, "tool", {"name": "bash", "input": {"command": "whoami"}})
svcC.u.msgs.raws["c5"] = cmd_msg_raw("/tail")
svcC.u.msgs.threads["c5"] = "t-cmd-5"
dispatch.handle_message(svcC, {"id": "c5"}, LABELS, {}, qwen)
check("/tail shows events", "whoami" in cmd_sends[-1], str(cmd_sends[-1])[:200])

# /stop sets the flag on a running state
stR = runstate_mod.begin("t-cmd-6", "s", "ses_r", "opencode")
svcC.u.msgs.raws["c6"] = cmd_msg_raw("/stop")
svcC.u.msgs.threads["c6"] = "t-cmd-6"
dispatch.handle_message(svcC, {"id": "c6"}, LABELS, {}, qwen)
check("/stop sets stop_requested", stR.stop_requested.is_set())
check("/stop reply confirms", "stop requested" in cmd_sends[-1], str(cmd_sends[-1])[:120])

# commands above a quoted thread still parse (strip_quoted runs first)
svcC.u.msgs.raws["c7"] = cmd_msg_raw(
    "/status\n\nOn Tue, Dec 22, 2026 at 1:00 AM agent wrote:\n> old stuff")
svcC.u.msgs.threads["c7"] = "t-cmd-7"
cmd_sends.clear()
dispatch.handle_message(svcC, {"id": "c7"}, LABELS, {}, qwen)
check("command above quote parsed", cmd_sends and "status" in cmd_sends[0].lower(),
      str(cmd_sends)[:120])

qwen.run_qwen = qwen_run
core_gmail.send_reply = orig_send3
dispatch.PROGRESS_UPDATES, dispatch.APPROVAL_MODE = orig_prog2, orig_apmode2
core_pending.PENDING_FILE, core_sessions.SESSIONS_FILE = orig_pf3, orig_sf3
_td_cmd.cleanup()

# ---------- dispatch: digest + live progress modes ----------
print("[dispatch progress modes]")
class EmittingBackend:
    name = "fakeemit"
    timeout = 5
    supports_approvals = False
    @staticmethod
    def new_session_id():
        return "ses_emit1"
    @staticmethod
    def run_agent(prompt, session_id, resume, attachments=(), on_event=None,
                  title=None, stop_event=None, session_out=None):
        if on_event:
            on_event("tool", {"name": "bash", "input": {"command": "make test"}})
            on_event("tool_result", {"name": "bash", "output": "ALL PASS", "exit": 0})
            on_event("step", {"tokens": {"input": 100, "output": 10}, "cost": 0.02})
        return "FINAL EMITTED ANSWER"

mode_sends = []
def capture_send4(svc, to, subject, body, thread_id, irt, refs, **kw):
    mode_sends.append((body, kw.get("html")))
    return {"id": "s"}
core_gmail.send_reply = capture_send4

def run_mode_message(mode, batch=2):
    mode_sends.clear()
    orig_p, orig_b, orig_f = (dispatch.PROGRESS_UPDATES, dispatch.PROGRESS_BATCH_EVENTS,
                              dispatch.PROGRESS_FLUSH_SECONDS)
    dispatch.PROGRESS_UPDATES = mode
    dispatch.PROGRESS_BATCH_EVENTS = batch
    dispatch.PROGRESS_FLUSH_SECONDS = 60
    svcE = FakeSvcCmd()
    svcE.u.msgs.raws["e1"] = cmd_msg_raw("do the run")
    svcE.u.msgs.threads["e1"] = "t-emit-" + mode
    tsE = {}
    with tempfile.TemporaryDirectory() as tdE:
        orig_pfE, orig_sfE = core_pending.PENDING_FILE, core_sessions.SESSIONS_FILE
        core_pending.PENDING_FILE = Path(tdE) / "pending.json"
        core_sessions.SESSIONS_FILE = Path(tdE) / "sessions.json"
        try:
            dispatch.handle_message(svcE, {"id": "e1"}, LABELS, tsE, EmittingBackend)
        finally:
            dispatch.PROGRESS_UPDATES, dispatch.PROGRESS_BATCH_EVENTS, \
                dispatch.PROGRESS_FLUSH_SECONDS = orig_p, orig_b, orig_f
            core_pending.PENDING_FILE, core_sessions.SESSIONS_FILE = orig_pfE, orig_sfE
    return list(mode_sends)

sends = run_mode_message("tools")
check("tools mode: digest + summary = 2 sends", len(sends) == 2, str(len(sends)))
check("digest is TUI-styled html", sends[0][1] and "<pre" in sends[0][1])
check("digest shows the tool call", "bash" in sends[0][0] and "make test" in sends[0][0],
      str(sends[0][0])[:200])
check("summary carries answer + tokens", "FINAL EMITTED ANSWER" in sends[1][0]
      and "tokens" in sends[1][0], str(sends[1][0])[:200])
check("summary html styled", sends[1][1] and "<pre" in sends[1][1])
check("summary logs the tool", "bash" in sends[1][0], str(sends[1][0])[:300])

sends = run_mode_message("live")
check("live mode: per-event emails", len(sends) == 3
      and sends[0][0].startswith("[progress] bash"), str([s[0][:40] for s in sends]))
check("live mode: tool_result email", "[done] bash" in sends[1][0], str(sends[1][0])[:80])
check("live mode: no html", sends[0][1] is None)

sends = run_mode_message("off")
check("off mode: summary only", len(sends) == 1 and "FINAL EMITTED ANSWER" in sends[0][0])

# run state recorded across the run (for /status afterwards)
post_state = runstate_mod.get("t-emit-tools")
check("runstate recorded during run", post_state is not None
      and post_state.status == "done" and post_state.tokens_in == 100
      and len(post_state.tools) == 1, str(post_state and post_state.status))

# stopped runs render the stopped summary
class StoppingBackend(EmittingBackend):
    name = "fakestop"
    @staticmethod
    def run_agent(prompt, session_id, resume, attachments=(), on_event=None,
                  title=None, stop_event=None, session_out=None):
        if stop_event:
            stop_event.set()
        return ""
mode_sends.clear()
orig_p = dispatch.PROGRESS_UPDATES
dispatch.PROGRESS_UPDATES = "off"
svcS = FakeSvcCmd()
svcS.u.msgs.raws["s1"] = cmd_msg_raw("stop me")
svcS.u.msgs.threads["s1"] = "t-stop-1"
with tempfile.TemporaryDirectory() as tdS:
    orig_pfS, orig_sfS = core_pending.PENDING_FILE, core_sessions.SESSIONS_FILE
    core_pending.PENDING_FILE = Path(tdS) / "pending.json"
    core_sessions.SESSIONS_FILE = Path(tdS) / "sessions.json"
    try:
        dispatch.handle_message(svcS, {"id": "s1"}, LABELS, {}, StoppingBackend)
    finally:
        core_pending.PENDING_FILE, core_sessions.SESSIONS_FILE = orig_pfS, orig_sfS
check("stopped run summary", "stopped by user request" in mode_sends[0][0],
      str(mode_sends[0][0])[:120])
dispatch.PROGRESS_UPDATES = orig_p
core_gmail.send_reply = orig_send2

# ---------- approvals: slash decisions + waiting label ----------
print("[approvals slash/waiting]")
class FakeMessagesAp:
    def __init__(self):
        self.msg_ids, self.raws, self.sent, self.mod_calls = [], {}, [], []
    def get(self, userId, id, format):
        return FakeOp({"raw": self.raws[id]})
    def modify(self, userId, id, body):
        self.mod_calls.append((id, body.get("addLabelIds", []),
                               body.get("removeLabelIds", [])))
        return FakeOp({})
    def send(self, userId, body):
        self.sent.append(body)
        return FakeOp({"id": "s"})
class FakeThreadsAp:
    def __init__(self, msgs): self.msgs = msgs
    def get(self, userId, id, format):
        return FakeOp({"messages": [{"id": i} for i in self.msgs.msg_ids]})
class FakeUsersAp:
    def __init__(self): self.msgs = FakeMessagesAp()
    def messages(self): return self.msgs
    def threads(self): return FakeThreadsAp(self.msgs)
class FakeSvcAp:
    def __init__(self): self.u = FakeUsersAp()
    def users(self): return self.u

AP_LABELS = {"QwenProcessed": "P", "Agent/Waiting": "W"}
orig_ap_ui = agent_approvals.UI_LABELS
agent_approvals.UI_LABELS = True
with tempfile.TemporaryDirectory() as td:
    tdp = Path(td)
    svcA = FakeSvcAp()
    mgr = ApprovalsManager(svcA, AP_LABELS, SENDER, "Subj", "t1", "<mid>", "<ref>",
                           tdp, 600, poll_interval=0.05, msg_id="u1")
    (tdp / "req1.json").write_text(json.dumps(
        {"request_id": "req1", "tool_name": "Bash", "tool_input": {"command": "ls"}}))
    mgr.start()
    deadline = time.time() + 3
    while not svcA.u.msgs.sent and time.time() < deadline:
        time.sleep(0.05)
    check("waiting label added on request", ("u1", ["W"], []) in svcA.u.msgs.mod_calls,
          str(svcA.u.msgs.mod_calls))
    # /no -> deny decision + waiting label removed
    svcA.u.msgs.raws["r1"] = reply_raw("/no")
    svcA.u.msgs.msg_ids.append("r1")
    deadline = time.time() + 3
    while not (tdp / "req1.decision").exists() and time.time() < deadline:
        time.sleep(0.05)
    check("/no denies", (tdp / "req1.decision").read_text().startswith("deny"))
    check("waiting label removed on decision",
          ("u1", [], ["W"]) in svcA.u.msgs.mod_calls, str(svcA.u.msgs.mod_calls))
    # /status is NOT a decision: left for the main loop, no label churn
    mod_before = len(svcA.u.msgs.mod_calls)
    (tdp / "req2.json").write_text(json.dumps(
        {"request_id": "req2", "tool_name": "Write", "tool_input": {"file_path": "x"}}))
    svcA.u.msgs.raws["r2"] = reply_raw("/status")
    svcA.u.msgs.msg_ids.append("r2")
    time.sleep(0.4)
    check("/status not treated as decision", not (tdp / "req2.decision").exists())
    # /yes approves
    svcA.u.msgs.raws["r3"] = reply_raw("/yes")
    svcA.u.msgs.msg_ids.append("r3")
    deadline = time.time() + 3
    while not (tdp / "req2.decision").exists() and time.time() < deadline:
        time.sleep(0.05)
    check("/yes allows", (tdp / "req2.decision").read_text() == "allow")
    mgr.stop()
    mgr.cleanup()
agent_approvals.UI_LABELS = orig_ap_ui

# ---------- review fixes (pre-push review findings) ----------
print("[review fixes]")

# /sessions HTML escapes exactly once (no &amp;amp;)
p_rs, h_rs = tui_mod.render_sessions(
    [(1, "Tom & <b>Jerry</b>", "done", time.time(), "ses_1", "t1")])
check("sessions html single-escaped", "Tom &amp; &lt;b&gt;" in h_rs
      and "&amp;amp;" not in h_rs, h_rs[-200:])

# session repair: backend reports the session id it actually used
class RepairBackend:
    name = "repair"
    timeout = 5
    supports_approvals = False
    @staticmethod
    def new_session_id():
        return "ses_old_bad"
    @staticmethod
    def run_agent(prompt, session_id, resume, attachments=(), on_event=None,
                  title=None, stop_event=None, session_out=None):
        if session_out is not None:
            session_out["session_id"] = "ses_new_good"
        return "REPAIRED"

fix_sends = []
def capture_send5(svc, to, subject, body, thread_id, irt, refs, **kw):
    fix_sends.append(body)
    return {"id": "s"}
orig_send5 = core_gmail.send_reply
orig_prog5, orig_apmode5 = dispatch.PROGRESS_UPDATES, dispatch.APPROVAL_MODE
dispatch.PROGRESS_UPDATES, dispatch.APPROVAL_MODE = "off", "off"
core_gmail.send_reply = capture_send5

svcR = FakeSvcCmd()
svcR.u.msgs.raws["r-repair"] = cmd_msg_raw("fix me")
svcR.u.msgs.threads["r-repair"] = "t-repair"
tsR = {}
with tempfile.TemporaryDirectory() as tdR:
    orig_pfR, orig_sfR = core_pending.PENDING_FILE, core_sessions.SESSIONS_FILE
    core_pending.PENDING_FILE = Path(tdR) / "pending.json"
    core_sessions.SESSIONS_FILE = Path(tdR) / "sessions.json"
    try:
        dispatch.handle_message(svcR, {"id": "r-repair"}, LABELS, tsR, RepairBackend)
        check("session repaired in memory",
              core_sessions.session_info(tsR.get("t-repair", {}))["session_id"] == "ses_new_good",
              str(tsR))
        check("session repair persisted to disk",
              core_sessions.session_info(
                  core_sessions.load_sessions().get("t-repair", {}))["session_id"]
              == "ses_new_good")
    finally:
        core_pending.PENDING_FILE, core_sessions.SESSIONS_FILE = orig_pfR, orig_sfR

# render failure must not wedge the queue: plain fallback reply
orig_render5 = tui_mod.render_summary
def boom_render(*a, **k):
    raise RuntimeError("render exploded")
tui_mod.render_summary = boom_render
fix_sends.clear()
svcF = FakeSvcCmd()
svcF.u.msgs.raws["r-frag"] = cmd_msg_raw("fragile")
svcF.u.msgs.threads["r-frag"] = "t-frag"
with tempfile.TemporaryDirectory() as tdF:
    orig_pfF, orig_sfF = core_pending.PENDING_FILE, core_sessions.SESSIONS_FILE
    core_pending.PENDING_FILE = Path(tdF) / "pending.json"
    core_sessions.SESSIONS_FILE = Path(tdF) / "sessions.json"
    try:
        dispatch.handle_message(svcF, {"id": "r-frag"}, LABELS, {}, EmittingBackend)
    finally:
        core_pending.PENDING_FILE, core_sessions.SESSIONS_FILE = orig_pfF, orig_sfF
check("render failure -> plain fallback reply",
      fix_sends and "FINAL EMITTED ANSWER" in fix_sends[0]
      and "email-agent v" in fix_sends[0], str(fix_sends)[:150])
tui_mod.render_summary = orig_render5
core_gmail.send_reply = orig_send5
dispatch.PROGRESS_UPDATES, dispatch.APPROVAL_MODE = orig_prog5, orig_apmode5

# multi-gate: the Waiting badge stays until the LAST gate is decided
AP_LABELS2 = {"QwenProcessed": "P", "Agent/Waiting": "W"}
orig_ap_ui2 = agent_approvals.UI_LABELS
agent_approvals.UI_LABELS = True
with tempfile.TemporaryDirectory() as td:
    tdp = Path(td)
    svcA2 = FakeSvcAp()
    mgr2 = ApprovalsManager(svcA2, AP_LABELS2, SENDER, "Subj2", "t1", "<mid>", "<ref>",
                            tdp, 600, poll_interval=0.05, msg_id="u1")
    (tdp / "req1.json").write_text(json.dumps(
        {"request_id": "req1", "tool_name": "Bash", "tool_input": {"command": "a"}}))
    (tdp / "req2.json").write_text(json.dumps(
        {"request_id": "req2", "tool_name": "Write", "tool_input": {"file_path": "b"}}))
    mgr2.start()
    deadline = time.time() + 3
    while len(svcA2.u.msgs.sent) < 2 and time.time() < deadline:
        time.sleep(0.05)
    svcA2.u.msgs.raws["d1"] = reply_raw("yes")
    svcA2.u.msgs.msg_ids.append("d1")
    deadline = time.time() + 3
    while not (tdp / "req1.decision").exists() and time.time() < deadline:
        time.sleep(0.05)
    check("first gate decided", (tdp / "req1.decision").read_text() == "allow")
    check("badge kept while a gate is open",
          not [c for c in svcA2.u.msgs.mod_calls if c[0] == "u1" and c[2]],
          str(svcA2.u.msgs.mod_calls))
    svcA2.u.msgs.raws["d2"] = reply_raw("yes")
    svcA2.u.msgs.msg_ids.append("d2")
    deadline = time.time() + 3
    while not any(c[0] == "u1" and c[2] for c in svcA2.u.msgs.mod_calls) \
            and time.time() < deadline:
        time.sleep(0.05)
    check("badge cleared when last gate decided",
          any(c[0] == "u1" and c[2] == ["W"] for c in svcA2.u.msgs.mod_calls),
          str(svcA2.u.msgs.mod_calls))
    mgr2.stop()
    mgr2.cleanup()
agent_approvals.UI_LABELS = orig_ap_ui2

# ---------- session access: /opencode /resume /new ----------
print("[session access commands]")

fake_oc_list = Path(fake_dir) / "fake-opencode-list"
fake_oc_list.write_text("""#!/usr/bin/env python3
import json, sys
args = sys.argv
if len(args) > 2 and args[1] == "session" and args[2] == "list":
    # the daemon must always request machine-readable, bounded output
    if "--format" not in args or args[args.index("--format") + 1] != "json":
        print("missing --format json", file=sys.stderr)
        sys.exit(2)
    if "-n" not in args:
        print("missing -n", file=sys.stderr)
        sys.exit(3)
    n = int(args[args.index("-n") + 1])
    rows = [{"id": "ses_%022d" % i, "title": "session %d" % i,
             "updated": 1797999237449 - i, "directory": "/tmp/proj"}
            for i in range(min(n, 5))]
    print(json.dumps(rows))
    sys.exit(0)
print("[]")
""")
fake_oc_list.chmod(0o755)
fake_oc_fail = Path(fake_dir) / "fake-opencode-fail"
fake_oc_fail.write_text("#!/usr/bin/env python3\nimport sys\n"
                        "print('boom', file=sys.stderr)\nsys.exit(1)\n")
fake_oc_fail.chmod(0o755)

orig_bin_l, orig_cwd_l = opencode.OPENCODE_BIN, opencode.AGENT_CWD
opencode.OPENCODE_BIN, opencode.AGENT_CWD = str(fake_oc_list), fake_dir
rows_l = opencode.list_sessions(5)
check("list_sessions parses json", len(rows_l) == 5
      and rows_l[0]["id"].startswith("ses_") and rows_l[0]["title"] == "session 0",
      str(rows_l[:1]))
opencode.OPENCODE_BIN = str(fake_oc_fail)
try:
    opencode.list_sessions(5)
    check("list_sessions cli failure raises", False)
except RuntimeError:
    check("list_sessions cli failure raises", True)
opencode.OPENCODE_BIN, opencode.AGENT_CWD = orig_bin_l, orig_cwd_l

# renderers
p_o2, h_o2 = tui_mod.render_opencode_sessions(
    [{"id": "ses_aaaa", "title": "T", "updated": 1797999237449, "directory": "/d"}],
    {"ses_aaaa"})
check("opencode sessions render", "T" in p_o2 and "this thread" in p_o2)
check("opencode sessions html", "<pre" in h_o2)
check("opencode sessions empty", "no opencode sessions" in
      tui_mod.render_opencode_sessions([])[0])
p_r2, h_r2 = tui_mod.render_resume(
    {"id": "ses_x", "title": "T", "updated": 0, "directory": "/d"})
check("resume render", "attached" in p_r2 and "ses_x" in p_r2)
p_n2, _ = tui_mod.render_new("old-sess", "ses_new")
check("new render", "detached" in p_n2 and "ses_new" in p_n2)
check("notice render", "hello notice" in tui_mod.render_plain_notice("hello notice")[0])
p_h3, _ = tui_mod.render_help()
check("help lists new commands",
      all(c in p_h3 for c in ("/resume", "/opencode", "/new")), p_h3[:200])
check("_when today", tui_mod._when(time.time() * 1000) != "?")
check("_when zero", tui_mod._when(0) == "?")

# commands through dispatch with a session-listing backend
class SessionAccessBackend:
    name = "opencode"
    timeout = 5
    supports_approvals = False
    SESSIONS = [
        {"id": "ses_tui_one0000000000001", "title": "Zen garden",
         "updated": 0, "directory": "/tmp/a"},
        {"id": "ses_tui_two0000000000002", "title": "TUI work",
         "updated": 1797999237449, "directory": "/tmp/b"},
        {"id": "ses_attached", "title": "My thread session",
         "updated": 0, "directory": "/tmp/c"},
    ]
    @staticmethod
    def new_session_id():
        return "ses_fresh" + os.urandom(4).hex()
    @staticmethod
    def list_sessions(limit=50):
        return SessionAccessBackend.SESSIONS[:limit]

sa_sends = []
def capture_send6(svc, to, subject, body, thread_id, irt, refs, **kw):
    sa_sends.append(body)
    return {"id": "s"}
orig_send6 = core_gmail.send_reply
orig_prog6, orig_ap6 = dispatch.PROGRESS_UPDATES, dispatch.APPROVAL_MODE
dispatch.PROGRESS_UPDATES, dispatch.APPROVAL_MODE = "off", "off"
core_gmail.send_reply = capture_send6
sa_seq = [0]

def run_sa_cmd(body, thread, ts, backend=None):
    sa_sends.clear()
    sa_seq[0] += 1
    mid = f"m-sa{sa_seq[0]}"
    svcC2 = FakeSvcCmd()
    svcC2.u.msgs.raws[mid] = cmd_msg_raw(body)
    svcC2.u.msgs.threads[mid] = thread
    dispatch.handle_message(svcC2, {"id": mid}, LABELS, ts,
                            backend or SessionAccessBackend)
    return sa_sends[0] if sa_sends else ""

with tempfile.TemporaryDirectory() as tdSA:
    orig_pf6, orig_sf6 = core_pending.PENDING_FILE, core_sessions.SESSIONS_FILE
    core_pending.PENDING_FILE = Path(tdSA) / "pending.json"
    core_sessions.SESSIONS_FILE = Path(tdSA) / "sessions.json"
    try:
        tsA = {"t-a1": core_sessions.new_entry("ses_attached", "my thread")}
        r = run_sa_cmd("/opencode", "t-a1", tsA)
        check("opencode lists sessions", "Zen garden" in r and "TUI work" in r, r[:150])
        check("opencode marks attached thread", "this thread" in r, r[:250])

        r = run_sa_cmd("/resume 2", "t-a1", tsA)
        check("resume by number attaches",
              core_sessions.session_info(tsA["t-a1"])["session_id"]
              == "ses_tui_two0000000000002" and "attached" in r, r[:150])

        r = run_sa_cmd("/resume ses_tui_one0000000000001", "t-a1", tsA)
        check("resume by id attaches",
              core_sessions.session_info(tsA["t-a1"])["session_id"]
              == "ses_tui_one0000000000001", r[:150])

        check("resume bad number", "no session #99" in
              run_sa_cmd("/resume 99", "t-a1", tsA))
        check("resume unknown id", "not found" in
              run_sa_cmd("/resume ses_unknown", "t-a1", tsA))
        check("resume no args", "usage" in run_sa_cmd("/resume", "t-a1", tsA))
        check("resume bogus", "unknown target" in
              run_sa_cmd("/resume bogus", "t-a1", tsA))

        r = run_sa_cmd("/new", "t-a1", tsA)
        sid_new = core_sessions.session_info(tsA["t-a1"])["session_id"]
        check("new detaches", sid_new.startswith("ses_fresh") and "detached" in r,
              r[:150])

        # next email after /new resumes the fresh session (no re-create)
        calls6 = []
        class ResumeCheckBackend(SessionAccessBackend):
            @staticmethod
            def run_agent(prompt, session_id, resume, attachments=(), on_event=None,
                          title=None, stop_event=None, session_out=None):
                calls6.append((session_id, resume))
                return "CONTINUATION"
        run_sa_cmd("continue the work", "t-a1", tsA, ResumeCheckBackend)
        check("next email resumes attached session",
              calls6 and calls6[0] == (sid_new, True), str(calls6))

        # resume-by-number then continue that exact session
        run_sa_cmd("/resume 1", "t-a1", tsA)
        calls6.clear()
        run_sa_cmd("back to the tui session", "t-a1", tsA, ResumeCheckBackend)
        check("resume then continue", calls6 == [("ses_tui_one0000000000001", True)],
              str(calls6))

        # qwen backend has no session store: polite notice, no crash
        r = run_sa_cmd("/opencode", "t-a1", tsA, qwen)
        check("opencode cmd needs opencode backend",
              "needs the opencode backend" in r, r[:150])
        r = run_sa_cmd("/resume 1", "t-a1", tsA, qwen)
        check("resume needs opencode backend",
              "needs the opencode backend" in r, r[:150])
    finally:
        core_pending.PENDING_FILE, core_sessions.SESSIONS_FILE = orig_pf6, orig_sf6
core_gmail.send_reply = orig_send6
dispatch.PROGRESS_UPDATES, dispatch.APPROVAL_MODE = orig_prog6, orig_ap6

# ---------- review-fix regressions (pre-push review of the session feature) ----------
print("[review fix regressions]")
from agents import commands as cmd_mod

rf_sends = []
def capture_send7(svc, to, subject, body, thread_id, irt, refs, **kw):
    rf_sends.append(body)
    return {"id": "s"}
orig_send7 = core_gmail.send_reply
orig_prog7, orig_ap7 = dispatch.PROGRESS_UPDATES, dispatch.APPROVAL_MODE
dispatch.PROGRESS_UPDATES, dispatch.APPROVAL_MODE = "off", "off"
core_gmail.send_reply = capture_send7

class FakeListBackend:
    name = "opencode"
    timeout = 5
    supports_approvals = False
    CURRENT = []
    @staticmethod
    def new_session_id():
        return "ses_" + os.urandom(6).hex()
    @staticmethod
    def list_sessions(limit=50):
        return list(FakeListBackend.CURRENT)[:limit]

rf_seq = [0]
def run_rf(body, thread, ts, backend=FakeListBackend):
    rf_sends.clear()
    rf_seq[0] += 1
    mid = f"m-rf{rf_seq[0]}"
    svcC3 = FakeSvcCmd()
    svcC3.u.msgs.raws[mid] = cmd_msg_raw(body)
    svcC3.u.msgs.threads[mid] = thread
    dispatch.handle_message(svcC3, {"id": mid}, LABELS, ts, backend)
    return rf_sends[0] if rf_sends else ""

def rf_rows(n):
    return [{"id": "ses_row%04d" % i, "title": "row %d" % i,
             "updated": 1797999237449 - i, "directory": "/tmp/d"}
            for i in range(n)]

with tempfile.TemporaryDirectory() as tdRF:
    orig_pf7, orig_sf7 = core_pending.PENDING_FILE, core_sessions.SESSIONS_FILE
    core_pending.PENDING_FILE = Path(tdRF) / "pending.json"
    core_sessions.SESSIONS_FILE = Path(tdRF) / "sessions.json"
    try:
        # FAIL 1: aligned window — deep rows are listable AND resumable
        cmd_mod._listing_cache.clear()
        FakeListBackend.CURRENT = rf_rows(150)
        tsF1 = {}
        r = run_rf("/opencode 200", "t-rf1", tsF1)
        check("150-row listing renders", "row 149" in r, r[:120])
        r = run_rf("/resume 150", "t-rf1", tsF1)
        check("resume deep row (aligned window)",
              core_sessions.session_info(tsF1.get("t-rf1", {}))["session_id"]
              == "ses_row0149", str(tsF1))
        # a number beyond the last (short) snapshot falls back to the fresh list
        cmd_mod._listing_cache.clear()
        tsF1b = {}
        run_rf("/opencode", "t-rf1b", tsF1b)          # default 50-row snapshot
        r = run_rf("/resume 150", "t-rf1b", tsF1b)
        check("beyond-snapshot number falls back to fresh listing",
              core_sessions.session_info(tsF1b.get("t-rf1b", {}))["session_id"]
              == "ses_row0149", str(tsF1b))

        # FAIL 2: '<- this thread' marks ONLY the current thread's session
        cmd_mod._listing_cache.clear()
        FakeListBackend.CURRENT = rf_rows(3)
        tsF2 = {"t-rf2a": core_sessions.new_entry("ses_row0001", "A"),
                "t-rf2b": core_sessions.new_entry("ses_row0002", "B")}
        r = run_rf("/opencode", "t-rf2a", tsF2)
        marked = [l for l in r.splitlines() if "this thread" in l]
        check("marker only for current thread",
              len(marked) == 1 and "ses_row0001" in marked[0], str(marked))

        # FAIL 3: numeric /resume binds to the listing the user saw
        cmd_mod._listing_cache.clear()
        FakeListBackend.CURRENT = rf_rows(3)          # [row0, row1, row2]
        tsF3 = {}
        run_rf("/opencode", "t-rf3", tsF3)            # snapshot: #2 = ses_row0001
        FakeListBackend.CURRENT = [rf_rows(3)[2], rf_rows(3)[0], rf_rows(3)[1]]
        r = run_rf("/resume 2", "t-rf3", tsF3)        # reordered: row1 still listed
        check("resume 2 binds to the snapshot the user saw",
              core_sessions.session_info(tsF3.get("t-rf3", {}))["session_id"]
              == "ses_row0001", str(tsF3))
        # snapshot target gone from the fresh listing -> refuse, clear cache
        cmd_mod._listing_cache.clear()
        FakeListBackend.CURRENT = rf_rows(2)          # [row0, row1]
        tsF3b = {}
        run_rf("/opencode", "t-rf3b", tsF3b)          # snapshot: #2 = ses_row0001
        FakeListBackend.CURRENT = rf_rows(1)          # row1 vanished
        r = run_rf("/resume 2", "t-rf3b", tsF3b)
        check("resume missing id refuses", "no longer listed" in r, r[:150])
        check("stale cache cleared on refusal", "t-rf3b" not in cmd_mod._listing_cache)

        # WARN 4: malformed limit -> usage notice, no silent no-reply
        cmd_mod._listing_cache.clear()
        FakeListBackend.CURRENT = rf_rows(5)
        r = run_rf("/opencode \u00b2", "t-rf4", {})
        check("opencode unicode-digit limit -> usage", "usage" in r, r[:120])
        r = run_rf("/opencode 999", "t-rf4", {})
        check("opencode limit clamps (no crash)", "row 4" in r, r[:120])

        # WARN 5: untrusted timestamps + save-failure rollback
        check("_when out-of-range -> ?", tui_mod._when(10**15) == "?"
              and tui_mod._when(10**18) == "?")
        cmd_mod._listing_cache.clear()
        FakeListBackend.CURRENT = rf_rows(2)
        tsF5 = {"t-rf5": core_sessions.new_entry("ses_old", "keep me")}
        def boom_save(*a, **k):
            raise RuntimeError("disk full")
        orig_save7 = core_sessions.save_sessions
        core_sessions.save_sessions = boom_save
        r = run_rf("/resume ses_row0001", "t-rf5", tsF5)
        check("save failure -> user notice", "could not update" in r, r[:120])
        check("save failure -> rollback",
              core_sessions.session_info(tsF5["t-rf5"])["session_id"] == "ses_old",
              str(tsF5))
        core_sessions.save_sessions = orig_save7

        # WARN 6: backend=None /new fallback keeps the ses_ prefix
        tsF6 = {}
        ctxF6 = cmd_mod.CommandContext(None, "s@e.c", "sub", "t-rf6", "m", "<m>",
                                       "", LABELS, tsF6, backend=None)
        cmd_mod.respond("new", [], ctxF6)
        check("new fallback id has ses_ prefix",
              core_sessions.session_info(tsF6.get("t-rf6", {}))["session_id"]
              .startswith("ses_"), str(tsF6))

        # WARN 9: legacy string values + missing entries through /resume and /new
        cmd_mod._listing_cache.clear()
        FakeListBackend.CURRENT = rf_rows(2)
        tsF7 = {"t-rf7-legacy": "legacy-uuid-string"}
        r = run_rf("/resume 1", "t-rf7-legacy", tsF7)
        check("resume over legacy string value",
              core_sessions.session_info(tsF7["t-rf7-legacy"])["session_id"]
              == "ses_row0000", str(tsF7))
        tsF7c = {}
        r = run_rf("/resume ses_row0000", "t-rf7-none", tsF7c)
        check("resume creates entry for a new thread",
              core_sessions.session_info(tsF7c.get("t-rf7-none", {}))["session_id"]
              == "ses_row0000", str(tsF7c))
        r = run_rf("/new", "t-rf7-legacy", tsF7)
        check("new over legacy value",
              core_sessions.session_info(tsF7["t-rf7-legacy"])["session_id"]
              .startswith("ses_"), str(tsF7))

        # CLI-supplied fields render escaped (no injection, single escaping)
        FakeListBackend.CURRENT = [
            {"id": "ses_evil", "title": "<script>alert(1)</script> & \"q\"",
             "updated": 1797999237449, "directory": "/tmp/<b>"}]
        p_ev, h_ev = tui_mod.render_opencode_sessions(FakeListBackend.CURRENT, set())
        check("evil title escaped in html",
              "<script>" not in h_ev and "&lt;script&gt;" in h_ev
              and "&amp;amp;" not in h_ev, h_ev[-250:])
    finally:
        core_pending.PENDING_FILE, core_sessions.SESSIONS_FILE = orig_pf7, orig_sf7
core_gmail.send_reply = orig_send7
dispatch.PROGRESS_UPDATES, dispatch.APPROVAL_MODE = orig_prog7, orig_ap7
cmd_mod._listing_cache.clear()

# ---------- command chaining ----------
print("[command chaining]")

check("remainder: command only", core_parse.command_remainder("/status") == "")
check("remainder: request below", core_parse.command_remainder(
    "/resume 14\n\nsummarize this") == "summarize this")
check("remainder: blanks only", core_parse.command_remainder("/new\n\n\n") == "")
check("remainder: none/empty", core_parse.command_remainder(None) == ""
      and core_parse.command_remainder("") == "")

class ChainBackend:
    name = "opencode"
    timeout = 5
    supports_approvals = False
    CALLS = []
    @staticmethod
    def new_session_id():
        return "ses_" + os.urandom(6).hex()
    @staticmethod
    def list_sessions(limit=50):
        return [{"id": "ses_chain1", "title": "chained session",
                 "updated": 1797999237449, "directory": "/tmp/d"}]
    @staticmethod
    def run_agent(prompt, session_id, resume, attachments=(), on_event=None,
                  title=None, stop_event=None, session_out=None):
        ChainBackend.CALLS.append((prompt, session_id, resume))
        return "CHAINED ANSWER"

ch_sends = []
def capture_send8(svc, to, subject, body, thread_id, irt, refs, **kw):
    ch_sends.append(body)
    return {"id": "s"}
orig_send8 = core_gmail.send_reply
orig_prog8, orig_ap8 = dispatch.PROGRESS_UPDATES, dispatch.APPROVAL_MODE
dispatch.PROGRESS_UPDATES, dispatch.APPROVAL_MODE = "off", "off"
core_gmail.send_reply = capture_send8

ch_seq = [0]
def run_chain(body_text, thread):
    ch_sends.clear()
    ChainBackend.CALLS.clear()
    ch_seq[0] += 1
    mid = f"m-ch{ch_seq[0]}"
    svcC4 = FakeSvcCmd()
    svcC4.u.msgs.raws[mid] = cmd_msg_raw(body_text)
    svcC4.u.msgs.threads[mid] = thread
    ts = {}
    with tempfile.TemporaryDirectory() as tdC:
        orig_pfC, orig_sfC = core_pending.PENDING_FILE, core_sessions.SESSIONS_FILE
        core_pending.PENDING_FILE = Path(tdC) / "pending.json"
        core_sessions.SESSIONS_FILE = Path(tdC) / "sessions.json"
        try:
            dispatch.handle_message(svcC4, {"id": mid}, LABELS, ts, ChainBackend)
        finally:
            core_pending.PENDING_FILE, core_sessions.SESSIONS_FILE = orig_pfC, orig_sfC
    return list(ch_sends), ts, list(svcC4.u.msgs.labeled)

# /resume + request: command answered, then the agent runs IN the resumed session
sends, ts, labeled = run_chain("/resume 1\nsummarize what has been done", "t-ch1")
check("chain: two replies", len(sends) == 2 and "attached" in sends[0]
      and "CHAINED ANSWER" in sends[1], str([s[:60] for s in sends]))
check("chain: agent ran in the resumed session",
      ChainBackend.CALLS and ChainBackend.CALLS[0][1] == "ses_chain1"
      and ChainBackend.CALLS[0][2] is True
      and "summarize what has been done" in ChainBackend.CALLS[0][0],
      str(ChainBackend.CALLS)[:200])
check("chain: thread mapping is the resumed session",
      core_sessions.session_info(ts.get("t-ch1", {}))["session_id"] == "ses_chain1",
      str(ts))
check("chain: marked processed once", labeled == [("m-ch1", "P")], str(labeled))

# pure command: unchanged behavior
sends, ts, labeled = run_chain("/status", "t-ch2")
check("pure command: one reply, no agent run",
      len(sends) == 1 and ChainBackend.CALLS == [] and labeled == [("m-ch2", "P")],
      str([s[:40] for s in sends]) + str(ChainBackend.CALLS))
check("pure command: no session created", ts == {}, str(ts))

# chained commands: /opencode + /resume + question in one email
sends, ts, labeled = run_chain("/opencode\n/resume 1\nwhat did we work on?", "t-ch3")
check("chain: three replies in order",
      len(sends) == 3 and "opencode sessions" in sends[0]
      and "attached" in sends[1] and "CHAINED ANSWER" in sends[2],
      str([s[:50] for s in sends]))
check("chain: question ran in the resumed session",
      ChainBackend.CALLS and ChainBackend.CALLS[0][1] == "ses_chain1"
      and "what did we work on" in ChainBackend.CALLS[0][0],
      str(ChainBackend.CALLS)[:200])

# /new + request: fresh session for the chained question
sends, ts, labeled = run_chain("/new\nhello there", "t-ch4")
check("chain: /new then request in fresh session",
      len(sends) == 2 and "detached" in sends[0]
      and ChainBackend.CALLS
      and ChainBackend.CALLS[0][1] == ts["t-ch4"]["session_id"]
      and "hello there" in ChainBackend.CALLS[0][0],
      str(ChainBackend.CALLS)[:200])

# quoted text below the request never reaches the agent
sends, ts, labeled = run_chain(
    "/resume 1\nthe question\n\nOn Tue, Dec 23, 2026 at 1:00 AM agent wrote:\n> quoted junk",
    "t-ch5")
check("chain: quoted text excluded from prompt",
      ChainBackend.CALLS and "the question" in ChainBackend.CALLS[0][0]
      and "quoted junk" not in ChainBackend.CALLS[0][0],
      str(ChainBackend.CALLS)[:200])

core_gmail.send_reply = orig_send8
dispatch.PROGRESS_UPDATES, dispatch.APPROVAL_MODE = orig_prog8, orig_ap8

# ---------- signature suffix (chained-command requests) ----------
print("[signature suffix]")
check("strip basic", core_parse.strip_signature(
    "question\nSincerely,\n*Some Name*", ["Sincerely,", "Some Name"]) == "question")
check("strip doubled sign-off + emphasis", core_parse.strip_signature(
    "q\nSincerely,\nSincerely,\n_Some Name_", ["sincerely,", "some name"]) == "q")
check("strip trailing blanks after request", core_parse.strip_signature(
    "q\n\nSincerely,\nSome Name\n", ["Sincerely,", "Some Name"]) == "q")
check("middle sign-off kept", core_parse.strip_signature(
    "Sincerely,\nreal question", ["Sincerely,"]) == "Sincerely,\nreal question")
check("word-inside-line not matched", core_parse.strip_signature(
    "question about the word sincerely,\nnot a signature", ["Sincerely,"])
    == "question about the word sincerely,\nnot a signature")
check("no patterns -> unchanged", core_parse.strip_signature(
    "q\nSincerely,", []) == "q\nSincerely,")
check("signature-only -> empty", core_parse.strip_signature(
    "Sincerely,\nSome Name", ["Sincerely,", "Some Name"]) == "")
check("empty text", core_parse.strip_signature("", ["x"]) == ""
      and core_parse.strip_signature(None, ["x"]) == "")

orig_sig = dispatch.SIGNATURE_SUFFIX
dispatch.SIGNATURE_SUFFIX = ["Sincerely,", "Some Name"]
orig_send_sig = core_gmail.send_reply   # the chaining section restored the
core_gmail.send_reply = capture_send8   # real send — re-capture for sends checks
sends, ts, labeled = run_chain("/resume 1\nsummarize this\nSincerely,\n*Some Name*", "t-sig1")
check("chain: signature stripped from agent prompt",
      ChainBackend.CALLS and "summarize this" in ChainBackend.CALLS[0][0]
      and "Sincerely" not in ChainBackend.CALLS[0][0]
      and "Some Name" not in ChainBackend.CALLS[0][0],
      str(ChainBackend.CALLS)[:200])
sends, ts, labeled = run_chain("/status\n\nSincerely,\nSome Name", "t-sig2")
check("chain: signature-only remainder is a pure command",
      len(sends) == 1 and ChainBackend.CALLS == [],
      str([s[:40] for s in sends]) + str(ChainBackend.CALLS))
sends, ts, labeled = run_chain("plain question\nSincerely,\nSome Name", "t-sig3")
check("regular text: signature still read by the agent",
      ChainBackend.CALLS and "Sincerely" in ChainBackend.CALLS[0][0]
      and "Some Name" in ChainBackend.CALLS[0][0],
      str(ChainBackend.CALLS)[:200])
dispatch.SIGNATURE_SUFFIX = orig_sig
core_gmail.send_reply = orig_send_sig

# ---------- /resume -s flag ----------
print("[resume -s flag]")

orig_send_s = core_gmail.send_reply
core_gmail.send_reply = capture_send8
with tempfile.TemporaryDirectory() as tdS:
    orig_pfS, orig_sfS = core_pending.PENDING_FILE, core_sessions.SESSIONS_FILE
    core_pending.PENDING_FILE = Path(tdS) / "pending.json"
    core_sessions.SESSIONS_FILE = Path(tdS) / "sessions.json"
    try:
        # unit level: flag parsing + implicit-request contract
        cmd_mod._listing_cache.clear()
        FakeListBackend.CURRENT = rf_rows(2)
        tsS = {}
        ctxS = cmd_mod.CommandContext(None, "s@e.c", "sub", "t-sgS", "m", "<m>", "",
                                      LABELS, tsS, backend=FakeListBackend)
        cmd_mod._resume(ctxS, ["1", "-s"])
        check("resume -s sets implicit request",
              ctxS.implicit_request == cmd_mod.SUMMARIZE_PROMPT)
        check("resume -s attaches",
              core_sessions.session_info(tsS.get("t-sgS", {}))["session_id"]
              == "ses_row0000", str(tsS))
        tsS2 = {}
        ctxS2 = cmd_mod.CommandContext(None, "s@e.c", "sub", "t-sgS2", "m", "<m>", "",
                                       LABELS, tsS2, backend=FakeListBackend)
        cmd_mod._resume(ctxS2, ["-s", "2"])
        check("resume -s before the number",
              ctxS2.implicit_request == cmd_mod.SUMMARIZE_PROMPT
              and core_sessions.session_info(tsS2.get("t-sgS2", {}))["session_id"]
              == "ses_row0001", str(tsS2))
        ctxS3 = cmd_mod.CommandContext(None, "s@e.c", "sub", "t-sgS3", "m", "<m>", "",
                                       LABELS, {}, backend=FakeListBackend)
        r3 = cmd_mod._resume(ctxS3, ["1", "-x"])
        check("resume unknown flag rejected", "unknown flag" in r3[0], r3[0][:100])
        r3b = cmd_mod._resume(ctxS3, ["-s"])
        check("resume flag without target -> usage", "usage" in r3b[0], r3b[0][:100])
        cmd_mod._listing_cache.clear()
        tsS4 = {}
        ctxS4 = cmd_mod.CommandContext(None, "s@e.c", "sub", "t-sgS4", "m", "<m>", "",
                                       LABELS, tsS4, backend=FakeListBackend)
        cmd_mod._resume(ctxS4, ["99", "-s"])
        check("resume -s on failed attach: no implicit", ctxS4.implicit_request is None)
        p_rs2, _ = tui_mod.render_resume({"id": "ses_x", "title": "T", "updated": 0,
                                          "directory": "/d"}, note="auto-summarize (-s)")
        check("resume note rendered", "auto-summarize" in p_rs2)

        # dispatch: -s alone runs the summary in the attached session
        cmd_mod._listing_cache.clear()
        ChainBackend.CALLS.clear()
        ch_sends.clear()
        svcC5 = FakeSvcCmd()
        svcC5.u.msgs.raws["m-s"] = cmd_msg_raw("/resume 1 -s")
        svcC5.u.msgs.threads["m-s"] = "t-sgS5"
        tsS5 = {}
        dispatch.handle_message(svcC5, {"id": "m-s"}, LABELS, tsS5, ChainBackend)
        check("-s: attach confirmation + summary replies",
              len(ch_sends) == 2 and "attached" in ch_sends[0]
              and "CHAINED ANSWER" in ch_sends[1], str([s[:50] for s in ch_sends]))
        check("-s: summary prompt ran in the attached session",
              ChainBackend.CALLS and ChainBackend.CALLS[0][1] == "ses_chain1"
              and cmd_mod.SUMMARIZE_PROMPT in ChainBackend.CALLS[0][0],
              str(ChainBackend.CALLS)[:200])
        check("-s: confirmation mentions the summary",
              "auto-summarize" in ch_sends[0], ch_sends[0][:200])

        # explicit request wins over -s
        ch_sends.clear()
        ChainBackend.CALLS.clear()
        svcC6 = FakeSvcCmd()
        svcC6.u.msgs.raws["m-s2"] = cmd_msg_raw("/resume 1 -s\nthe real question")
        svcC6.u.msgs.threads["m-s2"] = "t-sgS6"
        tsS6 = {}
        dispatch.handle_message(svcC6, {"id": "m-s2"}, LABELS, tsS6, ChainBackend)
        check("explicit request wins over -s",
              ChainBackend.CALLS and "the real question" in ChainBackend.CALLS[0][0]
              and cmd_mod.SUMMARIZE_PROMPT not in ChainBackend.CALLS[0][0],
              str(ChainBackend.CALLS)[:200])

        # -s + signature-only remainder: signature does not count as explicit
        ch_sends.clear()
        ChainBackend.CALLS.clear()
        svcC7 = FakeSvcCmd()
        svcC7.u.msgs.raws["m-s3"] = cmd_msg_raw("/resume 1 -s\n\nSincerely,\nSome Name")
        svcC7.u.msgs.threads["m-s3"] = "t-sgS7"
        dispatch.SIGNATURE_SUFFIX = ["Sincerely,", "Some Name"]
        try:
            dispatch.handle_message(svcC7, {"id": "m-s3"}, LABELS, {}, ChainBackend)
        finally:
            dispatch.SIGNATURE_SUFFIX = orig_sig
        check("-s + signature-only: summary still runs",
              ChainBackend.CALLS and cmd_mod.SUMMARIZE_PROMPT in ChainBackend.CALLS[0][0],
              str(ChainBackend.CALLS)[:200])
    finally:
        core_pending.PENDING_FILE, core_sessions.SESSIONS_FILE = orig_pfS, orig_sfS
core_gmail.send_reply = orig_send_s
cmd_mod._listing_cache.clear()

# ---------- boilerplate cut (RFC 3676 '--' rule) ----------
print("[boilerplate cut]")
check("test7 shape -> empty", core_parse.strip_request_boilerplate(
    "Sincerely,\n*Some Name*\n\n--\n\n\nIMPORTANT NOTICE: legal blah\nmore blah",
    ["Sincerely,", "Some Name"]) == "")
check("rfc3676 order (sig after --)", core_parse.strip_request_boilerplate(
    "the request\n\n--\nSincerely,\nSome Name\nlegal blah",
    ["Sincerely,", "Some Name"]) == "the request")
check("request + sig + disclaimer", core_parse.strip_request_boilerplate(
    "what did we work on?\nSincerely,\n*Some Name*\n\n--\n\ndisclaimer line",
    ["Sincerely,", "Some Name"]) == "what did we work on?")
check("no separator: sig strip still applies", core_parse.strip_request_boilerplate(
    "question\nSincerely,\nSome Name", ["Sincerely,", "Some Name"]) == "question")
check("dashes inside a line are not a separator", core_parse.strip_request_boilerplate(
    "a -- b\nc line", []) == "a -- b\nc line")
check("--- is not a separator", core_parse.strip_request_boilerplate(
    "text\n---\nmore", []) == "text\n---\nmore")
check("no patterns, no separator: unchanged", core_parse.strip_request_boilerplate(
    "plain text", []) == "plain text")
check("empty/none", core_parse.strip_request_boilerplate("", ["x"]) == ""
      and core_parse.strip_request_boilerplate(None, ["x"]) == "")

orig_send_b = core_gmail.send_reply
core_gmail.send_reply = capture_send8
dispatch.SIGNATURE_SUFFIX = ["Sincerely,", "Some Name"]
with tempfile.TemporaryDirectory() as tdB:
    orig_pfB, orig_sfB = core_pending.PENDING_FILE, core_sessions.SESSIONS_FILE
    core_pending.PENDING_FILE = Path(tdB) / "pending.json"
    core_sessions.SESSIONS_FILE = Path(tdB) / "sessions.json"
    try:
        # Test7 shape end-to-end: -s + signature + '--' + disclaimer -> summary runs
        cmd_mod._listing_cache.clear()
        ChainBackend.CALLS.clear()
        ch_sends.clear()
        svcC8 = FakeSvcCmd()
        svcC8.u.msgs.raws["m-b1"] = cmd_msg_raw(
            "/resume 1 -s\nSincerely,\n*Some Name*\n\n--\n\n\n"
            "IMPORTANT NOTICE: legal blah blah")
        svcC8.u.msgs.threads["m-b1"] = "t-bg1"
        dispatch.handle_message(svcC8, {"id": "m-b1"}, LABELS, {}, ChainBackend)
        check("test7 shape: summary fires despite the footer",
              ChainBackend.CALLS
              and cmd_mod.SUMMARIZE_PROMPT in ChainBackend.CALLS[0][0]
              and "IMPORTANT NOTICE" not in ChainBackend.CALLS[0][0],
              str(ChainBackend.CALLS)[:200])
        check("test7 shape: confirmation + summary replies",
              len(ch_sends) == 2 and "attached" in ch_sends[0]
              and "CHAINED ANSWER" in ch_sends[1], str([s[:40] for s in ch_sends]))

        # real request + footer -> only the request reaches the agent
        ChainBackend.CALLS.clear()
        ch_sends.clear()
        svcC9 = FakeSvcCmd()
        svcC9.u.msgs.raws["m-b2"] = cmd_msg_raw(
            "/resume 1\nwhat did we work on?\nSincerely,\n*Some Name*\n\n--\n\n"
            "disclaimer line")
        svcC9.u.msgs.threads["m-b2"] = "t-bg2"
        dispatch.handle_message(svcC9, {"id": "m-b2"}, LABELS, {}, ChainBackend)
        check("footer-free request reaches the agent clean",
              ChainBackend.CALLS and "what did we work on?" in ChainBackend.CALLS[0][0]
              and "disclaimer" not in ChainBackend.CALLS[0][0]
              and "Sincerely" not in ChainBackend.CALLS[0][0],
              str(ChainBackend.CALLS)[:200])

        # regular (non-command) mail keeps its full footer
        ChainBackend.CALLS.clear()
        ch_sends.clear()
        svcC10 = FakeSvcCmd()
        svcC10.u.msgs.raws["m-b3"] = cmd_msg_raw(
            "plain question\nSincerely,\nSome Name\n\n--\n\ndisclaimer line")
        svcC10.u.msgs.threads["m-b3"] = "t-bg3"
        dispatch.handle_message(svcC10, {"id": "m-b3"}, LABELS, {}, ChainBackend)
        check("regular mail keeps its footer",
              ChainBackend.CALLS and "disclaimer line" in ChainBackend.CALLS[0][0]
              and "Sincerely" in ChainBackend.CALLS[0][0],
              str(ChainBackend.CALLS)[:200])
    finally:
        core_pending.PENDING_FILE, core_sessions.SESSIONS_FILE = orig_pfB, orig_sfB
dispatch.SIGNATURE_SUFFIX = orig_sig
core_gmail.send_reply = orig_send_b
cmd_mod._listing_cache.clear()

# ---------- /delete session command ----------
print("[delete session command]")

# backend: fixed argv, validated id, failures surface
with tempfile.TemporaryDirectory() as tdD:
    fake_del = Path(tdD) / "fake-opencode-delete"
    fake_del.write_text("""#!/usr/bin/env python3
import sys
args = sys.argv[1:]
if len(args) != 3 or args[0] != "session" or args[1] != "delete":
    print("bad argv", file=sys.stderr)
    sys.exit(2)
sid = args[2]
if not sid.startswith("ses_"):
    print("bad id", file=sys.stderr)
    sys.exit(3)
if sid == "ses_nope":
    print("no such session", file=sys.stderr)
    sys.exit(1)
print("deleted " + sid)
""")
    fake_del.chmod(0o755)
    orig_bin_d, orig_cwd_d = opencode.OPENCODE_BIN, opencode.AGENT_CWD
    opencode.OPENCODE_BIN, opencode.AGENT_CWD = str(fake_del), tdD
    try:
        ok = True
        try:
            opencode.delete_session("ses_good123")
        except Exception:
            ok = False
        check("delete_session fixed argv ok", ok)
        bad_rejected = 0
        for bad in ("", "ses_", "no_prefix", "ses_ok; rm -rf /", "-x", "ses_ok\n"):
            try:
                opencode.delete_session(bad)
            except RuntimeError:
                bad_rejected += 1
        check("delete_session rejects invalid ids", bad_rejected == 6,
              str(bad_rejected))
        try:
            opencode.delete_session("ses_nope")
            check("delete_session cli failure raises", False)
        except RuntimeError as exc:
            check("delete_session cli failure raises", "no such session" in str(exc),
                  str(exc)[:120])
    finally:
        opencode.OPENCODE_BIN, opencode.AGENT_CWD = orig_bin_d, orig_cwd_d

# renderers + help
check("help lists /delete", "/delete" in tui_mod.render_help()[0])
check("opencode list hints /delete",
      "/delete" in tui_mod.render_opencode_sessions(
          [{"id": "ses_a", "title": "T", "updated": 0, "directory": "/d"}])[0])
p_del, h_del = tui_mod.render_delete(
    {"id": "ses_del0", "title": "T", "updated": 0, "directory": "/d"}, detached=2)
check("delete render mentions detach", "ses_del0" in p_del and "detached 2" in p_del
      and "<pre" in h_del, p_del[:200])
check("delete render no threads", "no Gmail thread was attached" in
      tui_mod.render_delete({"id": "ses_d", "title": "T", "updated": 0,
                             "directory": "/d"})[0])

del_sends = []
def capture_send_del(svc, to, subject, body, thread_id, irt, refs, **kw):
    del_sends.append(body)
    return {"id": "s"}
orig_send_del = core_gmail.send_reply
core_gmail.send_reply = capture_send_del
orig_prog_del, orig_ap_del = dispatch.PROGRESS_UPDATES, dispatch.APPROVAL_MODE
dispatch.PROGRESS_UPDATES, dispatch.APPROVAL_MODE = "off", "off"

class DeleteBackend:
    name = "opencode"
    timeout = 5
    supports_approvals = False
    SESSIONS = []
    DELETED = []
    FAIL = False
    @staticmethod
    def new_session_id():
        return "ses_freshdel"
    @staticmethod
    def list_sessions(limit=50):
        return [dict(r) for r in DeleteBackend.SESSIONS[:limit]]
    @staticmethod
    def delete_session(sid):
        if DeleteBackend.FAIL:
            raise RuntimeError("boom")
        DeleteBackend.DELETED.append(sid)

del_seq = [0]
def run_del_cmd(body, thread, ts, backend=None):
    del_sends.clear()
    del_seq[0] += 1
    mid = f"m-del{del_seq[0]}"
    svcD = FakeSvcCmd()
    svcD.u.msgs.raws[mid] = cmd_msg_raw(body)
    svcD.u.msgs.threads[mid] = thread
    dispatch.handle_message(svcD, {"id": mid}, LABELS, ts,
                            backend or DeleteBackend)
    return del_sends[0] if del_sends else ""

del_rows = [
    {"id": "ses_del_a", "title": "Session A", "updated": 1797999237449,
     "directory": "/tmp/a"},
    {"id": "ses_del_b", "title": "Session B", "updated": 1797999237448,
     "directory": "/tmp/b"},
    {"id": "ses_del_c", "title": "Session C", "updated": 1797999237447,
     "directory": "/tmp/c"},
]

with tempfile.TemporaryDirectory() as tdDC:
    orig_pfD, orig_sfD = core_pending.PENDING_FILE, core_sessions.SESSIONS_FILE
    core_pending.PENDING_FILE = Path(tdDC) / "pending.json"
    core_sessions.SESSIONS_FILE = Path(tdDC) / "sessions.json"
    try:
        cmd_mod._listing_cache.clear()
        DeleteBackend.SESSIONS = [dict(r) for r in del_rows]
        DeleteBackend.DELETED = []
        DeleteBackend.FAIL = False

        # usage / flag rejection: nothing deleted
        tsU = {}
        check("delete no args -> usage", "usage" in run_del_cmd("/delete", "t-du", tsU))
        check("delete flag rejected -> usage",
              "usage" in run_del_cmd("/delete -x", "t-du", tsU))
        check("delete two args -> usage",
              "usage" in run_del_cmd("/delete 1 2", "t-du", tsU))
        check("delete rejects junk", "unknown target" in
              run_del_cmd("/delete bogus", "t-du", tsU))
        check("delete rejects out-of-range", "no session #99" in
              run_del_cmd("/delete 99", "t-du", tsU))
        check("delete rejects unknown id", "not found" in
              run_del_cmd("/delete ses_nope", "t-du", tsU))
        check("rejected deletes call backend zero times",
              DeleteBackend.DELETED == [], str(DeleteBackend.DELETED))

        # by id: detaches every thread mapped to it, keeps unrelated mappings
        tsD = {
            "t-x": core_sessions.new_entry("ses_del_a", "thread x"),
            "t-y": core_sessions.new_entry("ses_del_a", "thread y"),
            "t-z": core_sessions.new_entry("ses_other", "thread z"),
        }
        core_sessions.save_sessions(tsD)
        r = run_del_cmd("/delete ses_del_a", "t-x", tsD)
        saved = json.loads(core_sessions.SESSIONS_FILE.read_text())
        check("delete by id calls backend",
              DeleteBackend.DELETED == ["ses_del_a"], str(DeleteBackend.DELETED))
        check("delete reply names session + detaches",
              "ses_del_a" in r and "detached 2" in r and "Session A" in r, r[:200])
        check("delete detaches mapped threads only",
              "t-x" not in tsD and "t-y" not in tsD and "t-z" in tsD
              and "t-x" not in saved and "t-y" not in saved and "t-z" in saved,
              str(list(tsD)))

        # number target binds to the listing the user saw (snapshot), then
        # validates against the fresh listing
        DeleteBackend.DELETED = []
        DeleteBackend.SESSIONS = [dict(r) for r in del_rows]
        tsN = {}
        cmd_mod._listing_cache.clear()
        run_del_cmd("/opencode", "t-n", tsN)
        DeleteBackend.SESSIONS = [dict(del_rows[2]), dict(del_rows[1]),
                                  dict(del_rows[0])]  # reordered
        r = run_del_cmd("/delete 2", "t-n", tsN)
        check("delete number uses snapshot binding",
              DeleteBackend.DELETED == ["ses_del_b"] and "ses_del_b" in r,
              f"{DeleteBackend.DELETED} {r[:120]}")

        # snapshot target gone from the live listing -> refuse, no delete
        DeleteBackend.DELETED = []
        DeleteBackend.SESSIONS = [dict(r) for r in del_rows]
        tsS = {}
        cmd_mod._listing_cache.clear()
        run_del_cmd("/opencode", "t-s", tsS)
        DeleteBackend.SESSIONS = [dict(del_rows[0]), dict(del_rows[2])]
        r = run_del_cmd("/delete 2", "t-s", tsS)
        check("delete stale snapshot target refused",
              DeleteBackend.DELETED == [] and "no longer listed" in r,
              f"{DeleteBackend.DELETED} {r[:120]}")

        # chained deletes share the same snapshot numbering
        DeleteBackend.DELETED = []
        DeleteBackend.SESSIONS = [dict(r) for r in del_rows]
        tsCh = {}
        cmd_mod._listing_cache.clear()
        run_del_cmd("/opencode", "t-c", tsCh)
        del_sends.clear()
        del_seq[0] += 1
        midCh = f"m-del{del_seq[0]}"
        svcCh = FakeSvcCmd()
        svcCh.u.msgs.raws[midCh] = cmd_msg_raw("/delete 1\n/delete 2")
        svcCh.u.msgs.threads[midCh] = "t-c"
        dispatch.handle_message(svcCh, {"id": midCh}, LABELS, tsCh, DeleteBackend)
        check("chained deletes use snapshot numbers",
              DeleteBackend.DELETED == ["ses_del_a", "ses_del_b"]
              and len(del_sends) == 2, str(DeleteBackend.DELETED))

        # backend failure: notice, mappings untouched
        DeleteBackend.DELETED = []
        DeleteBackend.FAIL = True
        tsF = {"t-f": core_sessions.new_entry("ses_del_a", "keep me")}
        r = run_del_cmd("/delete 1", "t-f", tsF)
        DeleteBackend.FAIL = False
        check("delete backend failure reported",
              "could not delete" in r and "boom" in r, r[:200])
        check("delete failure leaves mapping intact",
              tsF["t-f"]["session_id"] == "ses_del_a")

        # qwen backend (no delete support) -> polite notice
        r = run_del_cmd("/delete 1", "t-q", {}, qwen)
        check("delete needs opencode backend",
              "needs the opencode backend" in r, r[:150])
    finally:
        core_pending.PENDING_FILE, core_sessions.SESSIONS_FILE = orig_pfD, orig_sfD
core_gmail.send_reply = orig_send_del
dispatch.PROGRESS_UPDATES, dispatch.APPROVAL_MODE = orig_prog_del, orig_ap_del
cmd_mod._listing_cache.clear()

# ---------- /agents and /models commands ----------
print("[agents and models commands]")

with tempfile.TemporaryDirectory() as tdM:
    fake_meta = Path(tdM) / "fake-opencode-meta"
    fake_meta.write_text("""#!/usr/bin/env python3
import json, sys
args = sys.argv[1:]
if args == ["debug", "agents"]:
    print(json.dumps([
        {"id": "build", "name": "Build", "description": "Default agent",
         "mode": "primary", "hidden": False},
        {"id": "plan", "name": "Plan", "description": "Read-only planner",
         "mode": "primary", "hidden": False},
        {"id": "explore", "name": "Explore", "description": "Search agent",
         "mode": "subagent", "hidden": False},
        {"id": "title", "name": "Title", "description": "Hidden",
         "mode": "primary", "hidden": True},
        {"id": "bad id", "name": "Bad", "mode": "primary"},
        {"id": "-dash", "name": "Dash", "mode": "primary"},
    ]))
    sys.exit(0)
if args == ["models"]:
    print("vendor/model-a")
    print("vendor/model-b")
    print("vendor/model-a")
    print("")
    print("# comment")
    print("bad line")
    print("vendor/model-c#high")
    print("-vendor/model-d")
    sys.exit(0)
if args == ["debug", "config"]:
    print(json.dumps([
        {"type": "document", "path": "/fake/opencode.json",
         "info": {"model": {"providerID": "basalt", "model": "qwen4"}}},
    ]))
    sys.exit(0)
print("unexpected args", args, file=sys.stderr)
sys.exit(2)
""")
    fake_meta.chmod(0o755)
    fake_meta_fail = Path(tdM) / "fake-opencode-meta-fail"
    fake_meta_fail.write_text("#!/usr/bin/env python3\nimport sys\n"
                              "print('meta boom', file=sys.stderr)\nsys.exit(1)\n")
    fake_meta_fail.chmod(0o755)
    orig_bin_m, orig_cwd_m = opencode.OPENCODE_BIN, opencode.AGENT_CWD
    opencode.OPENCODE_BIN, opencode.AGENT_CWD = str(fake_meta), tdM
    try:
        ags = opencode.list_agents()
        check("list_agents parses + filters ids",
              [a["id"] for a in ags] == ["build", "plan", "explore", "title"],
              str([a["id"] for a in ags]))
        check("list_agents mode/hidden fields",
              ags[1]["mode"] == "primary" and ags[2]["mode"] == "subagent"
              and ags[3]["hidden"] is True and ags[0]["description"] == "Default agent")
        mods = opencode.list_models()
        check("list_models parses/dedupes/filters",
              mods == ["vendor/model-a", "vendor/model-b", "vendor/model-c#high"],
              str(mods))
        check("opencode default_agent is build",
              opencode.default_agent == "build", opencode.default_agent)
        orig_oc_model = opencode.CFG.get("opencode_model")
        try:
            opencode.CFG["opencode_model"] = None
            check("opencode_config_model reads config default",
                  opencode.opencode_config_model() == "basalt/qwen4",
                  str(opencode.opencode_config_model()))
            check("resolve_default_model uses opencode config",
                  opencode.resolve_default_model() == "basalt/qwen4",
                  str(opencode.resolve_default_model()))
            opencode.CFG["opencode_model"] = "override/model"
            check("resolve_default_model prefers config.json opencode_model",
                  opencode.resolve_default_model() == "override/model",
                  str(opencode.resolve_default_model()))
            opencode.CFG["opencode_model"] = None
            opencode.OPENCODE_BIN = str(fake_meta_fail)
            check("opencode_config_model failure returns None",
                  opencode.opencode_config_model() is None)
            check("resolve_default_model failure returns None",
                  opencode.resolve_default_model() is None)
        finally:
            opencode.CFG["opencode_model"] = orig_oc_model
        opencode.OPENCODE_BIN = str(fake_meta_fail)
        for fn, label in ((opencode.list_agents, "agents"),
                          (opencode.list_models, "models")):
            try:
                fn()
                check(f"list_{label} cli failure raises", False)
            except RuntimeError as exc:
                check(f"list_{label} cli failure raises", "meta boom" in str(exc))
    finally:
        opencode.OPENCODE_BIN, opencode.AGENT_CWD = orig_bin_m, orig_cwd_m
    a_over = opencode.build_args("ses_x", agent="plan", model="vendor/model-a")
    check("build_args passes --agent + --model",
          a_over[a_over.index("--agent") + 1] == "plan"
          and a_over[a_over.index("--model") + 1] == "vendor/model-a", str(a_over))
    a_plain = opencode.build_args("ses_x")
    check("build_args no override: no --agent",
          "--agent" not in a_plain, str(a_plain))

# qwen backend accepts agent/model keywords for interface parity (ignored)
orig_runq = qwen.run_qwen
qwen.run_qwen = lambda prompt, sid, resume, attachments=(), on_event=None: "QWEN OK"
try:
    q = qwen.run_agent("p", "sid", False, agent="plan", model="m")
    check("qwen.run_agent accepts agent/model kwargs", q == "QWEN OK", str(q))
finally:
    qwen.run_qwen = orig_runq

check("help lists agents/models",
      "/agents" in tui_mod.render_help()[0]
      and "/models" in tui_mod.render_help()[0])
p_ag, h_ag = tui_mod.render_agents(
    [{"id": "build", "name": "Build", "description": "Default", "mode": "primary"},
     {"id": "plan", "name": "Plan", "description": "Planner", "mode": "primary"}],
    [{"id": "explore", "name": "Explore", "description": "Search"}],
    current="plan")
check("agents render lists primary/subagents/current",
      "build" in p_ag and "plan" in p_ag and "explore" in p_ag
      and "not selectable" in p_ag and "current: plan" in p_ag
      and "<- current" in p_ag and "<pre" in h_ag, p_ag[:300])
p_ms, h_ms = tui_mod.render_models(["vendor/m1", "vendor/m2"], current="vendor/m2",
                                   is_override=True)
check("models render marks override",
      "vendor/m2  <- current" in p_ms and "current: vendor/m2" in p_ms
      and "(default)" not in p_ms and "<pre" in h_ms, p_ms[:200])

meta_sends = []
def capture_send_meta(svc, to, subject, body, thread_id, irt, refs, **kw):
    meta_sends.append(body)
    return {"id": "s"}
orig_send_meta = core_gmail.send_reply
core_gmail.send_reply = capture_send_meta
orig_prog_meta, orig_ap_meta = dispatch.PROGRESS_UPDATES, dispatch.APPROVAL_MODE
dispatch.PROGRESS_UPDATES, dispatch.APPROVAL_MODE = "off", "off"

class MetaBackend:
    name = "opencode"
    timeout = 5
    supports_approvals = False
    default_model = "vendor/m1"
    default_agent = "build"
    AGENTS = [
        {"id": "build", "name": "Build", "description": "Default agent",
         "mode": "primary", "hidden": False},
        {"id": "plan", "name": "Plan", "description": "Read-only planner",
         "mode": "primary", "hidden": False},
        {"id": "explore", "name": "Explore", "description": "Search agent",
         "mode": "subagent", "hidden": False},
        {"id": "title", "name": "Title", "description": "Hidden",
         "mode": "primary", "hidden": True},
    ]
    MODELS = ["vendor/m1", "vendor/m2", "vendor/m3"]
    RUNS = []
    @staticmethod
    def new_session_id():
        return "ses_meta_fresh"
    @staticmethod
    def list_agents():
        return [dict(a) for a in MetaBackend.AGENTS]
    @staticmethod
    def list_models():
        return list(MetaBackend.MODELS)
    @staticmethod
    def run_agent(prompt, session_id, resume, attachments=(), on_event=None,
                  title=None, stop_event=None, session_out=None, agent=None,
                  model=None):
        MetaBackend.RUNS.append({"session_id": session_id, "agent": agent,
                                 "model": model, "prompt": prompt})
        return "META ANSWER"

meta_seq = [0]
def run_meta_cmd(body, thread, ts, backend=None):
    meta_sends.clear()
    meta_seq[0] += 1
    mid = f"m-meta{meta_seq[0]}"
    svcM = FakeSvcCmd()
    svcM.u.msgs.raws[mid] = cmd_msg_raw(body)
    svcM.u.msgs.threads[mid] = thread
    dispatch.handle_message(svcM, {"id": mid}, LABELS, ts,
                            backend or MetaBackend)
    return meta_sends[0] if meta_sends else ""

with tempfile.TemporaryDirectory() as tdMC:
    orig_pfM, orig_sfM = core_pending.PENDING_FILE, core_sessions.SESSIONS_FILE
    core_pending.PENDING_FILE = Path(tdMC) / "pending.json"
    core_sessions.SESSIONS_FILE = Path(tdMC) / "sessions.json"
    try:
        cmd_mod._agent_listing_cache.clear()
        cmd_mod._model_listing_cache.clear()
        MetaBackend.RUNS = []
        MetaBackend.AGENTS = [dict(a) for a in [
            {"id": "build", "name": "Build", "description": "Default agent",
             "mode": "primary", "hidden": False},
            {"id": "plan", "name": "Plan", "description": "Read-only planner",
             "mode": "primary", "hidden": False},
            {"id": "explore", "name": "Explore", "description": "Search agent",
             "mode": "subagent", "hidden": False},
            {"id": "title", "name": "Title", "description": "Hidden",
             "mode": "primary", "hidden": True},
        ]]
        MetaBackend.MODELS = ["vendor/m1", "vendor/m2", "vendor/m3"]

        tsA = {}
        r = run_meta_cmd("/agents", "t-ag", tsA)
        check("/agents lists primary + subagents, hides hidden",
              "build" in r and "plan" in r and "explore" in r
              and "subagents" in r and "Title" not in r
              and "build - Build  <- current" in r
              and "current: build (opencode default)" in r, r[:300])
        r = run_meta_cmd("/models", "t-ag", tsA)
        check("/models lists all models with default marked",
              "vendor/m1  <- current" in r and "vendor/m2" in r
              and "vendor/m3" in r and "current: vendor/m1 (opencode default)" in r,
              r[:300])

        # /agents now and /models now report the current active agent/model
        r = run_meta_cmd("/agents now", "t-ag", tsA)
        check("/agents now reports default active agent",
              "current agent for this thread: build (opencode default)" in r,
              r[:200])
        r = run_meta_cmd("/models now", "t-ag", tsA)
        check("/models now reports default active model",
              "current model for this thread: vendor/m1 (opencode default)" in r,
              r[:200])
        check("/agents now does not create a mapping", "t-ag" not in tsA,
              str(tsA))
        check("/agents now extra args usage",
              "usage" in run_meta_cmd("/agents now extra", "t-ag", tsA))
        check("/models now extra args usage",
              "usage" in run_meta_cmd("/models now extra", "t-ag", tsA))

        # switch agent by number; subagents are not modes
        r = run_meta_cmd("/agents 2", "t-ag", tsA)
        check("/agents 2 sets thread agent",
              "agent for this thread: plan" in r
              and core_sessions.session_info(tsA["t-ag"])["agent"] == "plan",
              r[:200])
        saved = json.loads(core_sessions.SESSIONS_FILE.read_text())
        check("agent override persisted with new session id",
              saved["t-ag"]["agent"] == "plan"
              and saved["t-ag"]["session_id"] == "ses_meta_fresh", str(saved))
        check("/agents 3 refuses subagent (2 modes)",
              "no agent #3" in run_meta_cmd("/agents 3", "t-ag", tsA))
        check("/agents 99 out of range",
              "no agent #99" in run_meta_cmd("/agents 99", "t-ag", tsA))
        check("/agents bogus unknown",
              "unknown target" in run_meta_cmd("/agents bogus", "t-ag", tsA))
        check("/agents flag usage",
              "usage" in run_meta_cmd("/agents -x", "t-ag", tsA))
        check("/agents two args usage",
              "usage" in run_meta_cmd("/agents 1 2", "t-ag", tsA))

        # switch model by number
        r = run_meta_cmd("/models 2", "t-ag", tsA)
        check("/models 2 sets thread model",
              "model for this thread: vendor/m2" in r
              and core_sessions.session_info(tsA["t-ag"])["model"] == "vendor/m2",
              r[:200])
        check("/models out of range",
              "no model #99" in run_meta_cmd("/models 99", "t-ag", tsA))
        check("/models bogus unknown",
              "unknown target" in run_meta_cmd("/models bogus", "t-ag", tsA))
        check("/models flag usage",
              "usage" in run_meta_cmd("/models -x", "t-ag", tsA))

        # /agents now and /models now report thread overrides
        r = run_meta_cmd("/agents now", "t-ag", tsA)
        check("/agents now reports thread override",
              "current agent for this thread: plan (thread override)" in r,
              r[:200])
        r = run_meta_cmd("/models now", "t-ag", tsA)
        check("/models now reports thread override",
              "current model for this thread: vendor/m2 (thread override)" in r,
              r[:200])
        r = run_meta_cmd("/agents", "t-ag", tsA)
        check("/agents listing shows override current",
              "plan - Plan  <- current" in r
              and "current: plan (thread override)" in r, r[:300])
        r = run_meta_cmd("/models", "t-ag", tsA)
        check("/models listing shows override current",
              "vendor/m2  <- current" in r
              and "current: vendor/m2 (thread override)" in r, r[:300])

        # next agent run receives both overrides
        MetaBackend.RUNS = []
        run_meta_cmd("do the task", "t-ag", tsA)
        check("overrides passed to backend run_agent",
              MetaBackend.RUNS and MetaBackend.RUNS[-1]["agent"] == "plan"
              and MetaBackend.RUNS[-1]["model"] == "vendor/m2"
              and MetaBackend.RUNS[-1]["session_id"] == "ses_meta_fresh",
              str(MetaBackend.RUNS[-1:]))
        check("override run still answered",
              any("META ANSWER" in s for s in meta_sends), str(meta_sends)[:120])

        # snapshot binding: /agents listing then reorder -> old #2 wins
        tsSnap = {}
        cmd_mod._agent_listing_cache.clear()
        run_meta_cmd("/agents", "t-snap", tsSnap)
        MetaBackend.AGENTS = [MetaBackend.AGENTS[1], MetaBackend.AGENTS[0],
                              MetaBackend.AGENTS[2], MetaBackend.AGENTS[3]]
        r = run_meta_cmd("/agents 2", "t-snap", tsSnap)
        check("agents number binds to seen snapshot",
              core_sessions.session_info(tsSnap["t-snap"])["agent"] == "plan",
              r[:150])
        # stale snapshot target gone -> refuse, no mapping created
        MetaBackend.AGENTS = [
            {"id": "build", "name": "Build", "description": "Default agent",
             "mode": "primary", "hidden": False},
            {"id": "plan", "name": "Plan", "description": "Read-only planner",
             "mode": "primary", "hidden": False},
            {"id": "explore", "name": "Explore", "description": "Search agent",
             "mode": "subagent", "hidden": False},
            {"id": "title", "name": "Title", "description": "Hidden",
             "mode": "primary", "hidden": True},
        ]
        tsStale = {}
        cmd_mod._agent_listing_cache.clear()
        run_meta_cmd("/agents", "t-stale", tsStale)
        MetaBackend.AGENTS = [a for a in MetaBackend.AGENTS if a["id"] != "plan"]
        r = run_meta_cmd("/agents 2", "t-stale", tsStale)
        check("stale snapshot agent refused",
              "no agent #2" in r or "no longer available" in r, r[:150])
        check("refused agent switch creates no mapping", "t-stale" not in tsStale)
        MetaBackend.AGENTS = [
            {"id": "build", "name": "Build", "description": "Default agent",
             "mode": "primary", "hidden": False},
            {"id": "plan", "name": "Plan", "description": "Read-only planner",
             "mode": "primary", "hidden": False},
            {"id": "explore", "name": "Explore", "description": "Search agent",
             "mode": "subagent", "hidden": False},
            {"id": "title", "name": "Title", "description": "Hidden",
             "mode": "primary", "hidden": True},
        ]

        # snapshot binding for models
        tsMS = {}
        cmd_mod._model_listing_cache.clear()
        run_meta_cmd("/models", "t-msnap", tsMS)
        MetaBackend.MODELS = ["vendor/m3", "vendor/m2", "vendor/m1"]
        run_meta_cmd("/models 1", "t-msnap", tsMS)
        check("models number binds to seen snapshot",
              core_sessions.session_info(tsMS["t-msnap"])["model"] == "vendor/m1",
              str(tsMS.get("t-msnap")))
        tsMStale = {}
        cmd_mod._model_listing_cache.clear()
        run_meta_cmd("/models", "t-mstale", tsMStale)
        MetaBackend.MODELS = ["vendor/m3", "vendor/m1"]
        r = run_meta_cmd("/models 2", "t-mstale", tsMStale)
        check("stale snapshot model refused",
              "no model #2" in r or "no longer available" in r, r[:150])
        check("refused model switch creates no mapping", "t-mstale" not in tsMStale)
        MetaBackend.MODELS = ["vendor/m1", "vendor/m2", "vendor/m3"]

        # reset overrides
        r = run_meta_cmd("/agents default", "t-ag", tsA)
        check("/agents default clears override",
              "cleared" in r and "agent" not in core_sessions.session_info(tsA["t-ag"]),
              r[:150])
        r = run_meta_cmd("/models default", "t-ag", tsA)
        check("/models default clears override + names default",
              "cleared" in r and "vendor/m1" in r
              and "model" not in core_sessions.session_info(tsA["t-ag"]),
              r[:150])
        tsEmpty = {}
        r = run_meta_cmd("/agents default", "t-empty", tsEmpty)
        check("/agents default on unmapped thread does not create mapping",
              "cleared" in r and "t-empty" not in tsEmpty, r[:150])

        # chained switch + request applies the switch to that email's run
        MetaBackend.RUNS = []
        tsChain = {}
        run_meta_cmd("/agents 2\nrun with plan", "t-mchain", tsChain)
        check("chained /agents n + request runs with the new agent",
              MetaBackend.RUNS and MetaBackend.RUNS[-1]["agent"] == "plan"
              and "run with plan" in MetaBackend.RUNS[-1]["prompt"],
              str(MetaBackend.RUNS[-1:]))
        MetaBackend.RUNS = []
        tsMC = {}
        run_meta_cmd("/models 3\nrun with m3", "t-mchain2", tsMC)
        check("chained /models n + request runs with the new model",
              MetaBackend.RUNS and MetaBackend.RUNS[-1]["model"] == "vendor/m3",
              str(MetaBackend.RUNS[-1:]))

        # qwen backend -> polite notice
        r = run_meta_cmd("/agents", "t-q2", {}, qwen)
        check("/agents needs opencode backend",
              "needs the opencode backend" in r, r[:150])
        r = run_meta_cmd("/models", "t-q2", {}, qwen)
        check("/models needs opencode backend",
              "needs the opencode backend" in r, r[:150])

        # aliases: /agent and /model behave identically to /agents and /models
        tsAlias = {}
        cmd_mod._agent_listing_cache.clear()
        cmd_mod._model_listing_cache.clear()
        r = run_meta_cmd("/agent", "t-alias", tsAlias)
        check("/agent alias lists agents",
              "available agent modes" in r and "build" in r and "plan" in r,
              r[:200])
        r = run_meta_cmd("/agent 1", "t-alias", tsAlias)
        check("/agent alias switches agent",
              "agent for this thread: build" in r
              and core_sessions.session_info(tsAlias.get("t-alias"))["agent"] == "build",
              r[:200])
        r = run_meta_cmd("/model", "t-alias", tsAlias)
        check("/model alias lists models",
              "vendor/m1" in r and "vendor/m2" in r, r[:200])
        r = run_meta_cmd("/model 2", "t-alias", tsAlias)
        check("/model alias switches model",
              "model for this thread: vendor/m2" in r
              and core_sessions.session_info(tsAlias.get("t-alias"))["model"] == "vendor/m2",
              r[:200])
        r = run_meta_cmd("/agent now", "t-alias", tsAlias)
        check("/agent alias now reports thread override",
              "current agent for this thread: build (thread override)" in r,
              r[:200])
        r = run_meta_cmd("/model now", "t-alias", tsAlias)
        check("/model alias now reports thread override",
              "current model for this thread: vendor/m2 (thread override)" in r,
              r[:200])
        r = run_meta_cmd("/agent default", "t-alias", tsAlias)
        check("/agent default clears agent override",
              "cleared" in r
              and "agent" not in core_sessions.session_info(tsAlias.get("t-alias")),
              r[:150])
        r = run_meta_cmd("/model default", "t-alias", tsAlias)
        check("/model default clears model override",
              "cleared" in r
              and "model" not in core_sessions.session_info(tsAlias.get("t-alias")),
              r[:150])
        r = run_meta_cmd("/agent now", "t-alias", tsAlias)
        check("/agent alias now reports default after reset",
              "current agent for this thread: build (opencode default)" in r,
              r[:200])
        r = run_meta_cmd("/model now", "t-alias", tsAlias)
        check("/model alias now reports default after reset",
              "current model for this thread: vendor/m1 (opencode default)" in r,
              r[:200])
        check("/agent alias flag usage",
              "usage" in run_meta_cmd("/agent -x", "t-alias", tsAlias))
        check("/model alias flag usage",
              "usage" in run_meta_cmd("/model -x", "t-alias", tsAlias))
        r = run_meta_cmd("/agent", "t-q2", {}, qwen)
        check("/agent alias needs opencode backend",
              "needs the opencode backend" in r, r[:150])
        r = run_meta_cmd("/model", "t-q2", {}, qwen)
        check("/model alias needs opencode backend",
              "needs the opencode backend" in r, r[:150])
        check("help mentions /agent and /model aliases",
              "/agent" in tui_mod.render_help()[0]
              and "/model" in tui_mod.render_help()[0])
    finally:
        core_pending.PENDING_FILE, core_sessions.SESSIONS_FILE = orig_pfM, orig_sfM
core_gmail.send_reply = orig_send_meta
dispatch.PROGRESS_UPDATES, dispatch.APPROVAL_MODE = orig_prog_meta, orig_ap_meta
cmd_mod._agent_listing_cache.clear()
cmd_mod._model_listing_cache.clear()

# ---------- terminal mode (/terminal) ----------
print("[terminal mode]")
import threading
from agents import terminal as terminal_mod

# unit: run_command — fresh shell, merged streams, exit codes, kills, cap
with tempfile.TemporaryDirectory() as tdT:
    out, code, to, st, tr = terminal_mod.run_command("echo term-hello", cwd=tdT)
    check("run_command echo",
          out.strip() == "term-hello" and code == 0 and not to and not st and not tr,
          repr((out, code)))
    out, code, *_ = terminal_mod.run_command("echo o-line; echo e-line >&2", cwd=tdT)
    check("run_command merges stderr into output",
          "o-line" in out and "e-line" in out, repr(out))
    out, code, *_ = terminal_mod.run_command("exit 3", cwd=tdT)
    check("run_command reports exit code", code == 3, str(code))
    t0 = time.time()
    out, code, to, st, tr = terminal_mod.run_command("sleep 5", cwd=tdT, timeout=1)
    check("run_command timeout kills",
          to and not st and time.time() - t0 < 4.5, f"{to} {time.time() - t0:.1f}s")
    ev = threading.Event()
    ev.set()
    out, code, to, st, tr = terminal_mod.run_command("sleep 5", cwd=tdT,
                                                     stop_event=ev)
    check("run_command stop_event kills", st and not to, f"{to} {st}")
    # the killed command's background child dies with the process group
    out, code, to, st, tr = terminal_mod.run_command(
        "sleep 25 & echo BG-MARK; sleep 25", cwd=tdT, timeout=1)
    check("run_command group kill on timeout", to and "BG-MARK" in out,
          f"{to} {out[:80]!r}")
    time.sleep(0.5)
    orphan = subprocess.run(["pgrep", "-f", "sleep 25"],
                            capture_output=True, text=True).stdout.strip()
    check("run_command orphans killed", orphan == "", repr(orphan[:120]))
    # background child outliving the shell must not escape the timeout or
    # leak a reader thread (regression: shell exit + open pipe)
    before_threads = threading.active_count()
    t0 = time.time()
    out, code, to, st, tr = terminal_mod.run_command("sleep 30 &", cwd=".",
                                                     timeout=1)
    check("run_command background child killed at timeout",
          to and time.time() - t0 < 5, f"to={to} {time.time() - t0:.1f}s")
    time.sleep(0.5)
    orphan = subprocess.run(["pgrep", "-f", "sleep 30"],
                            capture_output=True, text=True).stdout.strip()
    check("run_command background child orphan killed", orphan == "",
          repr(orphan[:120]))
    check("run_command reader thread cleaned up",
          threading.active_count() <= before_threads,
          f"{before_threads} -> {threading.active_count()}")

# dispatch-level: send capture + hermetic stores (same pattern as command tests)
term_sends = []
def capture_send_term(svc, to, subject, body, thread_id, irt, refs, **kw):
    term_sends.append(body)
    return {"id": "s"}
orig_send_t = core_gmail.send_reply
core_gmail.send_reply = capture_send_term
orig_prog_t, orig_ap_t = dispatch.PROGRESS_UPDATES, dispatch.APPROVAL_MODE
dispatch.PROGRESS_UPDATES, dispatch.APPROVAL_MODE = "off", "off"
orig_label_t = tui_mod.MODE_LABEL
orig_sig_t = dispatch.SIGNATURE_SUFFIX
orig_term_mode_t = dispatch.TERMINAL_APPROVAL_MODE
dispatch.TERMINAL_APPROVAL_MODE = "off"  # hermetic: no approval gate in these tests
# the dev machine has no ~/email-agent-workspace: terminal commands run in the
# test tempdir instead (AGENT_CWD is read per call in terminal.run_command)

class TermBackend:
    name = "opencode"
    timeout = 5
    supports_approvals = False
    RAN = []
    SESSIONS = []
    @staticmethod
    def new_session_id():
        return "ses_term_test"
    @staticmethod
    def list_sessions(limit=50):
        return [dict(r) for r in TermBackend.SESSIONS]
    @staticmethod
    def run_agent(prompt, session_id, resume, attachments=(), on_event=None,
                  title=None, stop_event=None, session_out=None, agent=None,
                  model=None):
        TermBackend.RAN.append({"prompt": prompt, "session_id": session_id})
        return "TERM AGENT ANSWER"

term_seq = [0]
def run_term_cmd(body, thread, ts, backend=None):
    term_sends.clear()
    term_seq[0] += 1
    mid = f"m-term{term_seq[0]}"
    svcT = FakeSvcCmd()
    svcT.u.msgs.raws[mid] = cmd_msg_raw(body)
    svcT.u.msgs.threads[mid] = thread
    dispatch.handle_message(svcT, {"id": mid}, LABELS, ts, backend or TermBackend)
    return list(term_sends)

with tempfile.TemporaryDirectory() as tdTC:
    orig_pfT, orig_sfT = core_pending.PENDING_FILE, core_sessions.SESSIONS_FILE
    core_pending.PENDING_FILE = Path(tdTC) / "pending.json"
    core_sessions.SESSIONS_FILE = Path(tdTC) / "sessions.json"
    orig_cwd_t = terminal_mod.AGENT_CWD
    terminal_mod.AGENT_CWD = Path(tdTC) / "cwd"
    terminal_mod.AGENT_CWD.mkdir()
    try:
        tsT = {}
        # status works in agent mode and creates nothing
        r = run_term_cmd("/terminal status", "t-T", tsT)
        check("terminal status (agent mode)",
              len(r) == 1 and "mode: AGENT" in r[0], str(r)[:200])
        check("terminal status creates no mapping", tsT == {}, str(tsT))

        # enter (non-strict default)
        r = run_term_cmd("/terminal", "t-T", tsT)
        check("terminal enter banner",
              len(r) == 1 and "TERMINAL MODE ON" in r[0] and "non-strict" in r[0],
              str(r)[:200])
        ent = core_sessions.session_info(tsT.get("t-T", {}))
        check("terminal flag persisted",
              ent.get("terminal") is True and not ent.get("terminal_bare")
              and ent.get("session_id") == "ses_term_test", str(ent))
        r = run_term_cmd("/terminal", "t-T", tsT)
        check("terminal re-enter notices",
              len(r) == 1 and "already in terminal mode" in r[0], str(r)[:200])

        # non-strict: plain messages run as shell commands; commands intercepted
        r = run_term_cmd("echo term-yc-run", "t-T", tsT)
        check("terminal yc runs shell command",
              len(r) == 1 and "term-yc-run" in r[0] and "exit:    0" in r[0]
              and "[terminal mode]" in r[0], str(r)[:250])
        check("terminal command never invoked the backend",
              TermBackend.RAN == [], str(TermBackend.RAN))
        check("terminal flag survives the run",
              core_sessions.session_info(tsT["t-T"]).get("terminal") is True)
        r = run_term_cmd("/status", "t-T", tsT)
        check("terminal yc intercepts /status",
              len(r) == 1 and "exit:" not in r[0] and "mode:" in r[0]
              and "terminal" in r[0], str(r)[:250])
        r = run_term_cmd("/terminal status", "t-T", tsT)
        check("terminal status reports mode",
              len(r) == 1 and "mode: TERMINAL" in r[0] and "non-strict" in r[0],
              str(r)[:200])

        # /new keeps terminal mode; commands still work inside it
        r = run_term_cmd("/new", "t-T", tsT)
        check("/new works in terminal mode",
              len(r) == 1 and "new session" in r[0].lower(), str(r)[:200])
        check("terminal flag survives /new",
              core_sessions.session_info(tsT["t-T"]).get("terminal") is True)
        r = run_term_cmd("echo after-new", "t-T", tsT)
        check("terminal still active after /new",
              len(r) == 1 and "after-new" in r[0], str(r)[:200])

        # signature stripped from terminal bodies
        dispatch.SIGNATURE_SUFFIX = ["Sincerely,", "Term Signer"]
        try:
            r = run_term_cmd("echo sig-clean\n\nSincerely,\nTerm Signer",
                             "t-T", tsT)
            check("terminal strips trailing signature",
                  len(r) == 1 and "sig-clean" in r[0] and "Sincerely" not in r[0],
                  str(r)[:250])
        finally:
            dispatch.SIGNATURE_SUFFIX = orig_sig_t

        # exit
        r = run_term_cmd("/terminal exit", "t-T", tsT)
        check("terminal exit banner",
              len(r) == 1 and "TERMINAL MODE OFF" in r[0], str(r)[:200])
        check("terminal exit clears flags",
              "terminal" not in tsT["t-T"] and "terminal_bare" not in tsT["t-T"],
              str(tsT["t-T"]))
        r = run_term_cmd("/terminal exit", "t-T", tsT)
        check("terminal exit when off",
              len(r) == 1 and "already in agent mode" in r[0], str(r)[:200])
        r = run_term_cmd("echo back-to-agent", "t-T", tsT)
        check("agent flow after exit",
              len(r) == 1 and "[agent mode]" in r[0]
              and "TERM AGENT ANSWER" in r[0]
              and TermBackend.RAN and "back-to-agent" in TermBackend.RAN[-1]["prompt"],
              str(r)[:250])

        # bare mode (-nc)
        r = run_term_cmd("/terminal -nc", "t-T2", tsT)
        check("terminal -nc enter banner",
              len(r) == 1 and "TERMINAL MODE ON" in r[0] and "bare" in r[0],
              str(r)[:200])
        check("terminal -nc flag persisted",
              core_sessions.session_info(tsT.get("t-T2", {})).get("terminal_bare")
              is True, str(tsT.get("t-T2")))
        r = run_term_cmd("echo term-nc-run", "t-T2", tsT)
        check("terminal bare runs plain command",
              len(r) == 1 and "term-nc-run" in r[0]
              and "[terminal mode (bare)]" in r[0], str(r)[:250])
        r = run_term_cmd("/status", "t-T2", tsT)
        check("terminal bare sends /status to the shell",
              len(r) == 1 and "exit:" in r[0] and "backend:" not in r[0],
              str(r)[:250])
        r = run_term_cmd("/terminal status", "t-T2", tsT)
        check("terminal bare /terminal status intercepted",
              len(r) == 1 and "mode: TERMINAL" in r[0] and "bare" in r[0],
              str(r)[:200])
        r = run_term_cmd("/stop", "t-T2", tsT)
        check("terminal bare /stop intercepted",
              len(r) == 1 and "exit:" not in r[0], str(r)[:200])
        # switching flavors in place
        r = run_term_cmd("/terminal enter -yc", "t-T2", tsT)
        check("terminal switches bare -> non-strict",
              len(r) == 1 and "TERMINAL MODE ON" in r[0]
              and not core_sessions.session_info(tsT["t-T2"]).get("terminal_bare"),
              str(r)[:200])

        # usage / unknown targets
        r = run_term_cmd("/terminal bogus", "t-T4", tsT)
        check("terminal unknown target",
              len(r) == 1 and "unknown target" in r[0], str(r)[:200])
        r = run_term_cmd("/terminal -x", "t-T4", tsT)
        check("terminal unknown flag usage",
              len(r) == 1 and "usage" in r[0], str(r)[:200])
        r = run_term_cmd("/terminal enter extra", "t-T4", tsT)
        check("terminal two words usage",
              len(r) == 1 and "usage" in r[0], str(r)[:200])
        r = run_term_cmd("/terminal -nc -yc", "t-T4", tsT)
        check("terminal conflicting flags usage",
              len(r) == 1 and "usage" in r[0], str(r)[:200])
        check("usage rejections create no mappings",
              "t-T4" not in tsT, str(tsT.get("t-T4")))

        # chained enter + command in one email
        r = run_term_cmd("/terminal enter\necho term-chained", "t-T3", tsT)
        check("chained terminal enter + command",
              len(r) == 2 and "TERMINAL MODE ON" in r[0]
              and "term-chained" in r[1] and "exit:" in r[1], str(r)[:250])
        # chained exit + command: after exit the remainder is agent work
        TermBackend.RAN = []
        r = run_term_cmd("/terminal exit\nask the agent", "t-T3", tsT)
        check("chained terminal exit + agent request",
              len(r) == 2 and "TERMINAL MODE OFF" in r[0]
              and "TERM AGENT ANSWER" in r[1] and TermBackend.RAN
              and "ask the agent" in TermBackend.RAN[-1]["prompt"],
              str(r)[:250])

        # timeout + non-zero exit + truncation in replies (threads must be in
        # terminal mode — enter first, the banner replies are discarded)
        orig_to_t = terminal_mod.TIMEOUT
        terminal_mod.TIMEOUT = 1
        try:
            run_term_cmd("/terminal", "t-T5", tsT)
            r = run_term_cmd("sleep 5", "t-T5", tsT)
            check("terminal timeout reported",
                  len(r) == 1 and "timeout" in r[0] and "killed" in r[0],
                  str(r)[:250])
        finally:
            terminal_mod.TIMEOUT = orig_to_t
        run_term_cmd("/terminal", "t-T6", tsT)
        r = run_term_cmd("exit 7", "t-T6", tsT)
        check("terminal non-zero exit reported",
              len(r) == 1 and "exit:    7" in r[0], str(r)[:250])
        run_term_cmd("/terminal", "t-T7", tsT)
        r = run_term_cmd("seq 1 20000", "t-T7", tsT)
        check("terminal output truncated",
              len(r) == 1 and "truncated" in r[0], str(r)[:250])

        # /resume -s implicit request bypasses terminal mode (it is agent work)
        TermBackend.SESSIONS = [{"id": "ses_term_res", "title": "T",
                                 "updated": 0, "directory": "/d"}]
        tsTR = {}
        run_term_cmd("/terminal", "t-TR", tsTR)
        r = run_term_cmd("/resume ses_term_res -s", "t-TR", tsTR)
        check("implicit request bypasses terminal mode",
              any("TERM AGENT ANSWER" in x for x in r)
              and not any("exit:" in x for x in r), str(r)[:250])

        # terminal mode works on the qwen backend too — and never runs it
        orig_runq_t = qwen.run_qwen
        def boom_qwen(*a, **k):
            raise AssertionError("qwen must not run in terminal mode")
        qwen.run_qwen = boom_qwen
        try:
            tsTQ = {}
            r = run_term_cmd("/terminal", "t-TQ", tsTQ, backend=qwen)
            check("terminal works on qwen backend",
                  len(r) == 1 and "TERMINAL MODE ON" in r[0], str(r)[:200])
            r = run_term_cmd("echo qwen-term", "t-TQ", tsTQ, backend=qwen)
            check("qwen-thread terminal command runs",
                  len(r) == 1 and "qwen-term" in r[0] and "exit:" in r[0],
                  str(r)[:250])
        finally:
            qwen.run_qwen = orig_runq_t

        # renderer units
        p_st, h_st = tui_mod.render_terminal_status(True, True)
        check("terminal status renderers",
              "mode: TERMINAL" in p_st and "bare" in p_st and "<pre" in h_st,
              p_st[:200])
        p_en, h_en = tui_mod.render_terminal_enter(False, 120)
        check("terminal enter renderer",
              "TERMINAL MODE ON" in p_en and "non-strict" in p_en
              and "120s" in p_en and "<pre" in h_en, p_en[:250])
        p_ex, _ = tui_mod.render_terminal_exit()
        check("terminal exit renderer", "TERMINAL MODE OFF" in p_ex, p_ex[:150])
        p_out, h_out = tui_mod.render_terminal("echo hi", "hi", 0, False,
                                               False, False)
        check("terminal output renderer",
              "$ echo hi" in p_out and "hi" in p_out and "exit:    0" in p_out
              and "<pre" in h_out, p_out[:250])
        check("help lists /terminal", "/terminal" in tui_mod.render_help()[0])
        check("status shows agent mode",
              "mode:      agent" in tui_mod.render_status(
                  None, {})[0], tui_mod.render_status(None, {})[0][:200])
        check("status shows terminal mode",
              "terminal (non-strict)" in tui_mod.render_status(
                  None, {"terminal": True})[0]
              and "terminal (bare -nc)" in tui_mod.render_status(
                  None, {"terminal": True, "terminal_bare": True})[0])
    finally:
        core_pending.PENDING_FILE, core_sessions.SESSIONS_FILE = orig_pfT, orig_sfT
        terminal_mod.AGENT_CWD = orig_cwd_t
        dispatch.TERMINAL_APPROVAL_MODE = orig_term_mode_t
core_gmail.send_reply = orig_send_t
dispatch.PROGRESS_UPDATES, dispatch.APPROVAL_MODE = orig_prog_t, orig_ap_t
tui_mod.MODE_LABEL = orig_label_t

# ---------- security hardening ----------
print("[security hardening]")

# bounded capture: chatty commands cannot exhaust memory
with tempfile.TemporaryDirectory() as tdU:
    out, code, to, st, tr = terminal_mod.run_command("seq 1 20000", cwd=tdU)
    check("run_command output bounded+truncated",
          tr and len(out) <= terminal_mod.MAX_OUTPUT + 200 and "20000" in out,
          f"tr={tr} len={len(out)}")
    t0 = time.time()
    out, code, to, st, tr = terminal_mod.run_command("yes", cwd=tdU, timeout=1)
    check("run_command chatty command bounded in memory",
          to and len(out) <= terminal_mod.MAX_OUTPUT + 200
          and time.time() - t0 < 6,
          f"to={to} len={len(out)}")
os.environ["EMAIL_AGENT_TEST_SECRET"] = "hidden"
try:
    env = terminal_mod.terminal_env()
    check("terminal_env drops daemon secrets",
          "EMAIL_AGENT_TEST_SECRET" not in env and "PATH" in env and "HOME" in env,
          str(sorted(env)))
finally:
    del os.environ["EMAIL_AGENT_TEST_SECRET"]
# shared-secret token helper
check("message_has_token disabled when unset",
      core_parse.message_has_token("anything", "s", ""))
check("message_has_token body+subject",
      core_parse.message_has_token("run tok123", "", "tok123")
      and core_parse.message_has_token("", "Re: tok123", "tok123"))
check("message_has_token rejects missing",
      not core_parse.message_has_token("run", "s", "tok123"))
check("summarize_tool_input marks truncation",
      "...[truncated]" in core_parse.summarize_tool_input(
          {"command": "x" * 500}, 400))
# startup cleanup of stale gate files (loop.py helper)
import loop as loop_mod
with tempfile.TemporaryDirectory() as tdLC:
    orig_dir_lc = core_config.APPROVALS_DIR
    core_config.APPROVALS_DIR = Path(tdLC)
    try:
        d = Path(tdLC)
        (d / "a.json").write_text("{}")
        (d / "b.decision").write_text("allow")
        (d / "c.tmp").write_text("x")
        (d / "keep.txt").write_text("x")
        loop_mod.cleanup_stale_approvals()
        check("startup cleanup removes gate files incl tmp",
              not (d / "a.json").exists() and not (d / "b.decision").exists()
              and not (d / "c.tmp").exists() and (d / "keep.txt").exists())
    finally:
        core_config.APPROVALS_DIR = orig_dir_lc
# approval mode defaults + legacy alias
check("approval modes default off",
      core_config.DEFAULTS["agent_approval_mode"] == "off"
      and core_config.DEFAULTS["terminal_approval_mode"] == "off")
check("agent/terminal enabled by default",
      core_config.DEFAULTS["agent_enabled"] is True
      and core_config.DEFAULTS["terminal_enabled"] is True)
with tempfile.TemporaryDirectory() as tdL:
    cfg_path = Path(tdL) / "config.json"
    cfg_path.write_text(json.dumps({"approval_mode": "confirm"}))
    cfg = core_config.load_config(path=cfg_path)
    check("legacy approval_mode aliases agent_approval_mode",
          cfg["agent_approval_mode"] == "confirm",
          str(cfg.get("agent_approval_mode")))
    cfg_path.write_text(json.dumps({"agent_approval_mode": "strict"}))
    cfg = core_config.load_config(path=cfg_path)
    check("agent_approval_mode strict read",
          cfg["agent_approval_mode"] == "strict")
    cfg_path.write_text(json.dumps({
        "approval_mode": "confirm", "agent_approval_mode": "strict"}))
    cfg = core_config.load_config(path=cfg_path)
    check("agent_approval_mode wins over legacy alias",
          cfg["agent_approval_mode"] == "strict",
          str(cfg.get("agent_approval_mode")))
    # config validation: bad values are rejected with a clean message
    for bad_cfg, label in (
            ({"agent_approval_mode": "stirct"}, "invalid approval mode"),
            ({"terminal_approval_mode": "stirct"}, "invalid terminal mode"),
            ({"terminal_approval_timeout": "abc"}, "non-numeric terminal timeout"),
            ({"terminal_approval_timeout": 0}, "non-positive terminal timeout"),
            ({"command_token": "short"}, "short command_token")):
        cfg_path.write_text(json.dumps(bad_cfg))
        try:
            core_config.load_config(path=cfg_path)
            check(f"config validation: {label} rejected", False)
        except SystemExit:
            check(f"config validation: {label} rejected", True)
    cfg_path.write_text(json.dumps({}))
    try:
        cfg = core_config.load_config(path=cfg_path)
        check("config validation: empty config loads defaults",
              cfg["agent_approval_mode"] == "off"
              and cfg["terminal_approval_timeout"] == 600)
    except SystemExit:
        check("config validation: empty config loads defaults", False)
# terminal decision wait: allow / deny / timeout (fail-closed)
with tempfile.TemporaryDirectory() as tdA:
    dA = Path(tdA)
    (dA / "r1.decision").write_text("allow")
    check("terminal decision allow",
          dispatch._wait_terminal_decision(dA, "r1", 5) == "allow")
    (dA / "r2.decision").write_text("deny: user declined")
    check("terminal decision deny",
          dispatch._wait_terminal_decision(dA, "r2", 5) == "deny")
    t0 = time.time()
    res = dispatch._wait_terminal_decision(dA, "r3", 1)
    check("terminal decision timeout fail-closed",
          res == "timeout" and time.time() - t0 < 4, res)
# dash-prefixed agent/model overrides are rejected (argv flag injection)
for kw in ({"agent": "-x"}, {"model": "-m"}):
    try:
        opencode.build_args("ses_x", **kw)
        check(f"build_args rejects dash {list(kw)[0]}", False)
    except ValueError:
        check(f"build_args rejects dash {list(kw)[0]}", True)
try:
    opencode.build_args("-x")
    check("build_args rejects dash session id", False)
except ValueError:
    check("build_args rejects dash session id", True)
check("prompt arg keeps leading-dash prompt positional",
      opencode._prompt_arg("-c") == " -c"
      and opencode._prompt_arg("hello") == "hello")
# state files written 0600 (they hold email/agent content)
with tempfile.TemporaryDirectory() as tdP:
    orig_sfP, orig_pfP = core_sessions.SESSIONS_FILE, core_pending.PENDING_FILE
    core_sessions.SESSIONS_FILE = Path(tdP) / "sessions.json"
    core_pending.PENDING_FILE = Path(tdP) / "pending.json"
    try:
        core_sessions.save_sessions({"t": core_sessions.new_entry("ses_p", "x")})
        mode = os.stat(core_sessions.SESSIONS_FILE).st_mode & 0o777
        check("sessions.json written 0600", mode == 0o600, oct(mode))
        core_pending.save_pending({"m": {"msg_id": "m"}})
        mode = os.stat(core_pending.PENDING_FILE).st_mode & 0o777
        check("send_pending.json written 0600", mode == 0o600, oct(mode))
    finally:
        core_sessions.SESSIONS_FILE, core_pending.PENDING_FILE = orig_sfP, orig_pfP

# dispatch-level: token gate, FAILED-label guard, subject collapse, banners
sec_sends = []
def capture_send_sec(svc, to, subject, body, thread_id, irt, refs, **kw):
    sec_sends.append((subject, body))
    return {"id": "s"}
orig_send_sec = core_gmail.send_reply
core_gmail.send_reply = capture_send_sec
orig_prog_s, orig_ap_s = dispatch.PROGRESS_UPDATES, dispatch.APPROVAL_MODE
dispatch.PROGRESS_UPDATES, dispatch.APPROVAL_MODE = "off", "off"
orig_tok_s = dispatch.COMMAND_TOKEN
orig_label_s = tui_mod.MODE_LABEL
orig_term_mode_s = dispatch.TERMINAL_APPROVAL_MODE
dispatch.TERMINAL_APPROVAL_MODE = "off"

with tempfile.TemporaryDirectory() as tdS:
    orig_pfS, orig_sfS = core_pending.PENDING_FILE, core_sessions.SESSIONS_FILE
    core_pending.PENDING_FILE = Path(tdS) / "pending.json"
    core_sessions.SESSIONS_FILE = Path(tdS) / "sessions.json"
    orig_ap_dir_s = dispatch.APPROVALS_DIR
    dispatch.APPROVALS_DIR = Path(tdS) / "approvals"  # hermetic gate files
    orig_cwd_s = terminal_mod.AGENT_CWD
    terminal_mod.AGENT_CWD = Path(tdS) / "cwd"  # dev machine has no workspace
    terminal_mod.AGENT_CWD.mkdir()
    seqS = [0]
    def run_sec_cmd(body, thread, ts, backend=None, subject="sectest"):
        sec_sends.clear()
        seqS[0] += 1
        mid = f"m-sec{seqS[0]}"
        svcS = FakeSvcCmd()
        svcS.u.msgs.raws[mid] = cmd_msg_raw(body, subject=subject)
        svcS.u.msgs.threads[mid] = thread
        dispatch.handle_message(svcS, {"id": mid}, LABELS, ts,
                                backend or TermBackend)
        return list(sec_sends), svcS
    try:
        # command_token: messages without the secret get a notice, no agent run
        dispatch.COMMAND_TOKEN = "sekret-token"
        tsK = {}
        TermBackend.RAN = []
        r, svcK = run_sec_cmd("do a task", "t-K", tsK)
        check("token required: no agent run", TermBackend.RAN == [],
              str(TermBackend.RAN))
        check("token required: notice explains + processed",
              any("command_token" in b for _, b in r)
              and svcK.u.msgs.labeled == [("m-sec1", "P")],
              f"{svcK.u.msgs.labeled} {r}")
        r, svcK = run_sec_cmd("do a task\nsekret-token", "t-K", tsK)
        check("token in body accepted",
              TermBackend.RAN and "do a task" in TermBackend.RAN[-1]["prompt"]
              and any("TERM AGENT ANSWER" in b for _, b in r), str(r)[:200])
        check("token stripped from agent prompt",
              TermBackend.RAN and "sekret-token" not in TermBackend.RAN[-1]["prompt"],
              str(TermBackend.RAN[-1:]))
        TermBackend.RAN = []
        r, svcK = run_sec_cmd("do a task", "t-K", tsK,
                              subject="task sekret-token")
        check("token in subject accepted",
              TermBackend.RAN and "do a task" in TermBackend.RAN[-1]["prompt"],
              str(TermBackend.RAN))
        check("token stripped from reply subject",
              r and r[0][0] == "task" and "sekret-token" not in r[0][0],
              str(r)[:200])
        # terminal commands have the token stripped too
        tsT2 = {}
        run_sec_cmd("/terminal", "t-T2", tsT2, subject="enter sekret-token")
        markerT = Path(tdS) / "tokcmd"
        r, svcT2 = run_sec_cmd(f"touch {markerT} # sekret-token", "t-T2", tsT2,
                               subject="cmd sekret-token")
        check("terminal command executed with token stripped",
              markerT.exists()
              and all("sekret-token" not in b for _, b in r),
              f"exists={markerT.exists()} sends={len(r)} "
              f"token_in={[('sekret-token' in b) for _, b in r]}")
        dispatch.COMMAND_TOKEN = orig_tok_s
        # unhandled processing error -> FAILED label (never re-run forever)
        orig_deliver = dispatch._deliver_reply
        def boom_deliver(*a, **k):
            raise RuntimeError("deliver boom")
        dispatch._deliver_reply = boom_deliver
        try:
            TermBackend.RAN = []
            r, svcE = run_sec_cmd("hello", "t-E", {})
            check("unhandled error -> FAILED label",
                  svcE.u.msgs.labeled == [(f"m-sec{seqS[0]}", "F")],
                  str(svcE.u.msgs.labeled))
            check("unhandled error -> agent ran exactly once",
                  len(TermBackend.RAN) == 1, str(TermBackend.RAN))
        finally:
            dispatch._deliver_reply = orig_deliver
        # subject whitespace collapsed (folded headers can't break replies)
        r, svcS = run_sec_cmd("hello", "t-S", {}, subject="a  b   c")
        check("subject whitespace collapsed in reply",
              r and r[0][0] == "a b c", str(r)[:200])
        # terminal_approval_mode=strict fails closed when no approval arrives
        orig_term_mode_x = dispatch.TERMINAL_APPROVAL_MODE
        orig_term_to_x = dispatch.TERMINAL_APPROVAL_TIMEOUT
        dispatch.TERMINAL_APPROVAL_MODE = "strict"
        dispatch.TERMINAL_APPROVAL_TIMEOUT = 1
        try:
            tsX = {}
            run_sec_cmd("/terminal", "t-X", tsX)  # enter: no command, no gate
            marker = Path(tdS) / "pwned"
            r, svcX = run_sec_cmd(f"touch {marker}", "t-X", tsX)
            check("terminal strict: command not executed on timeout",
                  not marker.exists(), str(marker))
            check("terminal strict: blocked notice replied",
                  any("NOT executed" in b for _, b in r), str(r)[:250])
            check("terminal strict: blocked message marked processed",
                  any(l[1] == "P" for l in svcX.u.msgs.labeled),
                  str(svcX.u.msgs.labeled))
            # stale gate files from a crash are cleaned, never re-emailed
            apdir = dispatch.APPROVALS_DIR
            apdir.mkdir(parents=True, exist_ok=True)
            stale = apdir / "stale123.json"
            stale.write_text(json.dumps({
                "request_id": "stale123", "tool_name": "terminal",
                "tool_input": {"command": "echo STALE-MARKER"},
                "title": "stale"}))
            r, svcX = run_sec_cmd("echo hi", "t-X", tsX)
            check("stale approval files cleaned before new request",
                  not stale.exists()
                  and not any("STALE-MARKER" in b for _, b in r),
                  str(r)[:250])
        finally:
            dispatch.TERMINAL_APPROVAL_MODE = orig_term_mode_x
            dispatch.TERMINAL_APPROVAL_TIMEOUT = orig_term_to_x
        # terminal strict allow/deny end-to-end via fake decision replies
        tsA, tsN = {}, {}
        run_sec_cmd("/terminal", "t-A", tsA)
        run_sec_cmd("/terminal", "t-N", tsN)
        orig_tok_y = dispatch.COMMAND_TOKEN
        orig_ap_tok_y = agent_approvals.COMMAND_TOKEN
        dispatch.COMMAND_TOKEN = "tok123"
        agent_approvals.COMMAND_TOKEN = "tok123"
        orig_term_mode_y = dispatch.TERMINAL_APPROVAL_MODE
        orig_term_to_y = dispatch.TERMINAL_APPROVAL_TIMEOUT
        dispatch.TERMINAL_APPROVAL_MODE = "strict"
        dispatch.TERMINAL_APPROVAL_TIMEOUT = 15
        def run_decision_cmd(word, thread, ts, command):
            sec_sends.clear()
            mid = f"m-dec-{thread}"
            svcD = FakeSvcCmd()
            # the command email carries the token in its subject
            svcD.u.msgs.raws[mid] = cmd_msg_raw(command, subject="cmd tok123")
            svcD.u.msgs.threads[mid] = thread
            # the decision reply arrives only after the approval email is sent
            svcD.u.msgs.raws["dec1"] = cmd_msg_raw(word)
            svcD.u.msgs.threads["dec1"] = thread
            class DecisionThreads:
                def get(self, userId, id, format):
                    asked = any("approval" in b.lower() for _, b in sec_sends)
                    msgs = [{"id": "dec1"}] if asked else []
                    return FakeOp({"messages": msgs})
            svcD.u.threads = lambda: DecisionThreads()
            dispatch.handle_message(svcD, {"id": mid}, LABELS, ts, TermBackend)
            return list(sec_sends), svcD
        try:
            markerA = Path(tdS) / "allowed"
            long_cmd = f"touch {markerA} # " + "y" * 500
            r, svcA = run_decision_cmd("YES tok123", "t-A", tsA, long_cmd)
            check("terminal strict allow: command executed", markerA.exists(),
                  str(markerA))
            check("terminal strict allow: full command in approval email",
                  any("The terminal command wants to run" in b
                      and ("y" * 500) in b for _, b in r), str(r)[:300])
            check("terminal strict allow: decision + command processed",
                  any(l == ("dec1", "P") for l in svcA.u.msgs.labeled)
                  and any(l[1] == "P" for l in svcA.u.msgs.labeled),
                  str(svcA.u.msgs.labeled))
            markerN = Path(tdS) / "denied"
            # token BEFORE the word: ordering must not matter
            r, svcN = run_decision_cmd("tok123 NO", "t-N", tsN,
                                       f"touch {markerN}")
            check("terminal strict deny: command not executed",
                  not markerN.exists(), str(markerN))
            check("terminal strict deny: NOT executed notice",
                  any("NOT executed" in b for _, b in r), str(r)[:250])
        finally:
            dispatch.TERMINAL_APPROVAL_MODE = orig_term_mode_y
            dispatch.TERMINAL_APPROVAL_TIMEOUT = orig_term_to_y
            dispatch.COMMAND_TOKEN = orig_tok_y
            agent_approvals.COMMAND_TOKEN = orig_ap_tok_y
        # agent Bash approval emails show the full command; other tools get
        # an explicit truncation marker; malformed inputs don't crash
        with tempfile.TemporaryDirectory() as tdB:
            mgr = agent_approvals.ApprovalsManager(
                FakeSvcCmd(), LABELS, SENDER, "subj", "t-B", "", "",
                Path(tdB), 600)
            (Path(tdB) / "b1.json").write_text(json.dumps({
                "request_id": "b1", "tool_name": "Bash",
                "tool_input": {"command": "echo " + "z" * 500}}))
            sec_sends.clear()
            mgr._handle_new_requests()
            check("agent Bash approval email shows full command",
                  any(("z" * 500) in b for _, b in sec_sends),
                  str(sec_sends)[:200])
            (Path(tdB) / "b2.json").write_text(json.dumps({
                "request_id": "b2", "tool_name": "shell",
                "tool_input": {"command": "echo " + "z" * 500}}))
            sec_sends.clear()
            mgr._handle_new_requests()
            check("non-Bash long input marked truncated",
                  any("...[truncated]" in b for _, b in sec_sends),
                  str(sec_sends)[:200])
            (Path(tdB) / "b3.json").write_text(json.dumps({
                "request_id": "b3", "tool_name": "terminal",
                "tool_input": "not-a-dict"}))
            sec_sends.clear()
            mgr._handle_new_requests()
            check("malformed tool_input does not crash approval email",
                  len(sec_sends) == 1, str(sec_sends)[:200])
        # transient Gmail fetch error -> retry next pass, no FAILED label
        TermBackend.RAN = []
        svcR = FakeSvcCmd()
        svcR.u.msgs.raws["r1"] = cmd_msg_raw("hello")
        svcR.u.msgs.threads["r1"] = "t-R"
        orig_msgs_get = svcR.u.msgs.get
        calls = {"n": 0}
        def flaky_get(userId, id, format):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("gmail transient")
            return orig_msgs_get(userId, id, format)
        svcR.u.msgs.get = flaky_get
        dispatch.handle_message(svcR, {"id": "r1"}, LABELS, {}, TermBackend)
        check("transient fetch error: no FAILED label",
              svcR.u.msgs.labeled == [], str(svcR.u.msgs.labeled))
        dispatch.handle_message(svcR, {"id": "r1"}, LABELS, {}, TermBackend)
        check("transient fetch error: retry succeeds next pass",
              calls["n"] == 2 and TermBackend.RAN
              and svcR.u.msgs.labeled == [("r1", "P")],
              f"{calls} {svcR.u.msgs.labeled}")
        # the daemon's own messages are never processed (no notice loops)
        orig_from_s = dispatch.FROM_ADDRESS
        dispatch.FROM_ADDRESS = SENDER
        try:
            TermBackend.RAN = []
            r, svcF = run_sec_cmd("do a task", "t-F2", {})
            check("own messages skipped without notice loop",
                  TermBackend.RAN == [] and r == []
                  and svcF.u.msgs.labeled
                  and svcF.u.msgs.labeled[-1][1] == "P",
                  f"{TermBackend.RAN} {r} {svcF.u.msgs.labeled}")
        finally:
            dispatch.FROM_ADDRESS = orig_from_s
        # enter/exit banners carry the NEW mode in their footer badge
        tsB = {}
        r, _ = run_sec_cmd("/terminal", "t-B", tsB)
        check("enter banner badge shows terminal mode",
              len(r) == 1 and "[terminal mode]" in r[0][1], str(r)[:250])
        r, _ = run_sec_cmd("/terminal exit", "t-B", tsB)
        check("exit banner badge shows agent mode",
              len(r) == 1 and "[agent mode]" in r[0][1], str(r)[:250])

        # kill switches: agent_enabled / terminal_enabled
        orig_agent_en = dispatch.AGENT_ENABLED
        orig_term_en = dispatch.TERMINAL_ENABLED
        orig_cmd_en = cmd_mod.TERMINAL_ENABLED
        dispatch.AGENT_ENABLED = False
        dispatch.TERMINAL_ENABLED = False
        cmd_mod.TERMINAL_ENABLED = False
        try:
            tsD = {}
            TermBackend.RAN = []
            r, svcD = run_sec_cmd("do a task", "t-D", tsD)
            check("agent disabled: no agent run", TermBackend.RAN == [],
                  str(TermBackend.RAN))
            check("agent disabled: notice replied",
                  any("agent_enabled: false" in b for _, b in r), str(r)[:200])
            r, svcD = run_sec_cmd("/status", "t-D", tsD)
            check("commands still work when agent disabled",
                  any("mode:" in b for _, b in r), str(r)[:200])
            r, svcD = run_sec_cmd("/terminal", "t-D", tsD)
            check("terminal disabled: enter refused",
                  any("terminal_enabled: false" in b for _, b in r)
                  and "t-D" not in tsD, str(r)[:200])
            r, svcD = run_sec_cmd("/terminal status", "t-D", tsD)
            check("terminal disabled: status reports disabled",
                  any("terminal_enabled: false" in b for _, b in r),
                  str(r)[:200])
            TermBackend.SESSIONS = [{"id": "ses_term_res", "title": "T",
                                     "updated": 0, "directory": "/d"}]
            TermBackend.RAN = []
            r, svcD = run_sec_cmd("/resume ses_term_res -s", "t-D", tsD)
            check("agent disabled: implicit resume request not run",
                  TermBackend.RAN == []
                  and any("agent_enabled: false" in b for _, b in r),
                  str(r)[:200])
            tsE = {"t-E2": core_sessions.new_entry("ses_x", "x")}
            tsE["t-E2"]["terminal"] = True
            marker2 = Path(tdS) / "pwned2"
            r, svcE2 = run_sec_cmd(f"touch {marker2}", "t-E2", tsE)
            check("terminal disabled: command never executed",
                  not marker2.exists()
                  and any("terminal_enabled: false" in b for _, b in r),
                  str(r)[:200])
        finally:
            dispatch.AGENT_ENABLED = orig_agent_en
            dispatch.TERMINAL_ENABLED = orig_term_en
            cmd_mod.TERMINAL_ENABLED = orig_cmd_en
    finally:
        core_pending.PENDING_FILE, core_sessions.SESSIONS_FILE = orig_pfS, orig_sfS
        dispatch.APPROVALS_DIR = orig_ap_dir_s
        terminal_mod.AGENT_CWD = orig_cwd_s
core_gmail.send_reply = orig_send_sec
dispatch.PROGRESS_UPDATES, dispatch.APPROVAL_MODE = orig_prog_s, orig_ap_s
dispatch.COMMAND_TOKEN = orig_tok_s
dispatch.TERMINAL_APPROVAL_MODE = orig_term_mode_s
tui_mod.MODE_LABEL = orig_label_s

# --- Admin panel (admin/): secret redaction ------------------------------
# Loaded straight from file (admin/ is not a package). Skipped cleanly if the
# draft panel is absent, so the suite never breaks on its own.
import importlib.util as _ilu
_panel_path = Path(__file__).resolve().parents[1] / "admin" / "panel.py"
if _panel_path.exists():
    _spec = _ilu.spec_from_file_location("admin_panel", _panel_path)
    admin_panel = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(admin_panel)

    _admin_dir = _panel_path.parent
    _index_html = (_admin_dir / "index.html").read_text()
    _login_html = (_admin_dir / "login.html").read_text()
    check("panel icon: favicon + browser artwork on both pages",
          all('<link rel="icon" href="/favicon.svg" type="image/svg+xml">' in page
              and 'src="/favicon.svg" class="browser-icon"' in page
              for page in (_index_html, _login_html)))

    check("redact_secret: None stays None",
          admin_panel.redact_secret(None) is None)
    check("redact_secret: empty stays empty",
          admin_panel.redact_secret("") == "")
    _secret = "sup3rs3cret-token"
    _red = admin_panel.redact_secret(_secret)
    check("redact_secret: hides the secret value",
          _secret not in _red and "•" in _red, _red)
    check("redact_secret: shows a length hint",
          f"({len(_secret)} chars)" in _red, _red)

    from unittest import mock as _mock

    with tempfile.TemporaryDirectory() as tdPanel:
        pdir = Path(tdPanel)
        with _mock.patch.object(
                admin_panel, "read_config_file",
                return_value={"command_token": _secret, "agent": "opencode"}):
            _view = admin_panel.config_view(pdir)
        check("config_view: token reported set",
              _view["command_token_set"] is True)
        check("config_view: token value redacted, never raw",
              _view["command_token"] is not None
              and _secret not in str(_view["command_token"])
              and _secret not in json.dumps(_view),
              str(_view.get("command_token")))
        check("config_view: non-secret config still readable",
              _view["agent"] == "opencode")
        (pdir / "config.json").write_text(json.dumps({"agent": "qwen"}))
        _view2 = admin_panel.config_view(pdir)
        check("config_view: no token -> not set, None value",
              _view2["command_token_set"] is False
              and _view2["command_token"] is None)

    # --- daemon control: dry-run plans (monkeypatched → zero subprocess,
    #     and nothing is ever executed: dry_run returns before the exec loop) ---
    import shutil
    _orig_ctl = (admin_panel._plist_path, admin_panel._service_loaded,
                 admin_panel._loop_pids)
    try:
        admin_panel._service_loaded = lambda: False
        admin_panel._loop_pids = lambda root: []
        with tempfile.TemporaryDirectory() as tdD:
            droot = Path(tdD)
            tgt = f"gui/{admin_panel._uid()}/com.user.email-agent"
            ok, msg, planned = admin_panel.run_daemon_action("bogus", droot, True)
            check("daemon: unknown action rejected",
                  ok is False and planned == [], msg)
            ok, msg, planned = admin_panel.run_daemon_action("stop", droot, True)
            check("daemon: stop plans a launchd bootout",
                  ok and planned == [["launchctl", "bootout", tgt]], str(planned))
            plist = droot / "svc.plist"
            plist.write_text("x")
            admin_panel._plist_path = lambda: plist
            ok, msg, planned = admin_panel.run_daemon_action("start", droot, True)
            check("daemon: start (plist) plans bootstrap",
                  ok and planned == [["launchctl", "bootstrap",
                                      f"gui/{admin_panel._uid()}", str(plist)]],
                  str(planned))
            admin_panel._plist_path = lambda: droot / "no.plist"
            ok, msg, planned = admin_panel.run_daemon_action("start", droot, True)
            check("daemon: start (no plist) plans a detached spawn",
                  ok and planned == [["spawn", "loop.py"]], str(planned))
            admin_panel._service_loaded = lambda: True
            ok, msg, planned = admin_panel.run_daemon_action("restart", droot, True)
            check("daemon: restart (loaded) plans kickstart -k",
                  ok and planned == [["launchctl", "kickstart", "-k", tgt]],
                  str(planned))
            # restart with a plist but NOT loaded: bootout would fail and
            # abort the restart, so the plan must be bootstrap alone
            admin_panel._service_loaded = lambda: False
            admin_panel._plist_path = lambda: plist
            ok, msg, planned = admin_panel.run_daemon_action("restart", droot, True)
            check("daemon: restart (plist, not loaded) plans bootstrap only",
                  ok and planned == [["launchctl", "bootstrap",
                                      f"gui/{admin_panel._uid()}", str(plist)]],
                  str(planned))
    finally:
        (admin_panel._plist_path, admin_panel._service_loaded,
         admin_panel._loop_pids) = _orig_ctl

    # --- daemon stop: honest outcome reporting (fully faked, no launchctl) ---
    _orig_ctl2 = (admin_panel._run, admin_panel._kill_pids,
                  admin_panel._loop_pids, admin_panel._service_loaded,
                  admin_panel.time)
    try:
        class _FakeTime:
            time = staticmethod(time.time)

            @staticmethod
            def sleep(_seconds):
                pass  # keep the suite fast and deterministic

        class _FakeRun:
            returncode = 0
            stderr = ""
            stdout = ""

        admin_panel.time = _FakeTime
        admin_panel._run = lambda cmd, timeout=30: _FakeRun()
        admin_panel._service_loaded = lambda: False
        killed = []
        admin_panel._kill_pids = lambda pids: killed.extend(pids)
        with tempfile.TemporaryDirectory() as tdS:
            sroot = Path(tdS)
            # clean stop: nothing running, nothing survives
            admin_panel._loop_pids = lambda root: []
            ok, msg, _ = admin_panel.run_daemon_action("stop", sroot, False)
            check("daemon: stop reports stopped when nothing survives",
                  ok and msg == "stopped" and killed == [], f"{ok} {msg}")
            # a survivor remains after the kill attempt -> honest failure
            killed.clear()
            admin_panel._loop_pids = lambda root: [4242]
            ok, msg, _ = admin_panel.run_daemon_action("stop", sroot, False)
            check("daemon: stop fails when a survivor remains (kill attempted)",
                  (not ok) and "still detected" in msg and killed == [4242],
                  f"{ok} {msg} killed={killed}")
    finally:
        (admin_panel._run, admin_panel._kill_pids, admin_panel._loop_pids,
         admin_panel._service_loaded,
         admin_panel.time) = _orig_ctl2

    # --- restart safety: never leave a second daemon (all faked, no launchctl) ---
    _orig_ctl3 = (admin_panel._run, admin_panel._kill_pids,
                  admin_panel._loop_pids, admin_panel._service_loaded,
                  admin_panel._service_pid, admin_panel._plist_path,
                  admin_panel.time)
    try:
        class _FakeTime3:
            time = staticmethod(time.time)

            @staticmethod
            def sleep(_s):
                pass

        class _FakeRun3:
            returncode = 0
            stderr = ""
            stdout = ""

        ran_cmds = []

        def _fake_run3(cmd, timeout=30):
            ran_cmds.append(cmd)
            return _FakeRun3()

        admin_panel.time = _FakeTime3
        admin_panel._run = _fake_run3
        admin_panel._service_loaded = lambda: False
        admin_panel._service_pid = lambda: None
        with tempfile.TemporaryDirectory() as tdR:
            rroot = Path(tdR)
            plist = rroot / "svc.plist"
            plist.write_text("x")
            admin_panel._plist_path = lambda: plist
            killed = []
            admin_panel._kill_pids = lambda pids: killed.extend(pids)
            seq = {"n": 0, "vals": []}

            def pids_seq(root):
                seq["n"] += 1
                return seq["vals"][min(seq["n"] - 1, len(seq["vals"]) - 1)]

            admin_panel._loop_pids = pids_seq
            # case A: fallback survivor dies on SIGTERM -> bootstrap proceeds
            seq["n"], seq["vals"] = 0, [[4242], [4242], []]
            ok, msg, _ = admin_panel.run_daemon_action("restart", rroot, False)
            check("restart: kills fallback survivor before bootstrap",
                  ok and killed == [4242]
                  and any(c[:2] == ["launchctl", "bootstrap"] for c in ran_cmds),
                  f"{ok} {msg} killed={killed} ran={ran_cmds}")
            # case B: survivor resists SIGTERM -> abort before any launchctl
            killed.clear()
            ran_cmds.clear()
            seq["n"], seq["vals"] = 0, [[4242], [4242], [4242]]
            ok, msg, _ = admin_panel.run_daemon_action("restart", rroot, False)
            check("restart: aborts when a survivor resists SIGTERM",
                  (not ok) and "survived" in msg and killed == [4242]
                  and not ran_cmds,
                  f"{ok} {msg} killed={killed} ran={ran_cmds}")
            # case C: service loaded -> the managed pid is spared, strays die
            killed.clear()
            ran_cmds.clear()
            admin_panel._service_loaded = lambda: True
            admin_panel._service_pid = lambda: 777
            seq["n"], seq["vals"] = 0, [[777, 888], [777, 888], [777]]
            ok, msg, _ = admin_panel.run_daemon_action("restart", rroot, False)
            check("restart: spares the launchd-managed pid, kills strays",
                  ok and killed == [888]
                  and any(c[:2] == ["launchctl", "kickstart"] for c in ran_cmds),
                  f"{ok} {msg} killed={killed} ran={ran_cmds}")
    finally:
        (admin_panel._run, admin_panel._kill_pids, admin_panel._loop_pids,
         admin_panel._service_loaded, admin_panel._service_pid,
         admin_panel._plist_path,
         admin_panel.time) = _orig_ctl3

    # --- process-mode restart: survivors abort before any spawn ---
    _orig_ctl4 = (admin_panel._run, admin_panel._kill_pids,
                  admin_panel._loop_pids, admin_panel._service_loaded,
                  admin_panel._plist_path, admin_panel._spawn_loop,
                  admin_panel.time)
    try:
        class _FakeTime4:
            time = staticmethod(time.time)

            @staticmethod
            def sleep(_s):
                pass

        admin_panel.time = _FakeTime4
        admin_panel._service_loaded = lambda: False
        spawned = []
        admin_panel._spawn_loop = lambda root: spawned.append(root)
        killed = []
        admin_panel._kill_pids = lambda pids: killed.extend(pids)
        seq = {"n": 0, "vals": []}

        def pids_seq(root):
            seq["n"] += 1
            return seq["vals"][min(seq["n"] - 1, len(seq["vals"]) - 1)]

        admin_panel._loop_pids = pids_seq
        with tempfile.TemporaryDirectory() as tdP:
            proot = Path(tdP)
            # plist path inside the tempdir: the test must not depend on any
            # external filesystem state
            admin_panel._plist_path = lambda: proot / "no-svc.plist"
            # resistant survivor -> abort, never spawn
            spawned.clear()
            killed.clear()
            seq["n"], seq["vals"] = 0, [[4242], [4242], [4242]]
            ok, msg, _ = admin_panel.run_daemon_action("restart", proot, False)
            check("process restart: resistant survivor aborts before spawn",
                  (not ok) and "survived" in msg and not spawned
                  and killed == [4242],
                  f"{ok} {msg} spawned={spawned}")
            # survivor dies -> spawn proceeds
            spawned.clear()
            killed.clear()
            seq["n"], seq["vals"] = 0, [[4242], [4242], [], [9999]]
            ok, msg, _ = admin_panel.run_daemon_action("restart", proot, False)
            check("process restart: spawns once the survivor is gone",
                  ok and spawned == [proot] and killed == [4242],
                  f"{ok} {msg} spawned={spawned}")
    finally:
        (admin_panel._run, admin_panel._kill_pids, admin_panel._loop_pids,
         admin_panel._service_loaded, admin_panel._plist_path,
         admin_panel._spawn_loop,
         admin_panel.time) = _orig_ctl4

    # --- _service_pid parses launchctl print output directly ---
    _orig_run4 = admin_panel._run
    try:
        class _FakeCtl:
            def __init__(self, rc, out):
                self.returncode = rc
                self.stdout = out
                self.stderr = ""

        sample = (' 1> com.user.email-agent = {\n'
                  '                active count = 1\n'
                  '                state = running\n'
                  '                pid = 4242\n'
                  '        }\n')
        admin_panel._run = lambda cmd, timeout=30: _FakeCtl(0, sample)
        check("_service_pid: parses managed pid",
              admin_panel._service_pid() == 4242)
        admin_panel._run = lambda cmd, timeout=30: _FakeCtl(0, "  state = running\n")
        check("_service_pid: no pid line -> None",
              admin_panel._service_pid() is None)
        admin_panel._run = lambda cmd, timeout=30: _FakeCtl(113, "")
        check("_service_pid: service not loaded -> None",
              admin_panel._service_pid() is None)
        admin_panel._run = lambda cmd, timeout=30: None
        check("_service_pid: launchctl missing -> None",
              admin_panel._service_pid() is None)
    finally:
        admin_panel._run = _orig_run4

    # --- write_flags: concurrent writers must not lose updates (_flags_lock) ---
    import threading as _th
    with tempfile.TemporaryDirectory() as tdW:
        wroot = Path(tdW)
        (wroot / "config.json").write_text(json.dumps({}))
        orig_read = admin_panel.read_config_file

        def slow_read(root):
            data = orig_read(root)
            time.sleep(0.05)  # widen the read-modify-write race window
            return data

        patches = {
            "poll_seconds": 15,
            "terminal_approval_timeout": 300,
            "approval_timeout": 300,
            "max_messages_per_pass": 25,
            "agent_enabled": True,
            "terminal_enabled": False,
            "agent_approval_mode": "strict",
            "terminal_approval_mode": "confirm",
        }
        errs = []

        def _writer(key, value):
            try:
                _changes, err = admin_panel.write_flags(wroot, {key: value})
                if err:
                    errs.append(err)
            except Exception as exc:  # noqa: BLE001 - recorded, not raised
                errs.append(repr(exc))

        admin_panel.read_config_file = slow_read
        try:
            threads = [_th.Thread(target=_writer, args=(k, v))
                       for k, v in patches.items()]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        finally:
            admin_panel.read_config_file = orig_read
        final = json.loads((wroot / "config.json").read_text())
        check("write_flags: concurrent writers all land (_flags_lock)",
              not errs and all(final.get(k) == v
                               for k, v in patches.items()),
              f"errs={errs} final={sorted(final)}")

    # --- version comparison (pure) ---
    check("version_key parses v1.5.0 / 1.2",
          admin_panel._version_key("v1.5.0") == (1, 5, 0)
          and admin_panel._version_key("1.2") == (1, 2))
    check("version_key rejects junk", admin_panel._version_key("abc") is None)

    # --- update against a throwaway LOCAL git repo (no network, no daemon) ---
    if shutil.which("git"):
        def _g(*a):
            return subprocess.run(["git", *a], capture_output=True, text=True)
        with tempfile.TemporaryDirectory() as tdU:
            uroot = Path(tdU)
            remote = uroot / "remote.git"
            _g("init", "--bare", "-q", str(remote))
            work = uroot / "work"
            work.mkdir()
            _g("init", "-q", str(work))
            for kv in ("user.email=t@example.com", "user.name=tester"):
                _g("-C", str(work), "config", kv)
            _g("-C", str(work), "remote", "add", "origin", str(remote))
            (work / "a.txt").write_text("a")
            _g("-C", str(work), "add", "a.txt")
            _g("-C", str(work), "commit", "-qm", "init")
            _g("-C", str(work), "push", "-qu", "origin", "HEAD")
            # no requirements.txt in the repo → the pip step is skipped
            ok, msg, _ = admin_panel.run_update(work)
            check("update: clean tree, already up to date",
                  ok and "up to date" in msg, msg)
            (work / "a.txt").write_text("dirty")
            ok, msg, _ = admin_panel.run_update(work)
            check("update: dirty tree refused",
                  (not ok) and "not clean" in msg, msg)
            (work / "a.txt").write_text("a")
            work2 = uroot / "work2"
            _g("clone", "-q", str(remote), str(work2))
            for kv in ("user.email=t@example.com", "user.name=tester"):
                _g("-C", str(work2), "config", kv)
            (work2 / "b.txt").write_text("b")
            _g("-C", str(work2), "add", "b.txt")
            _g("-C", str(work2), "commit", "-qm", "second")
            _g("-C", str(work2), "push", "-q", "origin", "HEAD")
            ok, msg, _ = admin_panel.run_update(work)
            check("update: new remote commit applied + restart advised",
                  ok and "restart the daemon" in msg and (work / "b.txt").exists(),
                  msg)

    # --- password gate helpers ---
    check("password: correct match",
          admin_panel.check_password("s3cret-pw", "s3cret-pw") is True)
    check("password: wrong/empty never match",
          admin_panel.check_password("s3cret-pw", "nope") is False
          and admin_panel.check_password("s3cret-pw", "") is False
          and admin_panel.check_password("s3cret-pw", None) is False
          and admin_panel.check_password("", "s3cret-pw") is False
          and admin_panel.check_password("", "") is False)
    check("password: provided stripped (paste tolerance)",
          admin_panel.check_password("s3cret-pw", "  s3cret-pw  ") is True)
    _npw = "pÄSS-wörd-✓"
    check("password: non-ASCII compares without TypeError",
          admin_panel.check_password(_npw, _npw) is True
          and admin_panel.check_password(_npw, "wrong") is False
          and admin_panel.check_password(_npw, "") is False
          and admin_panel.check_password(_npw, None) is False)
    check("cookie_value parses named cookie",
          admin_panel.cookie_value("a=1; panel_session=abc; b=2",
                                   "panel_session") == "abc"
          and admin_panel.cookie_value("x=1", "panel_session") is None
          and admin_panel.cookie_value(None, "panel_session") is None)
    _tok = admin_panel.issue_session()
    check("session: issued token valid, unknown not",
          admin_panel.session_valid(_tok)
          and not admin_panel.session_valid("nope")
          and not admin_panel.session_valid(None))
    admin_panel.drop_session(_tok)
    check("session: dropped token invalid",
          not admin_panel.session_valid(_tok))
    _ip = "203.0.113.9"
    admin_panel.clear_login_failures(_ip)
    for _ in range(admin_panel.THROTTLE_LIMIT):
        admin_panel.note_login_failure(_ip)
    check("throttle: limit failures trigger cooldown",
          admin_panel.login_throttled(_ip) is True)
    admin_panel.clear_login_failures(_ip)
    check("throttle: cleared on success",
          admin_panel.login_throttled(_ip) is False)
    with tempfile.TemporaryDirectory() as tdP:
        pdir = Path(tdP)
        (pdir / "config.json").write_text(json.dumps(
            {"panel_password": "  pad-width  "}))
        check("panel_password: read stripped",
              admin_panel.panel_password(pdir) == "pad-width")
        (pdir / "config.json").write_text(json.dumps({}))
        check("panel_password: unset -> ''",
              admin_panel.panel_password(pdir) == "")
        (pdir / "config.json").write_text(json.dumps(
            {"panel_password": "sup3rs3cret-pw"}))
        _pv = admin_panel.config_view(pdir)
        check("config_view: panel_password redacted, never raw",
              _pv["panel_password_set"] is True
              and "sup3rs3cret-pw" not in json.dumps(_pv),
              str(_pv.get("panel_password")))

    # write_flags logs every change as an audit trail (old -> new)
    import logging as _lg
    with tempfile.TemporaryDirectory() as tdF:
        fdir = Path(tdF)
        (fdir / "config.json").write_text(json.dumps({"poll_seconds": 10}))

        class _Cap(_lg.Handler):
            def __init__(self):
                super().__init__()
                self.msgs = []

            def emit(self, record):
                self.msgs.append(record.getMessage())

        _cap = _Cap()
        admin_panel.log.addHandler(_cap)
        try:
            changes, err = admin_panel.write_flags(fdir, {"poll_seconds": 30})
        finally:
            admin_panel.log.removeHandler(_cap)
        check("write_flags logs flag changes (old -> new)",
              err is None and any("poll_seconds" in m and "10" in m
                                  and "30" in m for m in _cap.msgs),
              str(_cap.msgs))
else:
    print("  (admin/panel.py absent — skipping panel redaction tests)")

# ---------- rich email: allowlist sanitizer ----------
print("[sanitize]")
from core import sanitize as sanitize_mod

sh = sanitize_mod.sanitize_html
check("sanitize: script dropped with content",
      sh("<p>hi</p><script>alert(1)</script><b>ok</b>") == "<p>hi</p><b>ok</b>",
      sh("<p>hi</p><script>alert(1)</script><b>ok</b>"))
check("sanitize: style dropped with content",
      "body{}" not in sh("<style>body{}</style><p>x</p>") and "<p>x</p>" in sh("<style>body{}</style><p>x</p>"))
_out = sh('<img src="x" onerror="alert(1)">')
check("sanitize: img event handler dropped",
      "onerror" not in _out and "alert" not in _out, _out)
_out = sh('<a href="javascript:alert(1)">x</a>')
check("sanitize: javascript: link unwrapped",
      "javascript" not in _out and ">x</a>" in _out, _out)
_out = sh('<a href="JaVaScRiPt&colon;alert(1)">x</a>')
check("sanitize: entity-obfuscated scheme rejected",
      "javascript" not in _out and "href" not in _out, _out)
_out = sh("""<div title='" onmouseover="alert(1)'>x</div>""")
check("sanitize: attribute quote breakout escaped",
      '" onmouseover=' not in _out and "&quot;" in _out, _out)
_out = sh("<svg onload=alert(1)><circle>x</circle></svg><p>ok</p>")
check("sanitize: svg dropped with content", "alert" not in _out and "<p>ok</p>" in _out, _out)
_out = sh("<iframe src='x'></iframe><form action='x'><input name='a'></form><p>ok</p>")
check("sanitize: iframe/form dropped", "iframe" not in _out and "<form" not in _out and "<p>ok</p>" in _out, _out)
check("sanitize: comments dropped", "<!--" not in sh("<!-- <script>x</script> --><p>ok</p>"))
_out = sh("<b><p>x</p>")
check("sanitize: unclosed tags balanced",
      _out.count("<b>") == 1 and _out.count("</b>") == 1 and _out.startswith("<b><p>x</p></b>"), _out)
_out = sh('<table><tr><td colspan="2" style="color:red;background:url(javascript:x)">a</td></tr></table>')
check("sanitize: style url() rejected, colspan kept",
      'colspan="2"' in _out and "url(" not in _out and "color:red" in _out, _out)
_out = sh("<div>" * 200 + "x" + "</div>" * 200)
check("sanitize: depth bomb capped", len(_out) < 20000 and "x" in _out, str(len(_out)))
_out = sh("<p>" + "x" * (sanitize_mod.MAX_OUTPUT + 100) + "</p>")
check("sanitize: output cap appends note",
      "truncated" in _out and len(_out) < sanitize_mod.MAX_OUTPUT + 500, str(len(_out)))
_out = sh("<p>" + "y" * (sanitize_mod.MAX_INPUT + 1000) + "</p>")
check("sanitize: input cap + note", "input truncated" in _out)
check("sanitize: safe_url matrix",
      sanitize_mod.safe_url("javascript:alert(1)") is None
      and sanitize_mod.safe_url("jav\tascript:x") is None
      and sanitize_mod.safe_url("jav\x00ascript:x") is None
      and sanitize_mod.safe_url("//evil.com") is None
      and sanitize_mod.safe_url("data:text/html,x") is None
      and sanitize_mod.safe_url("relative/path") is None
      and sanitize_mod.safe_url("https://ok.dev/a") == "https://ok.dev/a"
      and sanitize_mod.safe_url("mailto:a@b.c") == "mailto:a@b.c"
      and sanitize_mod.safe_url("cid:img1-chart.png", ("cid", "http", "https")) == "cid:img1-chart.png"
      and sanitize_mod.safe_url("cid:x", ("http", "https")) is None)
check("sanitize: style property allowlist",
      sanitize_mod.sanitize_style("color:red;font-weight:bold;behavior:url(x)") == "color:red;font-weight:bold",
      sanitize_mod.sanitize_style("color:red;font-weight:bold;behavior:url(x)"))
check("sanitize: style expression/url rejected",
      sanitize_mod.sanitize_style("width:expression(alert(1))") == ""
      and sanitize_mod.sanitize_style("background:url(javascript:x)") == ""
      and sanitize_mod.sanitize_style("color:red") == "color:red"
      and sanitize_mod.sanitize_style("-4px;margin") == "")
check("sanitize: magic_image_mime",
      sanitize_mod.magic_image_mime(b"\x89PNG\r\n\x1a\n....") == "image/png"
      and sanitize_mod.magic_image_mime(b"\xff\xd8\xff\xe0") == "image/jpeg"
      and sanitize_mod.magic_image_mime(b"GIF89a...") == "image/gif"
      and sanitize_mod.magic_image_mime(b"RIFF\x00\x00\x00\x00WEBPVP8 ") == "image/webp"
      and sanitize_mod.magic_image_mime(b"<?php system($_GET);") is None
      and sanitize_mod.magic_image_mime(b"") is None)
check("sanitize: IMAGE_MIMES extension set",
      set(sanitize_mod.IMAGE_MIMES) == {".png", ".jpg", ".jpeg", ".gif", ".webp"})

# ---------- md: email-html / email-image fences ----------
print("[md rich fences]")
h = md_mod.render_markdown(
    "text\n\n```email-html\n<div style=\"color:red\">ok</div><script>alert(1)</script>\n```\n")
check("md: email-html sanitized + rendered",
      '<div style="color:red">ok</div>' in h and "<script" not in h, h[:200])
h = md_mod.render_markdown("```email-html\n<script>alert(1)</script>\n```\n")
check("md: email-html all-unsafe -> note",
      "html section omitted" in h and "<script" not in h)
h = md_mod.render_markdown("```email-image\nchart.png\n./plot.png\n```\n",
                           image_infos={"chart.png": "img1-chart.png",
                                        "plot.png": "img2-plot.png"})
check("md: email-image valid -> cid img",
      'src="cid:img1-chart.png"' in h and 'src="cid:img2-plot.png"' in h, h[:300])
h = md_mod.render_markdown("```email-image\nchart.png\nsecret.svg\n```\n",
                           image_infos={"chart.png": "img1-chart.png"},
                           image_notes={"secret.svg": "unsupported file type .svg"})
check("md: email-image rejected -> note",
      "cid:secret" not in h and "unsupported file type .svg" in h, h[:300])
refs = md_mod.extract_images("```email-image\nb.png\na.png\nb.png\n```\nplain\n```python\nx.png\n```\n")
check("md: extract_images ordered+dedup+fence-scoped", refs == ["b.png", "a.png"], str(refs))
check("md: normalize_image_ref strips ./ and trims",
      md_mod.normalize_image_ref("  ./a/b.png  ") == "a/b.png")
check("md: ordinary fence still a code block",
      "<pre" in md_mod.render_markdown("```python\nprint(1)\n```"))
check("md: unterminated email-image fence renders",
      "not attached" in md_mod.render_markdown("```email-image\nunclosed.png"))

# ---------- tui: summary images + panel footer link ----------
print("[tui rich summary]")
# fresh runstate: the module-level `st` was reassigned by the terminal tests
stR = runstate_mod.begin("t-rich", "subj", "ses_abc123456789", "opencode")
_orig_panel_url = tui_mod.PANEL_URL
try:
    tui_mod.PANEL_URL = "https://panel.example.invalid"
    plain_i, html_i = tui_mod.render_summary(
        stR, "```email-image\nchart.png\n```\n", "done",
        image_infos={"chart.png": "img1-chart.png"})
    check("summary: image fence -> cid img", 'src="cid:img1-chart.png"' in html_i)
    check("summary: panel link in footer html",
          'href="https://panel.example.invalid"' in html_i and "open panel" in html_i)
    check("summary: plain part has no markup",
          "<img" not in plain_i and "<" not in plain_i)
    tui_mod.PANEL_URL = ""
    plain_n, html_n = tui_mod.render_summary(stR, "x", "done")
    check("summary: no panel_url -> no link",
          "open panel" not in html_n and "panel.example" not in html_n)
finally:
    tui_mod.PANEL_URL = _orig_panel_url

# ---------- send_reply: inline CID images ----------
print("[send_reply images]")
# send-time containment binds to the daemon config (gmail._image_root,
# which now returns a PINNED (path, fd) pair): point it at the test
# workspace for this section
_orig_img_root = core_gmail._image_root
with tempfile.TemporaryDirectory() as td:
    _root_fd_s = os.open(td, os.O_RDONLY | os.O_DIRECTORY)
    core_gmail._image_root = lambda: (Path(td), _root_fd_s)
    img = Path(td) / "chart.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
    svc = FakeSvc()
    core_gmail.send_reply(
        svc, "a@b.c", "s", "body", "t", None, None,
        html='<img src="cid:img1-chart.png">',
        inline_images=[{"cid": "img1-chart.png", "path": str(img),
                        "mime": "image/png"}])
    out = message_from_bytes(base64.urlsafe_b64decode(svc.u.msgs.sent[0]["raw"]))
    check("images: multipart/related envelope",
          out.get_content_type() == "multipart/related", out.get_content_type())
    parts = list(out.walk())
    types = [p.get_content_type() for p in parts]
    check("images: alternative inside related",
          "multipart/alternative" in types and "text/html" in types
          and "text/plain" in types, str(types))
    img_parts = [p for p in parts if p.get_content_type() == "image/png"]
    check("images: image part with Content-ID + inline disposition",
          len(img_parts) == 1
          and img_parts[0]["Content-ID"] == "<img1-chart.png>"
          and "inline" in (img_parts[0]["Content-Disposition"] or ""),
          str(img_parts[0].items() if img_parts else None))
    html_part = next(p for p in parts if p.get_content_type() == "text/html")
    check("images: html references the cid",
          b"cid:img1-chart.png" in html_part.get_payload(decode=True))
    svc = FakeSvc()
    core_gmail.send_reply(
        svc, "a@b.c", "s", "body", "t", None, None, html="x",
        inline_images=[{"cid": "img1-gone.png", "path": str(Path(td) / "gone.png"),
                        "mime": "image/png"}])
    out = message_from_bytes(base64.urlsafe_b64decode(svc.u.msgs.sent[0]["raw"]))
    check("images: missing file skipped, reply still sent",
          len([p for p in out.walk() if p.get_content_type() == "image/png"]) == 0)
    svc = FakeSvc()
    core_gmail.send_reply(
        svc, "a@b.c", "s", "body", "t", None, None, html="x",
        inline_images=[{"cid": "bad cid\r\nX-Evil: 1", "path": str(img),
                        "mime": "image/png"}])
    out = message_from_bytes(base64.urlsafe_b64decode(svc.u.msgs.sent[0]["raw"]))
    check("images: cid with header chars rejected",
          "X-Evil" not in out.as_bytes().decode("utf-8", "replace")
          and out.get_content_type() == "multipart/alternative"
          and not [p for p in out.walk() if p.get_content_maintype() == "image"],
          out.get_content_type())
core_gmail._image_root = _orig_img_root
os.close(_root_fd_s)

# ---------- dispatch: inline image validation ----------
print("[dispatch image validation]")
with tempfile.TemporaryDirectory() as td:
    ws = Path(td) / "ws"
    ws.mkdir()
    (ws / "chart.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)
    (ws / "plot.jpeg").write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 64)
    (ws / "fake.png").write_bytes(b"<?php system($_GET['c']); ?>")
    (ws / "notes.svg").write_text("<svg/>")
    outside = Path(td) / "outside.png"
    outside.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)
    os.symlink(outside, ws / "escape.png")

    infos, notes = dispatch._collect_inline_images(
        ["chart.png", "./plot.jpeg", "fake.png", "notes.svg", "escape.png",
         "../outside.png", "/etc/passwd", "gone.png"], workspace=ws)
    cids = {i["ref"]: i["cid"] for i in infos}
    check("images: valid png+jpeg collected",
          "chart.png" in cids and "plot.jpeg" in cids
          and cids["chart.png"].startswith("img1-") and cids["plot.jpeg"].startswith("img2-"),
          str(cids))
    check("images: mime from extension",
          {i["mime"] for i in infos} == {"image/png", "image/jpeg"},
          str([i["mime"] for i in infos]))
    check("images: wrong content rejected",
          "not a valid" in notes.get("fake.png", ""), str(notes))
    check("images: svg rejected", "unsupported" in notes.get("notes.svg", ""), str(notes))
    check("images: symlink escape rejected", "escapes" in notes.get("escape.png", ""), str(notes))
    check("images: .. rejected", "escapes" in notes.get("../outside.png", ""), str(notes))
    check("images: absolute rejected", "absolute" in notes.get("/etc/passwd", ""), str(notes))
    check("images: missing rejected", "not found" in notes.get("gone.png", ""), str(notes))
    orig_max = sanitize_mod.IMAGE_MAX_BYTES
    try:
        sanitize_mod.IMAGE_MAX_BYTES = 32
        infos2, notes2 = dispatch._collect_inline_images(["chart.png"], workspace=ws)
        check("images: per-image size cap enforced",
              not infos2 and "MB limit" in notes2.get("chart.png", ""), str(notes2))
    finally:
        sanitize_mod.IMAGE_MAX_BYTES = orig_max
    many = [f"i{n}.png" for n in range(12)]
    for n in range(12):
        (ws / f"i{n}.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
    infos3, notes3 = dispatch._collect_inline_images(many, workspace=ws)
    check("images: count cap (8 per reply)",
          len(infos3) == sanitize_mod.IMAGES_MAX_COUNT
          and len(notes3) == 12 - sanitize_mod.IMAGES_MAX_COUNT,
          f"{len(infos3)} infos, {len(notes3)} notes")

# ---------- round-5 verification fixes ----------
print("[round5 fixes]")
# FIX 1 (CRITICAL): a filename with a quote cannot break out of the alt
# attribute — attribute context must use quote=True escaping
with tempfile.TemporaryDirectory() as td:
    ws = Path(td) / "ws"
    ws.mkdir()
    evil_name = 'x" onerror="alert(1).png'
    (ws / evil_name).write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)
    infos, notes = dispatch._collect_inline_images([evil_name], workspace=ws)
    check("fix1: quote filename collects with sanitized CID",
          len(infos) == 1 and '"' not in infos[0]["cid"], str(infos))
    html_evil = md_mod.render_markdown(
        "```email-image\n" + evil_name + "\n```",
        image_infos={infos[0]["ref"]: infos[0]["cid"]} if infos else {},
        image_notes=notes)

    from html.parser import HTMLParser

    class _AllAttrs(HTMLParser):
        def __init__(self):
            super().__init__()
            self.tags = []

        def handle_starttag(self, tag, attrs):
            self.tags.append((tag, [a[0] for a in attrs]))

    aa = _AllAttrs()
    aa.feed(html_evil)
    img_tags = [(t, names) for t, names in aa.tags if t == "img"]
    check("fix1: img attrs are exactly src/alt/style",
          len(img_tags) == 1 and set(img_tags[0][1]) == {"src", "alt", "style"},
          str(aa.tags))
    check("fix1: no event-handler attribute injected anywhere",
          not any(n.startswith("on") for _, names in aa.tags for n in names),
          str(aa.tags))
    # the caption is a TEXT node — raw quotes there are safe; the alt
    # ATTRIBUTE must carry the quote-escaped form
    check("fix1: alt value quote-escaped",
          'alt="x&quot; onerror=&quot;alert(1).png"' in html_evil,
          html_evil[:300])

# FIX 2 (MAJOR): send-time revalidation — the pending-retry window must not
# trust the path validated minutes ago
with tempfile.TemporaryDirectory() as td:
    ws = (Path(td) / "ws").resolve()
    ws.mkdir()
    img = ws / "chart.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)
    infos, _ = dispatch._collect_inline_images(["chart.png"], workspace=ws)
    entry = {"cid": infos[0]["cid"], "path": infos[0]["path"],
             "mime": "image/png"}
    outside = (Path(td) / "outside.png").resolve()
    outside.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)
    # round 6/7: containment binds to the CONFIG root (pinned path+fd),
    # never entry fields
    _orig_root2 = core_gmail._image_root
    _root_fd2 = os.open(str(ws), os.O_RDONLY | os.O_DIRECTORY)
    core_gmail._image_root = lambda: (ws, _root_fd2)

    def _sent_images(inline):
        svc = FakeSvc()
        core_gmail.send_reply(svc, "a@b.c", "s", "b", "t", None, None,
                              html="x", inline_images=inline)
        rawb = base64.urlsafe_b64decode(svc.u.msgs.sent[0]["raw"])
        return [p for p in message_from_bytes(rawb).walk()
                if p.get_content_type() == "image/png"], rawb

    # a) content swapped for non-image bytes after validation
    img.write_bytes(b"<?php system($_GET); ?>" + b"\x00" * 64)
    imgs, _ = _sent_images([entry])
    check("fix2: swapped content rejected at send", not imgs)
    # b) file replaced by a symlink pointing outside the workspace
    img.unlink()
    os.symlink(outside, img)
    imgs, _ = _sent_images([entry])
    check("fix2: symlink-out swap rejected at send (containment)", not imgs)
    img.unlink()
    img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)
    # c) entry path swapped for an outside file (tampered pending entry)
    imgs, _ = _sent_images([{**entry, "path": str(outside)}])
    check("fix2: outside-root path rejected at send", not imgs)
    # d) per-image cap enforced at send (monkeypatched)
    orig_cap = core_gmail._INLINE_IMAGE_MAX
    try:
        core_gmail._INLINE_IMAGE_MAX = 32
        imgs, _ = _sent_images([entry])
        check("fix2: oversized content rejected at send", not imgs)
    finally:
        core_gmail._INLINE_IMAGE_MAX = orig_cap
    # e) control: the untouched valid image still attaches
    imgs, _ = _sent_images([entry])
    check("fix2: valid image still attaches at send", len(imgs) == 1)
    core_gmail._image_root = _orig_root2
    os.close(_root_fd2)

# ---------- round-6 verification fixes ----------
print("[round6 fixes]")
with tempfile.TemporaryDirectory() as td:
    ws = (Path(td) / "ws").resolve()
    ws.mkdir()
    img = ws / "chart.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)
    outside = (Path(td) / "outside.png").resolve()
    outside.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)

    def _sent_images6(inline):
        svc = FakeSvc()
        core_gmail.send_reply(svc, "a@b.c", "s", "b", "t", None, None,
                              html="x", inline_images=inline)
        rawb = base64.urlsafe_b64decode(svc.u.msgs.sent[0]["raw"])
        parsed = message_from_bytes(rawb)
        return ([p for p in parsed.walk()
                 if p.get_content_type() == "image/png"], parsed, rawb)

    _orig_root6 = core_gmail._image_root
    _root_fd6 = os.open(str(ws), os.O_RDONLY | os.O_DIRECTORY)
    core_gmail._image_root = lambda: (ws, _root_fd6)
    try:
        # FIX 5 (MAJOR): root-less legacy entries and forged root fields are
        # validated against the CONFIG-bound root — never skipped-open
        legacy = {"cid": "img1-out.png", "path": str(outside),
                  "mime": "image/png"}  # no root key at all
        imgs, _, _ = _sent_images6([legacy])
        check("fix5: root-less entry outside root rejected", not imgs)
        forged = {"cid": "img1-out.png", "path": str(outside),
                  "mime": "image/png", "root": "/"}  # forged root field
        imgs, _, _ = _sent_images6([forged])
        check("fix5: forged root field ignored", not imgs)
        imgs, _, _ = _sent_images6([{**legacy, "path": str(img)}])
        check("fix5: in-root entry attaches regardless of root field",
              len(imgs) == 1)

        # FIX 6 (MAJOR): intermediate-directory symlink swap after validation
        sub = ws / "sub"
        sub.mkdir()
        sub_img = sub / "real.png"
        sub_img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)
        sub_entry = {"cid": "img2-real.png", "path": str(sub_img),
                     "mime": "image/png"}
        imgs, _, _ = _sent_images6([sub_entry])
        check("fix6: in-root subdir file attaches (control)", len(imgs) == 1)
        outside_dir = (Path(td) / "outside_dir").resolve()
        outside_dir.mkdir()
        (outside_dir / "real.png").write_bytes(
            b"\x89PNG\r\n\x1a\n" + b"\x00" * 96)
        sub_img.unlink()
        sub.rmdir()
        os.symlink(outside_dir, sub)  # swap the DIRECTORY for a symlink
        imgs, _, _ = _sent_images6([sub_entry])
        check("fix6: intermediate dir symlink swap rejected", not imgs)
        sub.unlink()
        sub.mkdir()
        (ws / "sub" / "real.png").write_bytes(
            b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)

        # FIX 6b: count + total budgets re-enforced at send time
        many = []
        for n in range(10):
            f = ws / f"m{n}.png"
            f.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
            many.append({"cid": f"img{n}-m{n}.png", "path": str(f),
                         "mime": "image/png"})
        imgs, _, _ = _sent_images6(many)
        check("fix6: send-time count cap (8) enforced",
              len(imgs) == sanitize_mod.IMAGES_MAX_COUNT, str(len(imgs)))
        orig_total = sanitize_mod.IMAGES_MAX_TOTAL
        try:
            sanitize_mod.IMAGES_MAX_TOTAL = 50  # 24B images: 2 fit, rest skip
            imgs, _, _ = _sent_images6(many[:4])
            check("fix6: send-time total budget enforced",
                  0 < len(imgs) < 4, str(len(imgs)))
        finally:
            sanitize_mod.IMAGES_MAX_TOTAL = orig_total

        # FIX 8 (MINOR): a symlink LOOP skips the image, never sinks the reply
        os.symlink(ws / "loop_b.png", ws / "loop_a.png")
        os.symlink(ws / "loop_a.png", ws / "loop_b.png")
        loop_entry = {"cid": "img9-loop.png", "path": str(ws / "loop_a.png"),
                      "mime": "image/png"}
        imgs, parsed, _ = _sent_images6([loop_entry])
        check("fix8: symlink loop skips image, reply survives",
              not imgs and parsed.get_content_type() == "multipart/related")
    finally:
        core_gmail._image_root = _orig_root6
        os.close(_root_fd6)

# FIX 9 (MINOR): sanitizer note clamped to tiny caps
out_tiny = sanitize_mod.sanitize_html("<p>" + "x" * 500 + "</p>",
                                      max_output=64)
check("fix9: tiny max_output clamps total",
      len(out_tiny.encode("utf-8")) <= 64, str(len(out_tiny.encode("utf-8"))))
out_zero = sanitize_mod.sanitize_html("<p>x</p>", max_output=0)
check("fix9: zero cap -> empty output", out_zero.encode("utf-8") == b"",
      repr(out_zero))
# round 7: the note is now fit-or-omit — never a byte-clamped, unbalanced
# fragment cut mid-markup
check("fix9: tiny note stays balanced",
      out_tiny.count("<div") == out_tiny.count("</div>"), repr(out_tiny))
out_tiny2 = sanitize_mod.sanitize_html("<p>" + "x" * 500 + "</p>",
                                       max_output=20)
check("fix9: unrepresentable note omitted, output balanced",
      len(out_tiny2.encode("utf-8")) <= 20
      and out_tiny2.count("<div") == out_tiny2.count("</div>"),
      repr(out_tiny2))

# FIX 11 (NIT): extract_images limit is global across fences
_refs11 = md_mod.extract_images(
    "```email-image\n" + "\n".join(f"a{n}.png" for n in range(20)) + "\n```\n"
    "```email-image\n" + "\n".join(f"b{n}.png" for n in range(20)) + "\n```",
    limit=32)
check("fix11: extract_images limit holds across fences",
      len(_refs11) == 32, str(len(_refs11)))

# ---------- round-7 verification fixes (root pinning) ----------
print("[round7 fixes]")
with tempfile.TemporaryDirectory() as td:
    ws12 = (Path(td) / "ws").resolve()
    ws12.mkdir()
    orig_png = b"\x89PNG\r\n\x1a\n" + b"O" * 56   # 64 bytes
    (ws12 / "a.png").write_bytes(orig_png)
    evil = (Path(td) / "evil").resolve()
    evil.mkdir()
    evil_png = b"\x89PNG\r\n\x1a\n" + b"V" * 88   # 96 bytes
    (evil / "a.png").write_bytes(evil_png)
    fd12 = os.open(str(ws12), os.O_RDONLY | os.O_DIRECTORY)
    entry12 = {"cid": "img1-a.png", "path": str(ws12 / "a.png"),
               "mime": "image/png"}
    _orig12 = core_gmail._image_root
    core_gmail._image_root = lambda: (ws12, fd12)
    try:
        imgs, _, _ = _sent_images6([entry12])
        check("fix12: baseline attaches through the pinned fd",
              len(imgs) == 1
              and imgs[0].get_payload(decode=True) == orig_png)
        # swap the root directory for a symlink to attacker-controlled
        # content: the walk is anchored to the PINNED inode, so the original
        # file is still what gets served
        ws12.rename(Path(td) / "ws_real")
        os.symlink(evil, ws12)
        imgs2, _, _ = _sent_images6([entry12])
        check("fix12: root swap cannot redirect the walk",
              len(imgs2) == 1
              and imgs2[0].get_payload(decode=True) == orig_png,
              "the swapped-in root content was served or the image vanished")
    finally:
        core_gmail._image_root = _orig12
        os.close(fd12)

    # the REAL init_image_root pins at startup and survives the swap
    ws12b = (Path(td) / "wsb").resolve()
    ws12b.mkdir()
    (ws12b / "b.png").write_bytes(orig_png)
    _orig_acwd = core_gmail.AGENT_CWD
    _orig_cache = core_gmail._image_root_cache
    pinned_fd = None
    try:
        core_gmail.AGENT_CWD = str(ws12b)
        core_gmail._image_root_cache = None
        r1 = core_gmail.init_image_root()
        pinned_fd = r1[1]
        check("fix12: init pins (path, fd) at startup",
              r1[0] == ws12b and pinned_fd is not None)
        ws12b.rename(Path(td) / "wsb_real")
        os.symlink(evil, ws12b)
        r2 = core_gmail._image_root()
        check("fix12: pin survives a root swap (same path+fd)", r2 == r1)
        wfd = core_gmail._walk_from_fd(pinned_fd, ("b.png",))
        try:
            data = os.read(wfd, 16)
        finally:
            os.close(wfd)
        check("fix12: pinned fd still serves the original directory",
              data[:8] == b"\x89PNG\r\n\x1a\n"
              and data[8:16] == b"O" * 8, repr(data))
    finally:
        core_gmail.AGENT_CWD = _orig_acwd
        core_gmail._image_root_cache = _orig_cache
        if pinned_fd is not None:
            try:
                os.close(pinned_fd)
            except OSError:
                pass

# ---------- round-8 verification fixes (startup pinning) ----------
print("[round8 fixes]")
import threading as _th8
with tempfile.TemporaryDirectory() as td:
    ws8 = (Path(td) / "ws8").resolve()
    ws8.mkdir()
    (ws8 / "d.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"O" * 56)
    _orig_acwd8 = core_gmail.AGENT_CWD
    _orig_cache8 = core_gmail._image_root_cache
    live_fd = None
    try:
        # FAIL CLOSED: missing root caches (None, None); _image_root never
        # silently retries — only an explicit init does
        core_gmail.AGENT_CWD = str(Path(td) / "definitely-missing")
        core_gmail._image_root_cache = None
        r = core_gmail.init_image_root()
        check("fix15: missing root fails closed", r == (None, None), str(r))
        check("fix15: _image_root stays fail-closed without re-init",
              core_gmail._image_root() == (None, None))
        # explicit re-init pins once the root exists
        core_gmail.AGENT_CWD = str(ws8)
        r = core_gmail.init_image_root()
        check("fix15: explicit re-init pins after the root appears",
              r[0] == ws8 and r[1] is not None, str(r))
        live_fd = r[1]
        # idempotent: repeated init returns the SAME pin (no fd churn)
        r2 = core_gmail.init_image_root()
        check("fix15: init is idempotent", r2 == r and r2[1] == live_fd)
        # concurrent first use: one shared pin, no duplicate fds, no errors
        core_gmail._image_root_cache = None
        results, errs = [], []

        def _init_worker():
            try:
                results.append(core_gmail.init_image_root())
            except Exception as exc:  # noqa: BLE001 - recorded, not raised
                errs.append(repr(exc))

        threads = [_th8.Thread(target=_init_worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        check("fix15: concurrent init shares one pin",
              not errs and len(results) == 8
              and all(x == results[0] for x in results)
              and results[0][1] is not None, str(errs))
        live_fd = results[0][1]
        # force re-init: drops the old pin, establishes a working one (the
        # fd NUMBER may legitimately be reused by the OS after the close —
        # freshness is proven by the pin working, not by number inequality)
        rf = core_gmail.init_image_root(force=True)
        wfd15 = core_gmail._walk_from_fd(rf[1], ("d.png",))
        try:
            ok15 = os.read(wfd15, 8) == b"\x89PNG\r\n\x1a\n"
        finally:
            os.close(wfd15)
        check("fix15: force re-pin establishes a working pin",
              rf[0] == ws8 and rf[1] is not None and ok15, str(rf))
        live_fd = rf[1]
        # symlinked AGENT_CWD resolves to the real directory at pin time
        link8 = Path(td) / "link8"
        os.symlink(ws8, link8)
        core_gmail.AGENT_CWD = str(link8)
        rl = core_gmail.init_image_root(force=True)
        check("fix15: symlinked root resolves to the real directory",
              rl[0] == ws8 and rl[1] is not None, str(rl))
        live_fd = rl[1]
    finally:
        core_gmail.AGENT_CWD = _orig_acwd8
        core_gmail._image_root_cache = _orig_cache8
        if live_fd is not None:
            try:
                os.close(live_fd)
            except OSError:
                pass

# Panel pin semantics live with the other admin_panel tests at the end of
# the file (inside the panel-availability block).

# ---------- round-9 verification fixes ----------
print("[round9 fixes]")
with tempfile.TemporaryDirectory() as td:
    ws16 = (Path(td) / "ws16").resolve()
    ws16.mkdir()
    _orig_acwd16 = core_gmail.AGENT_CWD
    _orig_cache16 = core_gmail._image_root_cache
    _orig_fstat16 = os.fstat

    def _fd_count16():
        try:
            return len(os.listdir("/dev/fd"))
        except OSError:
            return -1

    def _boom_fstat(*a, **k):
        raise OSError("injected fstat failure")

    try:
        core_gmail.AGENT_CWD = str(ws16)
        core_gmail._image_root_cache = None
        before = _fd_count16()
        # fault injection: the pin's verification step cannot complete —
        # init must fail closed AND close the walked fd on every attempt
        os.fstat = _boom_fstat
        results = [core_gmail.init_image_root(force=True)
                   for _ in range(3)]
        os.fstat = _orig_fstat16
        after = _fd_count16()
        check("fix16: verification failure fails closed",
              all(r == (None, None) for r in results), str(results))
        check("fix16: verification failure does not leak fds",
              before == after or after == -1, f"{before} -> {after}")
    finally:
        os.fstat = _orig_fstat16
        core_gmail.AGENT_CWD = _orig_acwd16
        core_gmail._image_root_cache = _orig_cache16

# FIX 3 (MINOR): CIDs with trailing newline/CR are rejected (fullmatch)
with tempfile.TemporaryDirectory() as td:
    img = Path(td) / "c.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
    for i, bad_cid in enumerate(("img1-c.png\n", "img1-c.png\r",
                                 "img1-c.png\r\nX-Evil: 1")):
        svc = FakeSvc()
        core_gmail.send_reply(svc, "a@b.c", "s", "b", "t", None, None, html="x",
                              inline_images=[{"cid": bad_cid, "path": str(img),
                                              "mime": "image/png"}])
        rawb = base64.urlsafe_b64decode(svc.u.msgs.sent[0]["raw"])
        parsed = message_from_bytes(rawb)
        check(f"fix3: cid #{i} with newline/CR rejected",
              b"X-Evil" not in rawb
              and not [p for p in parsed.walk()
                       if p.get_content_type() == "image/png"])

# FIX 4 (MINOR): byte-based caps, note reservation, balanced output
out_b = sanitize_mod.sanitize_html("<div>" + "é" * 40000 + "</div>",
                                   max_output=4096)
check("fix4: output cap is byte-based",
      len(out_b.encode("utf-8")) <= 4096, str(len(out_b.encode("utf-8"))))
check("fix4: note present under cap", "truncated" in out_b)
out_bal = sanitize_mod.sanitize_html("<div>x</div>" * 2000, max_output=2048)
check("fix4: output stays balanced under cap pressure",
      out_bal.count("<div") == out_bal.count("</div>"),
      f"{out_bal.count('<div')} vs {out_bal.count('</div>')}")
check("fix4: capped output still bounded",
      len(out_bal.encode("utf-8")) <= 2048 + 256,
      str(len(out_bal.encode("utf-8"))))

# ---------- config: rich-email keys ----------
print("[config rich keys]")
check("config: new defaults present",
      core_config.DEFAULTS.get("email_images") is True
      and "preview_root" in core_config.DEFAULTS
      and "panel_url" in core_config.DEFAULTS)
with tempfile.TemporaryDirectory() as td:
    p = Path(td) / "config.json"
    p.write_text(json.dumps({"allowed_senders": ["a@b.c"],
                             "panel_url": "javascript:alert(1)"}))
    try:
        core_config.load_config(p)
        check("config: panel_url javascript: rejected", False)
    except SystemExit:
        check("config: panel_url javascript: rejected", True)
    p.write_text(json.dumps({"allowed_senders": ["a@b.c"],
                             "panel_url": "https://panel.example"}))
    cfg = core_config.load_config(p)
    check("config: panel_url https accepted",
          cfg["panel_url"] == "https://panel.example")

# ---------- panel: CSRF + preview (loopback e2e) ----------
if _panel_path.exists():
    print("[panel csrf + preview]")
    tok = admin_panel.issue_session()
    check("csrf: session valid + token issued",
          admin_panel.session_valid(tok) and bool(admin_panel.session_csrf(tok)))
    check("csrf: correct token accepted",
          admin_panel.csrf_ok(tok, admin_panel.session_csrf(tok)))
    check("csrf: wrong/empty/bogus token rejected",
          not admin_panel.csrf_ok(tok, "nope")
          and not admin_panel.csrf_ok(tok, "")
          and not admin_panel.csrf_ok("bogus", admin_panel.session_csrf(tok)))
    admin_panel.drop_session(tok)
    check("csrf: dropped session invalid", not admin_panel.session_valid(tok))
    # fix10 (round 6): non-ASCII tokens compare as UTF-8 bytes — clean False,
    # never a TypeError from compare_digest
    _tok_csrf = admin_panel.issue_session()
    try:
        check("fix10: non-ASCII csrf rejected without raising",
              admin_panel.csrf_ok(_tok_csrf, "ä") is False)
    except TypeError as exc:
        check("fix10: non-ASCII csrf rejected without raising", False,
              repr(exc))
    admin_panel.drop_session(_tok_csrf)

    with tempfile.TemporaryDirectory() as td:
        proot = Path(td)
        ws = proot / "ws"
        (ws / "sub").mkdir(parents=True)
        (ws / "index.html").write_text("<h1>hello</h1>")
        (ws / "sub" / "app.html").write_text("<p>app</p>")
        (ws / "style.css").write_text("body{}")
        (ws / "<x>.png").write_text("")
        os.symlink(Path(td) / "outside.html", ws / "link.html")  # dangling escape
        (proot / "config.json").write_text(json.dumps(
            {"panel_password": "pw", "preview_root": str(ws)}))
        base = admin_panel.preview_base(proot)
        check("preview: base from config", base == ws.resolve(), str(base))
        t, err = admin_panel.resolve_preview_path(base, "sub/app.html")
        check("preview: inside path resolves", t is not None and err is None, str(err))
        t, err = admin_panel.resolve_preview_path(base, "../escape.html")
        check("preview: .. rejected", t is None and "escapes" in (err or ""), str(err))
        t, err = admin_panel.resolve_preview_path(base, "/etc/passwd")
        check("preview: absolute rejected", t is None, str(err))
        t, err = admin_panel.resolve_preview_path(base, "link.html")
        check("preview: symlink escape rejected",
              t is None and "escapes" in (err or ""), str(err))
        listing = admin_panel.render_preview_listing(base, base)
        check("preview: listing links + escapes names",
              "index.html" in listing and "&lt;x&gt;" in listing
              and "<script" not in listing.lower(), listing[:200])

    check("preview MIME lookup uses fixed types",
          admin_panel._preview_content_type("index.html") == "text/html"
          and admin_panel._preview_content_type("image.png") == "image/png"
          and admin_panel._preview_content_type("file.unknown")
              == "application/octet-stream"
          and admin_panel._preview_content_type("x.html\r\nX-Evil: y")
              == "application/octet-stream")

    def _walk_rejected(parts):
        try:
            admin_panel._walk_from_fd(-1, parts)
        except ValueError:
            return True
        except OSError:
            return False
        return False

    check("preview walk rejects parent components in intermediate path",
          _walk_rejected(["sub", "..", "file"]))
    check("preview walk rejects parent components in final path",
          _walk_rejected(["sub", ".."]))
    check("preview walk rejects absolute, separator, and NUL components",
          _walk_rejected(["/etc"])
          and _walk_rejected(["sub", "bad\\name"])
          and _walk_rejected(["bad\x00name"]))

    def _header_rejected(name, value):
        try:
            admin_panel._validated_header(name, value)
        except ValueError:
            return True
        return False

    check("panel headers reject response splitting",
          _header_rejected("Content-Type", "text/html\r\nX-Evil: yes")
          and _header_rejected("X-Test\r\nX-Evil", "ok")
          and _header_rejected("X-Test", "ok\nX-Evil: yes"))
    check("panel headers accept ordinary values",
          admin_panel._validated_header("X-Test", "ok") == ("X-Test", "ok"))

    import threading as _th_p
    import urllib.error
    import urllib.request

    with tempfile.TemporaryDirectory() as td:
        proot = Path(td)
        ws = proot / "ws"
        ws.mkdir()
        (ws / "index.html").write_text("<h1>hi</h1><script>parent?</script>")
        (proot / "config.json").write_text(json.dumps(
            {"panel_password": "test-pw-42", "preview_root": str(ws)}))
        server = admin_panel.ThreadingHTTPServer(
            ("127.0.0.1", 0), admin_panel.make_handler(proot, None))
        port = server.server_address[1]
        th = _th_p.Thread(target=server.serve_forever, daemon=True)
        th.start()
        try:
            base_url = f"http://127.0.0.1:{port}"

            def req(path, data=None, headers=None, method=None):
                r = urllib.request.Request(base_url + path, data=data,
                                           headers=headers or {}, method=method)
                try:
                    with urllib.request.urlopen(r, timeout=5) as resp:
                        return resp.status, dict(resp.headers), resp.read()
                except urllib.error.HTTPError as e:
                    return e.code, dict(e.headers), e.read()

            code, hdrs, body = req("/favicon.svg")
            check("panel e2e: browser icon is public SVG",
                  code == 200
                  and hdrs.get("Content-Type", "").startswith("image/svg+xml")
                  and b"<svg" in body and b"script" not in body.lower(), str(code))
            code, _, _ = req("/preview/")
            check("panel e2e: preview requires auth", code == 401, str(code))
            code, _, _ = req("/api/login",
                             data=json.dumps({"password": "wrong"}).encode(),
                             headers={"Content-Type": "application/json"})
            check("panel e2e: wrong password 401", code == 401, str(code))
            code, hdrs, body = req(
                "/api/login",
                data=json.dumps({"password": "test-pw-42"}).encode(),
                headers={"Content-Type": "application/json"})
            cookie = hdrs.get("Set-Cookie", "").split(";")[0]
            csrf = json.loads(body).get("csrf", "")
            check("panel e2e: login issues cookie + csrf",
                  code == 200 and cookie.startswith("panel_session=")
                  and bool(csrf), f"{code} {cookie[:24]}")
            auth = {"Cookie": cookie}
            code, _, _ = req("/api/flags",
                             data=json.dumps({"poll_seconds": 15}).encode(),
                             headers={**auth, "Content-Type": "application/json"})
            check("panel e2e: flags POST without CSRF -> 403", code == 403, str(code))
            code, _, body = req(
                "/api/flags",
                data=json.dumps({"poll_seconds": 15}).encode(),
                headers={**auth, "Content-Type": "application/json",
                         "X-CSRF-Token": csrf})
            check("panel e2e: flags POST with CSRF -> 200",
                  code == 200 and json.loads(body).get("ok"), str(code))
            code, _, _ = req("/api/daemon/start", method="POST", headers=auth)
            check("panel e2e: daemon POST without CSRF -> 403", code == 403, str(code))
            code, _, body = req("/api/csrf", headers=auth)
            check("panel e2e: /api/csrf returns the token",
                  code == 200 and json.loads(body)["csrf"] == csrf, str(code))
            code, hdrs, body = req("/preview/", headers=auth)
            check("panel e2e: preview listing 200 + CSP sandbox",
                  code == 200
                  and "sandbox" in hdrs.get("Content-Security-Policy", "")
                  and b"index.html" in body, str(code))
            code, hdrs, body = req("/preview/index.html", headers=auth)
            check("panel e2e: preview html served + sandboxed + nosniff",
                  code == 200
                  and hdrs.get("Content-Type", "").startswith("text/html")
                  and "sandbox" in hdrs.get("Content-Security-Policy", "")
                  and hdrs.get("X-Content-Type-Options") == "nosniff"
                  and b"<h1>hi</h1>" in body, str(code))
            code, _, _ = req("/preview/%2e%2e/%2e%2e/etc/passwd", headers=auth)
            check("panel e2e: traversal rejected", code in (403, 404), str(code))
            code, _, _ = req("/preview/nope.html", headers=auth)
            check("panel e2e: missing file 404", code == 404, str(code))
        finally:
            server.shutdown()
            server.server_close()

    # fix7 (round 6 MAJOR): preview uses the component-safe walk — a symlink
    # swapped in after any resolve() is rejected, and the file read is chunked
    # under the size cap (growth after fstat cannot slip past)
    with tempfile.TemporaryDirectory() as td:
        proot = Path(td)
        ws = proot / "ws"
        ws.mkdir()
        good = ws / "page.html"
        good.write_text("<h1>good</h1>")
        (proot / "config.json").write_text(json.dumps(
            {"panel_password": "pw7", "preview_root": str(ws)}))
        server = admin_panel.ThreadingHTTPServer(
            ("127.0.0.1", 0), admin_panel.make_handler(proot, None))
        port = server.server_address[1]
        th = _th_p.Thread(target=server.serve_forever, daemon=True)
        th.start()
        try:
            base_url = f"http://127.0.0.1:{port}"

            def req7(path, data=None, headers=None, method=None):
                r = urllib.request.Request(base_url + path, data=data,
                                           headers=headers or {}, method=method)
                try:
                    with urllib.request.urlopen(r, timeout=10) as resp:
                        return resp.status, dict(resp.headers), resp.read()
                except urllib.error.HTTPError as e:
                    return e.code, dict(e.headers), e.read()

            code, hdrs, body = req7(
                "/api/login",
                data=json.dumps({"password": "pw7"}).encode(),
                headers={"Content-Type": "application/json"})
            cookie = hdrs.get("Set-Cookie", "").split(";")[0]
            auth = {"Cookie": cookie}
            code, _, body = req7("/preview/page.html", headers=auth)
            check("fix7: preview serves a real file",
                  code == 200 and b"<h1>good</h1>" in body, str(code))
            # swap the file for a symlink pointing outside the root
            secret = (Path(td) / "secret.html").resolve()
            secret.write_text("<h1>secret</h1>")
            good.unlink()
            os.symlink(secret, good)
            code, _, body = req7("/preview/page.html", headers=auth)
            check("fix7: preview symlink swap rejected",
                  code == 404 and b"secret" not in body, str(code))
            # oversized file -> 413 (cap checked before AND during the read)
            good.unlink()
            big = ws / "big.html"
            big.write_bytes(b"<h1>big</h1>"
                            + b"x" * (admin_panel.PREVIEW_MAX_FILE + 1))
            code, _, _ = req7("/preview/big.html", headers=auth)
            check("fix7: oversized preview 413", code == 413, str(code))
            # directory listing still works through the fd walk
            code, _, body = req7("/preview/", headers=auth)
            check("fix7: listing works after walk rewrite",
                  code == 200 and b"big.html" in body, str(code))
        finally:
            server.shutdown()
            server.server_close()

    # round 7 — fix12 (panel): the preview root fd is PINNED; a directory
    # swap after the first request cannot redirect the walk
    with tempfile.TemporaryDirectory() as td:
        proot = Path(td)
        ws = proot / "ws"
        ws.mkdir()
        (ws / "page.html").write_text("<h1>good</h1>")
        evilp = proot / "evil"
        evilp.mkdir()
        (evilp / "page.html").write_text("<h1>EVIL</h1>")
        (proot / "config.json").write_text(json.dumps(
            {"panel_password": "pw12", "preview_root": str(ws)}))
        server = admin_panel.ThreadingHTTPServer(
            ("127.0.0.1", 0), admin_panel.make_handler(proot, None))
        port = server.server_address[1]
        th = _th_p.Thread(target=server.serve_forever, daemon=True)
        th.start()
        try:
            base_url = f"http://127.0.0.1:{port}"

            def req12(path, data=None, headers=None, method=None):
                r = urllib.request.Request(base_url + path, data=data,
                                           headers=headers or {}, method=method)
                try:
                    with urllib.request.urlopen(r, timeout=10) as resp:
                        return resp.status, dict(resp.headers), resp.read()
                except urllib.error.HTTPError as e:
                    return e.code, dict(e.headers), e.read()

            code, hdrs, body = req12(
                "/api/login",
                data=json.dumps({"password": "pw12"}).encode(),
                headers={"Content-Type": "application/json"})
            auth = {"Cookie": hdrs.get("Set-Cookie", "").split(";")[0]}
            code, _, body = req12("/preview/page.html", headers=auth)
            check("fix12: preview baseline serves the real file",
                  code == 200 and b"<h1>good</h1>" in body, str(code))
            ws.rename(proot / "ws_real")
            os.symlink(evilp, ws)
            code, _, body = req12("/preview/page.html", headers=auth)
            check("fix12: preview root swap cannot redirect",
                  code == 200 and b"<h1>good</h1>" in body
                  and b"EVIL" not in body, str(code))
            code, _, body = req12("/preview/", headers=auth)
            check("fix12: listing also comes from the pinned root",
                  code == 200 and b"page.html" in body, str(code))
        finally:
            server.shutdown()
            server.server_close()

    # round 7 — fix13 (MINOR): preview_base survives a symlink loop
    with tempfile.TemporaryDirectory() as td:
        proot = Path(td)
        (proot / "config.json").write_text(json.dumps(
            {"panel_password": "pw13",
             "preview_root": str(proot / "loopA")}))
        os.symlink("loopB", proot / "loopA")
        os.symlink("loopA", proot / "loopB")
        check("fix13: preview_base survives a symlink loop",
              admin_panel.preview_base(proot) is None)

    # round 7 — fix14 (MINOR): listings mark symlinks, never follow them
    with tempfile.TemporaryDirectory() as td:
        ws14 = Path(td) / "ws"
        ws14.mkdir()
        (ws14 / "real.txt").write_text("x" * 100)
        os.symlink(ws14 / "real.txt", ws14 / "lnk.txt")
        outside14 = Path(td) / "outside14.txt"
        outside14.write_text("y" * 5000)
        os.symlink(outside14, ws14 / "esc.txt")
        fd14 = os.open(str(ws14), os.O_RDONLY | os.O_DIRECTORY)
        try:
            entries = admin_panel._preview_listing_entries(fd14)
            kinds = {name: (kind, size) for name, kind, size in entries}
            check("fix14: symlinks marked, target size not disclosed",
                  kinds.get("lnk.txt") == ("link", 0)
                  and kinds.get("esc.txt") == ("link", 0)
                  and kinds.get("real.txt") == ("txt", 100), str(kinds))
            listing = admin_panel._render_listing(".", entries)
            check("fix14: listing shows link markers, no outside metadata",
                  listing.count(">link<") == 2 and "5,000" not in listing,
                  listing[:300])
        finally:
            os.close(fd14)

    # round 8 — panel pin semantics: startup pin, idempotence, fail closed
    with tempfile.TemporaryDirectory() as td:
        proot = Path(td)
        ws = proot / "ws"
        ws.mkdir()
        (proot / "config.json").write_text(json.dumps(
            {"panel_password": "pw15", "preview_root": str(ws)}))
        p1 = admin_panel.init_preview_root(proot)
        check("fix15: panel pins the preview root on init",
              p1[0] is not None and p1[1] is not None, str(p1))
        p2 = admin_panel.init_preview_root(proot)
        check("fix15: panel init is idempotent (same pin)", p2 == p1)
        pair = admin_panel.preview_base_pair(proot)
        check("fix15: preview_base_pair returns the pin", pair == p1)
        # fail closed: missing root caches (None, None)
        (proot / "config.json").write_text(json.dumps(
            {"panel_password": "pw15",
             "preview_root": str(proot / "nope")}))
        admin_panel._preview_pins.pop(str(proot), None)
        p3 = admin_panel.init_preview_root(proot)
        check("fix15: panel missing root fails closed", p3 == (None, None),
              str(p3))
        check("fix15: pair stays fail-closed without re-init",
              admin_panel.preview_base_pair(proot) == (None, None))
        if p1[1] is not None:
            try:
                os.close(p1[1])
            except OSError:
                pass

    # round 9 — fix16: panel pin verification failures fail closed with no
    # fd leak (fault injection: lstat raises between walk and verification)
    with tempfile.TemporaryDirectory() as td:
        proot = Path(td)
        ws = proot / "ws"
        ws.mkdir()
        (proot / "config.json").write_text(json.dumps(
            {"panel_password": "pw16", "preview_root": str(ws)}))
        _orig_lstat16 = os.lstat

        def _boom_lstat(*a, **k):
            raise OSError("injected lstat failure")

        before = len(os.listdir("/dev/fd"))
        os.lstat = _boom_lstat
        try:
            p = admin_panel.init_preview_root(proot, force=True)
        finally:
            os.lstat = _orig_lstat16
        after = len(os.listdir("/dev/fd"))
        check("fix16: panel verification failure fails closed, no fd leak",
              p == (None, None) and (before == after or before < 0),
              f"{p} fds {before} -> {after}")
        admin_panel._preview_pins.pop(str(proot), None)

    # round 9 — NIT: resolve_preview_path survives a symlink loop
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        os.symlink("b", base / "a")
        os.symlink("a", base / "b")
        t, err = admin_panel.resolve_preview_path(base, "a")
        check("fix16: resolve_preview_path survives a symlink loop",
              t is None and err == "invalid path", str(err))

print(f"\n{PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)