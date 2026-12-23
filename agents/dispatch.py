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
    run_agent(prompt, session_id, resume, attachments=(), on_event=None, title=None,
              stop_event=None, session_out=None) -> str
        title: suggested session title (the email subject), for backends whose
        CLI supports naming sessions; may be ignored
        stop_event: threading.Event; when set the backend should wind the run
        down and return "" (opencode terminates its child; qwen ignores it —
        its approval gate turns /stop into a denial)
        session_out: dict; the backend records the session id it ACTUALLY used
        (a fresh-session fallback differs from the one passed in). dispatch
        persists a changed id so later emails resume the live session.
    Optional session-management API (opencode only):
    list_sessions(limit) -> [{id, title, updated, directory}]
    delete_session(session_id) -> None   (raises on failure)
    list_agents() -> [{id, name, description, mode, hidden}]
    list_models() -> ["provider/model", ...]
    default_agent / resolve_default_agent() -> str | None  (optional)
    default_model / resolve_default_model() -> str | None  (optional)
    Per-thread overrides: the thread_sessions entry may carry "agent" and
    "model" fields; dispatch passes them as agent=/model= keyword arguments
    (backends without them accept and ignore the keyword).

Event kinds passed to on_event: "text" (str), "tool" ({name, input}),
"tool_result" ({name, output, exit, status}), "step" ({tokens, cost, reason}),
"error" (str).
"""
import base64
import logging
import subprocess

from email import message_from_bytes
from email.utils import parseaddr

from agents import commands, progress, tui, ui
from agents.approvals import ApprovalsManager
from core import gmail, parse, pending, runstate, sessions, version
from core.config import (ALLOWED_SENDERS, APPROVAL_MODE, APPROVAL_TIMEOUT,
                         APPROVALS_DIR, ATTACHMENT_DIR, FAILED_LABEL,
                         MAX_SEND_ATTEMPTS, PROCESSED_LABEL, PROGRESS_UPDATES,
                         PROGRESS_BATCH_EVENTS, PROGRESS_FLUSH_SECONDS,
                         SIGNATURE_SUFFIX, STATUS_LABELS)

log = logging.getLogger("email-agent")

_tool_input_summary = parse.summarize_tool_input


def _format_live_event(kind, payload):
    """Legacy one-email-per-event format (progress_updates: live)."""
    if kind == "tool":
        return f"[progress] {payload.get('name', 'tool')}: " \
               f"{_tool_input_summary(payload.get('input'), 400)}"
    if kind == "tool_result":
        out = " ".join(str(payload.get("output") or "").split())[:300]
        return f"[done] {payload.get('name', 'tool')}: {out}"
    if kind == "error":
        return f"[error] {str(payload)[:400]}"
    if PROGRESS_UPDATES != "all":
        return None
    if kind == "text":
        return "[update] " + " ".join(str(payload).split())[:500]
    return None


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
                         entry["thread_id"], entry["in_reply_to"],
                         entry["references"], html=entry.get("html"))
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
            gmail.mark_message(svc, msg_id, labels[PROCESSED_LABEL])
            pending.delete_pending(msg_id)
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

    # Reply commands (/status, /sessions, ...) are answered locally. A
    # leading /command line CHAINS with the text below it: every command line
    # is answered in order, and a non-command remainder falls through to the
    # agent flow below. Session mapping happens after the commands, so e.g.
    # "/resume 3" + a question runs the question in session 3.
    cmd, cmd_args = parse.extract_command(body)
    if cmd:
        ctx = commands.CommandContext(svc, sender_addr, subject, thread_id,
                                      msg_id, msg_id_header, references,
                                      labels, thread_sessions, backend)
        while cmd:
            commands.respond(cmd, cmd_args, ctx)
            body = parse.command_remainder(body)
            # a mail-client footer below the request is noise for chained
            # commands (config: signature_suffix + the RFC 3676 '--' rule);
            # regular messages keep their footer
            body = parse.strip_request_boilerplate(body, SIGNATURE_SUFFIX)
            cmd, cmd_args = parse.extract_command(body)
        if not body.strip() and ctx.implicit_request:
            # "/resume 3 -s" sugar: no explicit request in the email — run
            # the implicit one the command asked for
            body = ctx.implicit_request
        if not body.strip():
            # pure command: answered, nothing left for the agent
            gmail.mark_message(svc, msg_id, labels[PROCESSED_LABEL])
            return
        # remainder becomes the request; fall through to the agent flow

    if thread_id not in thread_sessions:
        thread_sessions[thread_id] = sessions.new_entry(backend.new_session_id(),
                                                        subject)
        sessions.save_sessions(thread_sessions)
        resume = False
    else:
        resume = True
    session_id = sessions.session_info(thread_sessions[thread_id])["session_id"]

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

    # run state powers /status, /tail and the TUI digests; the Agent/Active
    # label shows the thread as "running" on the Gmail label board
    state = runstate.begin(thread_id, subject, session_id, backend.name)
    ui.apply_status(svc, labels, msg_id, "active",
                    remove=[STATUS_LABELS["done"], STATUS_LABELS["error"],
                            STATUS_LABELS["waiting"]])

    reporter = None
    if PROGRESS_UPDATES in ("tools", "all"):
        reporter = progress.ProgressDigest(
            svc, sender_addr, subject, thread_id, msg_id_header, references,
            state, mode=PROGRESS_UPDATES,
            batch_events=PROGRESS_BATCH_EVENTS, flush_seconds=PROGRESS_FLUSH_SECONDS)
        reporter.start()

    on_event = None
    if PROGRESS_UPDATES != "off":
        def on_event(kind, payload):
            runstate.record(state, kind, payload)
            if reporter is not None:
                reporter.on_event(kind, payload)
            else:  # "live": legacy one-email-per-event
                text = _format_live_event(kind, payload)
                if text:
                    gmail.send_reply(svc, sender_addr, subject, text, thread_id,
                                     msg_id_header, references)

    manager = None
    if APPROVAL_MODE == "confirm" and backend.supports_approvals:
        manager = ApprovalsManager(
            svc, labels, sender_addr, subject, thread_id,
            msg_id_header, references, APPROVALS_DIR, APPROVAL_TIMEOUT,
            msg_id=msg_id)
        manager.start()
    session_out = {}
    pref_info = sessions.session_info(thread_sessions.get(thread_id))
    run_kwargs = {}
    if pref_info.get("agent"):
        run_kwargs["agent"] = pref_info["agent"]
    if pref_info.get("model"):
        run_kwargs["model"] = pref_info["model"]
    try:
        summary = backend.run_agent(prompt, session_id, resume, attachments=att_paths,
                                    on_event=on_event,
                                    title=f"email: {' '.join(subject.split())}",
                                    stop_event=state.stop_requested,
                                    session_out=session_out, **run_kwargs)
        status = "done"
    except subprocess.TimeoutExpired:
        summary = f"[agent error] {backend.name} timed out after {backend.timeout}s"
        status = "timeout"
    except Exception as exc:
        log.exception("%s run failed", backend.name)
        summary = f"[agent error] {exc}"
        status = "error"
    finally:
        if manager:
            manager.stop()
            manager.cleanup()
        if reporter:
            reporter.close()   # final digest flush before the summary reply
            reporter.stop()

    if state.stop_requested.is_set() and status == "done" and not summary:
        summary = "[agent stopped by user request]"
        status = "stopped"
    runstate.finish(thread_id, status)
    # a backend fallback to a fresh session (e.g. an expired opencode id) is
    # persisted, so the next email resumes the live session instead of
    # burning a failed run on every message
    used_sid = session_out.get("session_id")
    if used_sid and used_sid != session_id:
        info = sessions.session_info(thread_sessions.get(thread_id))
        info["session_id"] = str(used_sid)
        thread_sessions[thread_id] = info
        sessions.save_sessions(thread_sessions)
        log.info("thread %s session repaired: %s -> %s", thread_id,
                 session_id, used_sid)
    sessions.set_status(thread_sessions, thread_id, status)
    # a finished run clears both badges (Waiting can be left stuck by a gate
    # that timed out without a decision)
    ui.apply_status(svc, labels, msg_id, ui.end_status(status),
                    remove=[STATUS_LABELS["active"], STATUS_LABELS["waiting"]])

    if not summary:
        summary = "[agent returned an empty response]"

    for p in att_paths:
        p.unlink(missing_ok=True)

    # the final reply is the flagship TUI summary: answer panel + tool log +
    # token footer + Gmail navigation buttons (plain part degrades gracefully)
    try:
        plain, html_body = tui.render_summary(state, summary, status, subject=subject)
        plain += ui.nav_footer_plain()
        html_body += ui.nav_footer_html()
    except Exception:
        # a render bug must never wedge the queue: an unmarked message would
        # be reprocessed forever, so fall back to the raw answer
        log.exception("summary render failed; replying with the raw answer")
        plain = (f"{summary}\n\n-- email-agent v{version.CURRENT_VERSION} --")
        html_body = None

    entry = {"msg_id": msg_id, "to": sender_addr, "subject": subject,
             "reply": plain, "html": html_body, "thread_id": thread_id,
             "in_reply_to": msg_id_header, "references": references,
             "attempts": 1}
    pending_store[msg_id] = entry
    pending.save_pending(pending_store)

    if _send_cached_reply(svc, entry):
        log.info("replied to thread %s", thread_id)
        # mark BEFORE deleting pending: if marking fails transiently, the next
        # pass takes the retry path (cached reply, no agent re-run) instead of
        # re-running the agent from scratch
        gmail.mark_message(svc, msg_id, labels[PROCESSED_LABEL])
        pending.delete_pending(msg_id)
    else:
        log.warning("reply cached; will retry send (%d/%d attempts used)",
                    entry["attempts"], MAX_SEND_ATTEMPTS)
