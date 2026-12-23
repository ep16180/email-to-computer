"""Backend-agnostic per-message dispatch.

Owns everything a message reply needs that is NOT agent-specific: sender
allowlist check, thread->session mapping, attachment extraction, prompt
building, pending-reply caching and in-thread delivery. The agent CLI itself
is a *backend module* passed in by loop.py (agents/qwen.py or agents/opencode.py).

A backend module exposes:
    name               str            — short backend name ("qwen", "opencode")
    timeout            int            — agent-run watchdog budget (seconds)
    supports_approvals bool           — True if the email approval gate applies
    new_session_id()   str            — fresh session identifier for the backend
    run_agent(prompt, session_id, resume, attachments=(), on_event=None, title=None) -> str
        title: suggested session title (the email subject), for backends whose
        CLI supports naming sessions; may be ignored
"""
import base64
import logging
import subprocess

from email import message_from_bytes
from email.utils import parseaddr

from agents.approvals import ApprovalsManager
from core import gmail, parse, pending, sessions
from core.config import (ALLOWED_SENDERS, APPROVAL_MODE, APPROVAL_TIMEOUT,
                         APPROVALS_DIR, ATTACHMENT_DIR, FAILED_LABEL,
                         MAX_SEND_ATTEMPTS, PROCESSED_LABEL, PROGRESS_UPDATES)

log = logging.getLogger("email-agent")

_tool_input_summary = parse.summarize_tool_input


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


def handle_message(svc, ref, labels, thread_sessions, backend):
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
        thread_sessions[thread_id] = backend.new_session_id()
        sessions.save_sessions(thread_sessions)
        resume = False
    else:
        resume = True
    session_id = thread_sessions[thread_id]

    att_paths = []
    try:
        for name, data in parse.extract_attachments(msg):
            if len(data) > parse.MAX_ATTACHMENT_BYTES:
                log.warning("skipping oversized attachment %s (%d bytes)", name, len(data))
                continue
            ATTACHMENT_DIR.mkdir(exist_ok=True)
            path = ATTACHMENT_DIR / f"{thread_id[:8]}-{len(att_paths)}-{name}"
            att_paths.append(path)  # before write: cleanup covers partial writes
            path.write_bytes(data)
            log.info("attachment saved: %s (%d bytes)", name, len(data))
    except Exception:
        # don't leave half-saved attachments behind when extraction fails
        for p in att_paths:
            p.unlink(missing_ok=True)
        raise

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
    if APPROVAL_MODE == "confirm" and backend.supports_approvals:
        manager = ApprovalsManager(
            svc, labels, sender_addr, subject, thread_id,
            msg_id_header, references, APPROVALS_DIR, APPROVAL_TIMEOUT)
        manager.start()
    try:
        summary = backend.run_agent(prompt, session_id, resume, attachments=att_paths,
                                    on_event=on_event,
                                    title=f"email: {' '.join(subject.split())}")
    except subprocess.TimeoutExpired:
        summary = f"[agent error] {backend.name} timed out after {backend.timeout}s"
    except Exception as exc:
        log.exception("%s run failed", backend.name)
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
