"""Qwen Code agent: prompt building, headless qwen runs, per-message handling.

Talks to the qwen CLI as a subprocess and uses core.* for all email I/O.
"""
import base64
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import uuid
from pathlib import Path

from email import message_from_bytes
from email.utils import parseaddr

from agents.approvals import ApprovalsManager
from core import gmail, parse, pending, sessions
from core.config import (ALLOWED_SENDERS, AGENT_CWD, APPROVAL_MODE,
                         APPROVAL_TIMEOUT, APPROVAL_TOOLS, APPROVALS_DIR,
                         ATTACHMENT_DIR, CFG, FAILED_LABEL,
                         MAX_SEND_ATTEMPTS, PERMISSION_MODE, PROCESSED_LABEL,
                         PROGRESS_UPDATES, QWEN_TIMEOUT, ROOT)

log = logging.getLogger("email-agent")

QWEN_BIN = shutil.which(str(CFG["qwen_bin"])) or str(CFG["qwen_bin"])
GATE_PATH = Path(__file__).resolve().parent / "approval_gate.py"
_tool_input_summary = parse.summarize_tool_input


# ---------- qwen subprocess ----------

def parse_qwen_output(stdout):
    try:
        data = json.loads(stdout)
        if isinstance(data, dict):
            for key in ("response", "result", "text"):
                if key in data:
                    return str(data[key])
        return stdout.strip()
    except (json.JSONDecodeError, ValueError):
        return stdout.strip()


def _run_stream(args, prompt, on_event=None):
    """Run a stream-json command, logging actions live (helper entrypoint)."""
    proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True)
    return _consume_stream(proc, prompt, on_event)


def _consume_stream(proc, prompt, on_event=None):
    """Consume a running stream-json process.

    Returns the final result text, or None if the process failed before
    producing a result event (caller falls back to json mode).
    Raises subprocess.TimeoutExpired on watchdog kill.
    """
    timed_out = threading.Event()

    def watchdog():
        if not timed_out.wait(QWEN_TIMEOUT):
            timed_out.set()
            proc.kill()

    threading.Thread(target=watchdog, daemon=True).start()
    proc.stdin.write(prompt)
    proc.stdin.close()

    result_text = None
    for line in proc.stdout:
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        etype = ev.get("type")
        if etype == "assistant":
            for block in (ev.get("message") or {}).get("content", []):
                btype = block.get("type")
                if btype == "text" and (block.get("text") or "").strip():
                    log.info("agent> %s", block["text"].strip()[:300])
                    _emit(on_event, "text", block["text"].strip())
                elif btype == "tool_use":
                    log.info("tool> %s %s", block.get("name"),
                             _tool_input_summary(block.get("input")))
                    _emit(on_event, "tool",
                          {"name": block.get("name"), "input": block.get("input")})
        elif etype == "user":
            for block in (ev.get("message") or {}).get("content", []):
                if block.get("type") == "tool_result":
                    content = block.get("content")
                    text = content if isinstance(content, str) else json.dumps(content)
                    log.info("done< %s", str(text)[:200])
        elif etype == "result":
            result_text = ev.get("result") or ev.get("response")

    rc = proc.wait()
    if timed_out.is_set():
        raise subprocess.TimeoutExpired(proc.args, QWEN_TIMEOUT)
    if rc != 0:
        stderr_tail = (proc.stderr.read() or "")[-2000:]
        log.warning("qwen stream exited rc=%s: %s", rc, stderr_tail)
        return None
    return result_text


def _emit(on_event, kind, payload):
    if on_event is None:
        return
    try:
        on_event(kind, payload)
    except Exception:
        log.exception("progress callback failed")


def write_approval_settings():
    """Materialize the PreToolUse hook config; returns the --settings path.

    The hook runs approval_gate.py in exec form; its own wait budget is
    APPROVAL_TIMEOUT, and the hook-handler timeout gets +60s headroom so the
    CLI never kills the gate before it can report a denial.
    """
    matcher = "|".join(re.escape(t) for t in APPROVAL_TOOLS)
    settings = {"hooks": {"PreToolUse": [{
        "matcher": matcher,
        "hooks": [{
            "type": "command",
            "command": sys.executable,
            "args": [str(GATE_PATH)],
            "timeout": APPROVAL_TIMEOUT + 60,
            "name": "email-approval-gate",
        }],
    }]}}
    # NOT in APPROVALS_DIR: the approvals manager globs that dir for request
    # files and would treat this config as a bogus approval request
    path = ROOT / "approval_settings.json"
    path.write_text(json.dumps(settings))
    return path


