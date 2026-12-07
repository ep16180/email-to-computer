#!/usr/bin/env python3
"""Daemon: poll the daemon mailbox, run qwen on inbound emails, reply in-thread.

Reads settings from config.json (see config.example.json).

Usage: python loop.py          (loop forever)
       python loop.py --once   (single poll pass, for testing)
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
import time
import uuid
from email import message_from_bytes
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.utils import formatdate, make_msgid, parseaddr
from pathlib import Path

from googleapiclient.discovery import build

from auth import get_credentials

HERE = Path(__file__).resolve().parent
SESSIONS_FILE = HERE / "sessions.json"
CONFIG_FILE = HERE / "config.json"
PROCESSED_LABEL = "QwenProcessed"

DEFAULTS = {
    "allowed_senders": [],       # required: addresses allowed to command the agent
    "from_address": None,        # optional; Gmail fills the authenticated sender if unset
    "poll_seconds": 10,
    "agent_cwd": "~/email-agent-workspace",
    "permission_mode": "bypass_permissions",
    "qwen_bin": "qwen",
    "qwen_timeout": 900,
    "max_messages_per_pass": 20,
    "model": None,               # optional qwen -m override
    "qwen_args": [],             # extra CLI args appended to every qwen call
    "log_file": None,            # optional additional log destination
}


def load_config():
    cfg = dict(DEFAULTS)
    if CONFIG_FILE.exists():
        try:
            user_cfg = json.loads(CONFIG_FILE.read_text())
        except json.JSONDecodeError as exc:
            raise SystemExit(f"config.json is not valid JSON: {exc}")
        for key in user_cfg:
            if key.startswith("_") or key in DEFAULTS:
                cfg[key] = user_cfg[key]
            else:
                print(f"warning: ignoring unknown config key {key!r}", file=sys.stderr)
    else:
        print("warning: no config.json found; using defaults "
              "(allowed_senders is empty — the agent will refuse to run)", file=sys.stderr)
    return cfg


CFG = load_config()
ALLOWED_SENDERS = {str(s).lower() for s in CFG["allowed_senders"] if "@" in str(s)}
FROM_ADDRESS = CFG.get("from_address")
POLL_SECONDS = int(CFG["poll_seconds"])
QWEN_BIN = shutil.which(str(CFG["qwen_bin"])) or str(CFG["qwen_bin"])
AGENT_CWD = os.path.expanduser(str(CFG["agent_cwd"]))
PERMISSION_MODE = str(CFG["permission_mode"])
QWEN_TIMEOUT = int(CFG["qwen_timeout"])
MAX_MESSAGES_PER_PASS = int(CFG["max_messages_per_pass"])

log = logging.getLogger("email-agent")


# ---------- sessions ----------

def load_sessions():
    if SESSIONS_FILE.exists():
        return json.loads(SESSIONS_FILE.read_text())
    return {}


def save_sessions(sessions):
    tmp = SESSIONS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(sessions, indent=2))
    tmp.replace(SESSIONS_FILE)


# ---------- gmail ----------

def make_service():
    return build("gmail", "v1", credentials=get_credentials(), cache_discovery=False)


def ensure_label(svc):
    labels = svc.users().labels().list(userId="me").execute().get("labels", [])
    for lbl in labels:
        # hyphenated label names are not searchable via the Gmail search API
        if lbl["name"] == "email-agent-processed":
            svc.users().labels().delete(userId="me", id=lbl["id"]).execute()
            log.info("removed obsolete hyphenated label")
    labels = svc.users().labels().list(userId="me").execute().get("labels", [])
    for lbl in labels:
        if lbl["name"] == PROCESSED_LABEL:
            return lbl["id"]
    created = svc.users().labels().create(userId="me", body={
        "name": PROCESSED_LABEL,
        "labelListVisibility": "labelShow",
        "messageListVisibility": "show",
    }).execute()
    log.info("created label %s", PROCESSED_LABEL)
    return created["id"]


def fetch_unprocessed(svc):
    # Gmail's from: search failed to match the full allowlisted address, so
    # pre-filter by domain; handle_message does the strict From check.
    # in:anywhere: default search excludes spam/trash, and Gmail spam-filters
    # first-time senders.
    clauses = [f"(from:{addr.split('@', 1)[1]} in:anywhere -label:{PROCESSED_LABEL})"
               for addr in sorted(ALLOWED_SENDERS)]
    query = " OR ".join(clauses)
    res = svc.users().messages().list(
        userId="me", q=query, maxResults=MAX_MESSAGES_PER_PASS
    ).execute()
    return res.get("messages", [])


def mark_processed(svc, msg_id, label_id):
    svc.users().messages().modify(
        userId="me", id=msg_id,
        body={"addLabelIds": [label_id], "removeLabelIds": ["UNREAD", "SPAM"]},
    ).execute()


def send_reply(svc, to_addr, subject, body, thread_id, in_reply_to, references):
    # folded headers from the original message may contain newlines, which
    # the email module rejects when re-setting them
    in_reply_to = " ".join((in_reply_to or "").split())
    references = " ".join((references or "").split())
    reply = EmailMessage()
    reply["To"] = to_addr
    if FROM_ADDRESS:
        reply["From"] = FROM_ADDRESS
    reply["Subject"] = subject if subject.lower().startswith("re:") else f"Re: {subject}"
    reply["Date"] = formatdate(localtime=True)
    reply["Message-ID"] = make_msgid()
    if in_reply_to:
        reply["In-Reply-To"] = in_reply_to
    refs = (references + " " + in_reply_to).strip() if in_reply_to else references
    if refs:
        reply["References"] = refs
    reply.set_content(body)
    raw = base64.urlsafe_b64encode(reply.as_bytes()).decode()
    svc.users().messages().send(
        userId="me", body={"raw": raw, "threadId": thread_id}
    ).execute()


# ---------- parsing ----------

def extract_body(msg):
    def decode_part(part):
        payload = part.get_payload(decode=True)
        charset = part.get_content_charset() or "utf-8"
        return payload.decode(charset, "replace")

    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain":
                disp = part.get("content-disposition", "")
                if "attachment" not in disp:
                    return decode_part(part)
        return ""
    if msg.get_content_type() == "text/plain":
        return decode_part(msg)
    return ""


ATTACHMENT_DIR = HERE / "attachments"
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024


def extract_attachments(msg):
    """Return [(filename, bytes)] for MIME parts carrying a filename or attachment disposition."""
    out = []
    if not msg.is_multipart():
        return out
    for part in msg.walk():
        filename = part.get_filename()
        disp = (part.get("content-disposition") or "").lower()
        if not filename and "attachment" not in disp:
            continue
        data = part.get_payload(decode=True)
        if not data:
            log.warning("attachment part %r had no inline data", filename)
            continue
        if filename:
            name = os.path.basename(str(make_header(decode_header(str(filename)))))
        else:
            name = f"attachment-{len(out)}"
        out.append((name, data))
    return out


QUOTED_BREAK = re.compile(r"^(On .+wrote:$|-{2,}\s*Original Message\s*-+$|>+ .*$)")


def strip_quoted(text):
    out = []
    for line in text.splitlines():
        if QUOTED_BREAK.match(line.strip()):
            break
        out.append(line)
    return "\n".join(out).strip()


# ---------- qwen ----------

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


def _tool_input_summary(inp):
    if not isinstance(inp, dict):
        return str(inp)[:120]
    for key in ("command", "file_path", "pattern", "url", "query", "prompt", "path"):
        if key in inp:
            return f"{key}={str(inp[key])[:150]!r}"
    return str(inp)[:150]


def _run_stream(args, prompt):
    """Run qwen with stream-json, logging actions live.

    Returns the final result text, or None if the process failed before
    producing a result event (caller falls back to json mode).
    Raises subprocess.TimeoutExpired on watchdog kill.
    """
    proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True)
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
                elif btype == "tool_use":
                    log.info("tool> %s %s", block.get("name"),
                             _tool_input_summary(block.get("input")))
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
        raise subprocess.TimeoutExpired(args, QWEN_TIMEOUT)
    if rc != 0:
        stderr_tail = (proc.stderr.read() or "")[-2000:]
        log.warning("qwen stream exited rc=%s: %s", rc, stderr_tail)
        return None
    return result_text


def run_qwen(prompt, session_id, resume, attachments=()):
    base = [QWEN_BIN, "-p", "--permission-mode", PERMISSION_MODE, "--cwd", AGENT_CWD]
    if CFG.get("model"):
        base += ["-m", str(CFG["model"])]
    base += [str(a) for a in CFG.get("qwen_args") or []]
    for path in attachments:
        base += ["--attachment", str(path)]
    sid_args = ["--resume", session_id] if resume else ["--session-id", session_id]

    try:
        text = _run_stream(base + ["--output-format", "stream-json"] + sid_args, prompt)
        if text is not None:
            return text
        log.warning("stream-json produced no result; falling back to json format")
    except subprocess.TimeoutExpired:
        raise

    args = base + ["--output-format", "json"] + sid_args
    proc = subprocess.run(args, input=prompt, capture_output=True, text=True,
                          timeout=QWEN_TIMEOUT)
    if proc.returncode != 0 and resume:
        log.warning("qwen --resume failed (rc=%s), starting fresh session", proc.returncode)
        return run_qwen(prompt, session_id, resume=False, attachments=attachments)
    if proc.returncode != 0:
        raise RuntimeError(f"qwen exited {proc.returncode}: {proc.stderr[-2000:]}")
    return parse_qwen_output(proc.stdout)


# ---------- per-message handling ----------

def handle_message(svc, ref, label_id, sessions):
    full = svc.users().messages().get(userId="me", id=ref["id"], format="raw").execute()
    msg = message_from_bytes(base64.urlsafe_b64decode(full["raw"]))

    sender_addr = parseaddr(msg.get("From", ""))[1].lower()
    if sender_addr not in ALLOWED_SENDERS:
        log.info("skipping message from non-allowlisted sender %r", sender_addr)
        mark_processed(svc, ref["id"], label_id)
        return

    subject = (msg.get("Subject") or "(no subject)").strip()
    body = strip_quoted(extract_body(msg))
    msg_id = msg.get("Message-ID", "")
    references = msg.get("References", "")
    thread_id = full["threadId"]
    log.info("handling %r from %s (thread %s)", subject, sender_addr, thread_id)

    if thread_id not in sessions:
        sessions[thread_id] = str(uuid.uuid4())
        save_sessions(sessions)
        resume = False
    else:
        resume = True
    session_id = sessions[thread_id]

    att_paths = []
    for name, data in extract_attachments(msg):
        if len(data) > MAX_ATTACHMENT_BYTES:
            log.warning("skipping oversized attachment %s (%d bytes)", name, len(data))
            continue
        ATTACHMENT_DIR.mkdir(exist_ok=True)
        path = ATTACHMENT_DIR / f"{thread_id[:8]}-{len(att_paths)}-{name}"
        path.write_bytes(data)
        att_paths.append(path)
        log.info("attachment saved: %s (%d bytes)", name, len(data))

    prompt = (f"Email request from {sender_addr}\n"
              f"Subject: {subject}\n\n{body or '(empty body)'}\n\n"
              "INSTRUCTION: Your entire response is delivered verbatim as the body of the "
              "email reply. Write only the reply text itself: no preamble, no narration of "
              "your process, tools, or analysis steps, no meta-commentary like 'I analyzed' "
              "or 'here is the email', no section separators. Be concise and direct.")
    if att_paths:
        prompt += (f"\n\nThe email included {len(att_paths)} attachment(s), provided "
                   "with this request — answer based on their actual content.")
    try:
        summary = run_qwen(prompt, session_id, resume, attachments=att_paths)
    except subprocess.TimeoutExpired:
        summary = f"[agent error] qwen timed out after {QWEN_TIMEOUT}s"
    except Exception as exc:
        log.exception("qwen run failed")
        summary = f"[agent error] {exc}"

    if not summary:
        summary = "[agent returned an empty response]"

    try:
        send_reply(svc, sender_addr, subject, summary, thread_id, msg_id, references)
        log.info("replied to thread %s", thread_id)
    except Exception:
        log.exception("failed to send reply")
        raise
    finally:
        for p in att_paths:
            p.unlink(missing_ok=True)
        mark_processed(svc, ref["id"], label_id)


# ---------- main loop ----------

def poll_once(svc, label_id, sessions):
    refs = fetch_unprocessed(svc)
    if not refs:
        log.debug("no unprocessed messages")
        return
    log.info("found %d unprocessed message(s)", len(refs))
    for ref in refs:
        try:
            handle_message(svc, ref, label_id, sessions)
        except Exception:
            log.exception("unhandled error processing message %s", ref.get("id"))


def main():
    handlers = [logging.StreamHandler(sys.stderr)]
    if CFG.get("log_file"):
        log_path = os.path.expanduser(str(CFG["log_file"]))
        os.makedirs(os.path.dirname(log_path) or ".", exist_ok=True)
        handlers.append(logging.FileHandler(log_path))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=handlers,
    )
    once = "--once" in sys.argv
    if not ALLOWED_SENDERS:
        raise SystemExit(
            "config.json: 'allowed_senders' is empty — refusing to run. "
            "Copy config.example.json to config.json and list the addresses "
            "allowed to command the agent (this is the security gate)."
        )
    sessions = load_sessions()
    svc = make_service()
    label_id = ensure_label(svc)
    log.info("email agent started: from=%s allowlist=%s cwd=%s poll=%ss",
             FROM_ADDRESS or "(authenticated user)", sorted(ALLOWED_SENDERS), AGENT_CWD, POLL_SECONDS)
    while True:
        try:
            poll_once(svc, label_id, sessions)
        except Exception:
            log.exception("poll pass failed; retrying")
            try:
                svc = make_service()
            except Exception:
                log.exception("re-auth failed")
        if once:
            break
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()