#!/usr/bin/env python3
"""Offline test suite for the email-agent system. No network, no mailbox.

Run from anywhere: .venv/bin/python tests/test_email_agent.py
"""
import base64
import json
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

from agents import qwen
from core import config as core_config
from core import gmail as core_gmail
from core import parse as core_parse
from core import sessions as core_sessions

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
check("defaults merged", core_config.CFG["poll_seconds"] == 10
      and "allowed_senders" in core_config.CFG)
check("allowlist lowercased", core_config.ALLOWED_SENDERS == {"ethpen077@fusdk12.net"},
      str(core_config.ALLOWED_SENDERS))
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
check("From from config", out["From"] == "ethan.yj.p2@gmail.com")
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
check("query has domain clause", "from:fusdk12.net" in q and "in:anywhere" in q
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
src_msg["From"] = "ethpen077@fusdk12.net"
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
    qwen.MAX_SEND_ATTEMPTS = 3

    svc3 = FakeSvc3()
    thread_sessions = {}

    # pass 1: agent runs, send fails -> reply cached, no label
    send_state["fail_until"] = 1  # first send call fails
    qwen.handle_message(svc3, {"id": "m1"}, LABELS, thread_sessions)
    check("send failure: reply cached", core_pending.load_pending().get("m1", {}).get("reply")
          == "RETRIED ANSWER")
    check("send failure: not marked", svc3.u.msgs.labeled == [], str(svc3.u.msgs.labeled))

    # pass 2: retry path sends cached reply without re-running the agent
    send_state["fail_until"] = -1  # sends succeed now
    qwen.handle_message(svc3, {"id": "m1"}, LABELS, thread_sessions)
    check("retry: agent not re-run", len(agent_calls) == 1, str(agent_calls))
    check("retry: reply delivered", len(send_state["sent"]) == 1)
    check("retry: marked processed", svc3.u.msgs.labeled == [("m1", "P")],
          str(svc3.u.msgs.labeled))
    check("retry: pending cleared", core_pending.load_pending() == {})

    # give-up path: every send fails; after MAX_SEND_ATTEMPTS the failed label lands
    svc3b = FakeSvc3()
    agent_calls.clear()
    send_state["fail_until"] = 10
    core_pending.save_pending({"m2": {"msg_id": "m2", "to": "ethpen077@fusdk12.net",
                                      "subject": "s", "reply": "cached", "thread_id": "t2",
                                      "in_reply_to": "", "references": "", "attempts": 2}})
    qwen.MAX_SEND_ATTEMPTS = 3  # attempts 3 >= 3 -> give up
    qwen.handle_message(svc3b, {"id": "m2"}, LABELS, {})
    check("give-up: failed label applied", svc3b.u.msgs.labeled == [("m2", "F")],
          str(svc3b.u.msgs.labeled))
    check("give-up: agent never ran", agent_calls == [])
    check("give-up: pending cleared", core_pending.load_pending() == {})

    core_pending.PENDING_FILE = orig_pending2
    core_sessions.SESSIONS_FILE = orig_sess_file
qwen.run_qwen = orig_run_qwen
core_gmail.send_reply = orig_send

# ---------- _tool_input_summary ----------
print("[_tool_input_summary]")
check("dict command", "command" in qwen._tool_input_summary({"command": "ls -la"}))
check("non-dict truncated", len(qwen._tool_input_summary("x" * 300, 120)) <= 120)

# ---------- build_prompt ----------
print("[build_prompt]")
p = qwen.build_prompt("a@b.c", "Subj", "do the thing", 0)
check("prompt has sender+subject+body", "a@b.c" in p and "Subj" in p and "do the thing" in p)
p2 = qwen.build_prompt("a@b.c", "s", "", 2)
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

print(f"\n{PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)