def _approval_env():
    return {**os.environ,
            "EMAIL_AGENT_APPROVALS_DIR": str(APPROVALS_DIR),
            "EMAIL_AGENT_APPROVAL_TIMEOUT": str(APPROVAL_TIMEOUT)}


def run_qwen(prompt, session_id, resume, attachments=(), on_event=None):
    base = [QWEN_BIN, "-p", "--permission-mode", PERMISSION_MODE, "--cwd", AGENT_CWD]
    if CFG.get("model"):
        base += ["-m", str(CFG["model"])]
    base += [str(a) for a in CFG.get("qwen_args") or []]
    for path in attachments:
        base += ["--attachment", str(path)]
    sid_args = ["--resume", session_id] if resume else ["--session-id", session_id]
    env = None
    if APPROVAL_MODE == "confirm":
        base += ["--settings", str(write_approval_settings())]
        env = _approval_env()

    try:
        proc = subprocess.Popen(
            base + ["--output-format", "stream-json"] + sid_args,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, env=env)
        text = _consume_stream(proc, prompt, on_event)
        if text is not None:
            return text
        log.warning("stream-json produced no result; falling back to json format")
    except subprocess.TimeoutExpired:
        raise

    args = base + ["--output-format", "json"] + sid_args
    proc = subprocess.run(args, input=prompt, capture_output=True, text=True,
                          timeout=QWEN_TIMEOUT, env=env)
    if proc.returncode != 0 and resume:
        log.warning("qwen --resume failed (rc=%s), starting fresh session", proc.returncode)
        return run_qwen(prompt, session_id, resume=False, attachments=attachments)
    if proc.returncode != 0:
        raise RuntimeError(f"qwen exited {proc.returncode}: {proc.stderr[-2000:]}")
    return parse_qwen_output(proc.stdout)


# ---------- per-message handling ----------

def build_prompt(sender_addr, subject, body, attachment_count):
    prompt = (f"Email request from {sender_addr}\n"
              f"Subject: {subject}\n\n{body or '(empty body)'}\n\n"
              "INSTRUCTION: Your entire response is delivered verbatim as the body of the "
              "email reply. Write only the reply text itself: no preamble, no narration of "
              "your process, tools, or analysis steps, no meta-commentary like 'I analyzed' "
              "or 'here is the email', no section separators. Be concise and direct.")
    if attachment_count:
        prompt += (f"\n\nThe email included {attachment_count} attachment(s), provided "
                   "with this request — answer based on their actual content.")
    return prompt


def _send_cached_reply(svc, entry):
    try:
        gmail.send_reply(svc, entry["to"], entry["subject"], entry["reply"],
                         entry["thread_id"], entry["in_reply_to"], entry["references"])
        return True
    except Exception:
        log.exception("failed to send reply for message %s", entry["msg_id"])
        return False


def handle_message(svc, ref, labels, thread_sessions):
    """labels: {label_name: label_id} from gmail.ensure_labels().

    Send failures never lose the reply: it is persisted in the pending store
    before the first attempt and retried on later passes (without re-running
    the agent). After MAX_SEND_ATTEMPTS failures the message gets FAILED_LABEL
    and is excluded from polling until an operator clears the label.
    """
    msg_id = ref["id"]
    pending_store = pending.load_pending()

    if msg_id in pending_store:
        entry = pending_store[msg_id]
        if _send_cached_reply(svc, entry):
            log.info("replied to thread %s (retry)", entry["thread_id"])
            pending.delete_pending(msg_id)
            gmail.mark_message(svc, msg_id, labels[PROCESSED_LABEL])
            return
        entry["attempts"] += 1
        pending.save_pending(pending_store)
        if entry["attempts"] >= MAX_SEND_ATTEMPTS:
            log.error("giving up on reply for message %s after %d attempts; "
                      "labeling %s (remove the label to retry manually)",
                      msg_id, entry["attempts"], FAILED_LABEL)
            gmail.mark_message(svc, msg_id, labels[FAILED_LABEL])
            pending.delete_pending(msg_id)
        else:
            log.warning("reply cached; will retry send (%d/%d attempts used)",
                        entry["attempts"], MAX_SEND_ATTEMPTS)
        return

    full = svc.users().messages().get(userId="me", id=msg_id, format="raw").execute()
    msg = message_from_bytes(base64.urlsafe_b64decode(full["raw"]))

    sender_addr = parseaddr(msg.get("From", ""))[1].lower()
    if sender_addr not in ALLOWED_SENDERS:
        log.info("skipping message from non-allowlisted sender %r", sender_addr)
        gmail.mark_message(svc, msg_id, labels[PROCESSED_LABEL])
        return

    subject = (msg.get("Subject") or "(no subject)").strip()
    body = parse.strip_quoted(parse.extract_body(msg))
    msg_id_header = msg.get("Message-ID", "")
    references = msg.get("References", "")
    thread_id = full["threadId"]
    log.info("handling %r from %s (thread %s)", subject, sender_addr, thread_id)

    if thread_id not in thread_sessions:
        thread_sessions[thread_id] = str(uuid.uuid4())
        sessions.save_sessions(thread_sessions)
        resume = False
    else:
        resume = True
    session_id = thread_sessions[thread_id]

    att_paths = []
    for name, data in parse.extract_attachments(msg):
        if len(data) > parse.MAX_ATTACHMENT_BYTES:
            log.warning("skipping oversized attachment %s (%d bytes)", name, len(data))
            continue
        ATTACHMENT_DIR.mkdir(exist_ok=True)
        path = ATTACHMENT_DIR / f"{thread_id[:8]}-{len(att_paths)}-{name}"
        path.write_bytes(data)
        att_paths.append(path)
        log.info("attachment saved: %s (%d bytes)", name, len(data))

    prompt = build_prompt(sender_addr, subject, body, len(att_paths))

    on_event = None
    if PROGRESS_UPDATES in ("tools", "all"):
        def on_event(kind, payload):
            if kind == "tool":
                text = (f"[progress] {payload['name']}: "
                        f"{_tool_input_summary(payload['input'], 400)}")
            else:
                if PROGRESS_UPDATES != "all":
                    return
                text = "[update] " + str(payload)[:500]
            gmail.send_reply(svc, sender_addr, subject, text, thread_id,
                             msg_id_header, references)

    manager = None
    if APPROVAL_MODE == "confirm":
        manager = ApprovalsManager(
            svc, labels, sender_addr, subject, thread_id,
            msg_id_header, references, APPROVALS_DIR, APPROVAL_TIMEOUT)
        manager.start()
    try:
        summary = run_qwen(prompt, session_id, resume, attachments=att_paths,
                           on_event=on_event)
    except subprocess.TimeoutExpired:
        summary = f"[agent error] qwen timed out after {QWEN_TIMEOUT}s"
    except Exception as exc:
        log.exception("qwen run failed")
        summary = f"[agent error] {exc}"
    finally:
        if manager:
            manager.stop()
            manager.cleanup()

    if not summary:
        summary = "[agent returned an empty response]"

    for p in att_paths:
        p.unlink(missing_ok=True)

    entry = {"msg_id": msg_id, "to": sender_addr, "subject": subject,
             "reply": summary, "thread_id": thread_id,
             "in_reply_to": msg_id_header, "references": references,
             "attempts": 1}
    pending_store[msg_id] = entry
    pending.save_pending(pending_store)

    if _send_cached_reply(svc, entry):
        log.info("replied to thread %s", thread_id)
        pending.delete_pending(msg_id)
        gmail.mark_message(svc, msg_id, labels[PROCESSED_LABEL])
    else:
        log.warning("reply cached; will retry send (%d/%d attempts used)",
                    entry["attempts"], MAX_SEND_ATTEMPTS)