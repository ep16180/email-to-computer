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

Terminal mode: a thread whose sessions.json entry carries "terminal": true
runs every non-command message directly in the shell (agents/terminal.py) —
no backend, no AI in the loop; the reply is the raw output + exit code.
Bare ("-nc") threads intercept only /terminal and /stop; every other
"/"-line is shell input too.
"""
import base64
import json
import logging
import os
import re
import subprocess
import time
import uuid

from datetime import datetime, timezone
from email import message_from_bytes
from email.utils import parseaddr

from agents import commands, md, progress, terminal, tui, ui
from agents.approvals import ApprovalsManager
from core import gmail, parse, pending, runstate, sanitize, sessions, version
from core.config import (ALLOWED_SENDERS, AGENT_APPROVAL_MODE, AGENT_CWD,
                         AGENT_ENABLED, APPROVAL_TIMEOUT, APPROVALS_DIR,
                         ATTACHMENT_DIR, COMMAND_TOKEN, EMAIL_IMAGES,
                         FAILED_LABEL, FROM_ADDRESS, MAX_SEND_ATTEMPTS,
                         PANEL_URL, PROCESSED_LABEL, PROGRESS_UPDATES,
                         PROGRESS_BATCH_EVENTS, PROGRESS_FLUSH_SECONDS,
                         SIGNATURE_SUFFIX, STATUS_LABELS, TERMINAL_APPROVAL_MODE,
                         TERMINAL_APPROVAL_TIMEOUT, TERMINAL_ENABLED)
from core.fsutil import write_private
from pathlib import Path

log = logging.getLogger("email-agent")

# summary footers link to the admin panel when panel_url is configured
# (validated http/https in core.config)
tui.PANEL_URL = PANEL_URL

# agent tool-call gate mode (legacy module name kept: tests and older callers
# patch dispatch.APPROVAL_MODE; "confirm" and "strict" both mean gated)
APPROVAL_MODE = AGENT_APPROVAL_MODE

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
    prompt += (
        "\n\nFORMATTING: the reply is delivered as a styled email. Two fences "
        "enrich it:\n"
        "- ```email-html ... ``` — raw HTML for a rich section (tables, colored "
        "callouts). It is rebuilt through a strict allowlist sanitizer: inline "
        "styles only, no scripts/forms/iframes, links http/https/mailto only.\n"
        "- ```email-image ... ``` — one workspace-relative path per line for an "
        "image file you created in the workspace (e.g. a chart.png). Each path "
        "is validated and attached inline (png/jpeg/gif/webp, size-capped); "
        "invalid ones degrade to a note. To draw a chart, write a small script "
        "that outputs one of those formats, then reference the file.")
    return prompt


def _send_cached_reply(svc, entry):
    try:
        gmail.send_reply(svc, entry["to"], entry["subject"], entry["reply"],
                         entry["thread_id"], entry["in_reply_to"],
                         entry["references"], html=entry.get("html"),
                         inline_images=entry.get("images") or None)
        return True
    except Exception:
        log.exception("failed to send reply for message %s", entry["msg_id"])
        return False


def _deliver_reply(svc, labels, msg_id, sender_addr, subject, thread_id,
                   msg_id_header, references, plain, html_body, pending_store,
                   images=None):
    """Cache the reply, send it, mark processed. Send failures never lose the
    reply: it is retried from the pending store on later passes. `images`
    (validated inline-image dicts) survive retries via the pending entry."""
    entry = {"msg_id": msg_id, "to": sender_addr, "subject": subject,
             "reply": plain, "html": html_body, "thread_id": thread_id,
             "in_reply_to": msg_id_header, "references": references,
             "attempts": 1, "images": images or []}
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


_CID_NAME_RE = re.compile(r"[^A-Za-z0-9._-]")


def _collect_inline_images(refs, workspace=None):
    """Validate ```email-image refs and assign CID names.

    Returns (infos, notes): infos is [{"ref", "path", "cid", "mime"}, ...]
    for every ref that passes ALL gates — workspace containment (absolute
    paths, '..' segments and symlink escapes rejected), extension allowlist
    (png/jpeg/gif/webp), existence, per-image and total size budgets, and a
    magic-byte check so the bytes really are the image the extension claims.
    notes maps rejected refs to a human-readable reason for the email.
    """
    workspace = Path(workspace or AGENT_CWD)
    try:
        root = workspace.resolve()
    except OSError:
        root = workspace
    infos, notes = [], {}
    seen = set()
    total = 0
    for ref in refs[:sanitize.IMAGES_MAX_COUNT]:
        ref = md.normalize_image_ref(ref)
        if not ref or ref in seen:
            continue
        seen.add(ref)

        def reject(reason):
            notes.setdefault(ref, reason)

        p = Path(ref)
        if p.is_absolute():
            reject("absolute paths are not allowed")
            continue
        if ".." in p.parts:
            reject("path escapes the workspace")
            continue
        try:
            resolved = (workspace / ref).resolve()
        except (OSError, RuntimeError, ValueError):
            # RuntimeError: symlink loops; ValueError: embedded NULs
            reject("unresolvable path")
            continue
        if not resolved.is_relative_to(root):
            reject("path escapes the workspace")
            continue
        mime = sanitize.IMAGE_MIMES.get(resolved.suffix.lower())
        if not mime:
            reject(f"unsupported file type {resolved.suffix or '(none)'}")
            continue
        if not resolved.is_file():
            reject("file not found")
            continue
        try:
            size = resolved.stat().st_size
        except OSError:
            reject("file not readable")
            continue
        if size > sanitize.IMAGE_MAX_BYTES:
            reject(f"file exceeds the {sanitize.IMAGE_MAX_BYTES // (1024 * 1024)} MB limit")
            continue
        if total + size > sanitize.IMAGES_MAX_TOTAL:
            reject("image budget for this reply exceeded")
            continue
        try:
            with open(resolved, "rb") as fh:
                head = fh.read(16)
        except OSError:
            reject("file not readable")
            continue
        if sanitize.magic_image_mime(head) != mime:
            reject(f"content is not a valid {mime.split('/', 1)[1]} image")
            continue
        base = _CID_NAME_RE.sub("_", resolved.name)[:48] or "image"
        # NOTE: no "root" here — send-time containment binds to the daemon's
        # config (gmail._image_root), never to fields of the stored entry
        infos.append({"ref": ref, "path": str(resolved),
                      "cid": f"img{len(infos) + 1}-{base}", "mime": mime})
        total += size
    if len(refs) > sanitize.IMAGES_MAX_COUNT:
        for ref in refs[sanitize.IMAGES_MAX_COUNT:]:
            ref = md.normalize_image_ref(ref)
            if ref and ref not in seen:
                notes.setdefault(ref, "too many images in one reply")
    return infos, notes


def _wait_terminal_decision(approvals_dir, rid, timeout):
    """Poll for a terminal approval decision file. Returns 'allow', 'deny',
    or 'timeout' (fail-closed: no decision = do not run)."""
    deadline = time.monotonic() + max(1, int(timeout))
    decision_path = approvals_dir / f"{rid}.decision"
    while time.monotonic() < deadline:
        try:
            decision = decision_path.read_text().strip().lower()
        except OSError:
            decision = ""
        if decision == "allow":
            return "allow"
        if decision.startswith("deny"):
            return "deny"
        time.sleep(0.5)
    return "timeout"


def _request_terminal_approval(svc, labels, sender_addr, subject, thread_id,
                               msg_id, msg_id_header, references, body,
                               timeout):
    """Email a YES/NO approval request for a terminal command and wait for the
    decision. The ApprovalsManager thread mails the request and collects the
    reply; returns 'allow', 'deny', or 'timeout' (fail-closed)."""
    manager = ApprovalsManager(svc, labels, sender_addr, subject, thread_id,
                               msg_id_header, references, APPROVALS_DIR, timeout,
                               msg_id=msg_id, poll_interval=0.5)
    APPROVALS_DIR.mkdir(parents=True, exist_ok=True)
    # never re-email or answer stale requests from a previous run/crash
    for stale in list(APPROVALS_DIR.glob("*.json")) + list(
            APPROVALS_DIR.glob("*.decision")) + list(APPROVALS_DIR.glob("*.tmp")):
        stale.unlink(missing_ok=True)
    try:
        manager.start()
    except Exception as exc:
        # transient Gmail/API failure while snapshoting the thread: retry on
        # the next pass instead of labeling the message FAILED
        raise _RetryLater(f"approval manager start failed: {exc}")
    rid = uuid.uuid4().hex[:12]
    request_path = APPROVALS_DIR / f"{rid}.json"
    try:
        # atomic write: the manager must never read a partial JSON file
        tmp = request_path.with_suffix(".tmp")
        write_private(tmp, json.dumps({
            "request_id": rid, "session_id": "", "tool_name": "terminal",
            "tool_input": {"command": body},
            "title": "The terminal command wants to run:",
            "created_at": datetime.now(timezone.utc).isoformat()}))
        tmp.replace(request_path)
        log.info("terminal approval requested (%s): %s", rid,
                 " ".join(body.split())[:200])
        return _wait_terminal_decision(APPROVALS_DIR, rid, timeout)
    finally:
        manager.stop()
        manager.cleanup()


def _run_terminal(svc, labels, msg_id, sender_addr, subject, thread_id,
                  msg_id_header, references, thread_sessions, body,
                  pending_store):
    """Terminal-mode reply path: run `body` as a shell command (no AI in the
    loop) and reply with the raw output. Mirrors the agent flow's label,
    runstate and pending/retry plumbing, minus the backend."""
    # terminal bodies are commands, not prose: a trailing mail-client
    # signature (config: signature_suffix) is noise, never part of the command
    body = parse.strip_signature(body, SIGNATURE_SUFFIX)
    if not body.strip():
        plain, html_body = tui.render_plain_notice(
            "terminal mode: nothing to run (the message held only a signature)")
        _deliver_reply(svc, labels, msg_id, sender_addr, subject, thread_id,
                       msg_id_header, references, plain, html_body,
                       pending_store)
        return
    log.info("terminal command (thread %s): %s", thread_id,
             " ".join(body.split())[:200])
    info = sessions.session_info(thread_sessions.get(thread_id))
    state = runstate.begin(thread_id, subject, info.get("session_id") or "",
                           "terminal")
    ui.apply_status(svc, labels, msg_id, "active",
                    remove=[STATUS_LABELS["done"], STATUS_LABELS["error"],
                            STATUS_LABELS["waiting"]])
    # terminal_approval_mode=strict: every command needs an email YES first.
    # Fail-closed: deny or timeout means the command is NOT executed.
    if TERMINAL_APPROVAL_MODE in ("confirm", "strict"):
        decision = _request_terminal_approval(
            svc, labels, sender_addr, subject, thread_id, msg_id,
            msg_id_header, references, body, TERMINAL_APPROVAL_TIMEOUT)
        if decision != "allow":
            status = "timeout" if decision == "timeout" else "error"
            runstate.finish(thread_id, status)
            if thread_id in thread_sessions:
                sessions.set_status(thread_sessions, thread_id, status)
            ui.apply_status(svc, labels, msg_id, ui.end_status(status),
                            remove=[STATUS_LABELS["active"],
                                    STATUS_LABELS["waiting"]])
            reason = (f"no approval response within {TERMINAL_APPROVAL_TIMEOUT}s"
                      if decision == "timeout" else "approval denied")
            plain, html_body = tui.render_plain_notice(
                f"terminal command NOT executed: {reason}. Nothing was run. "
                "Future commands need a YES reply to the approval email.")
            _deliver_reply(svc, labels, msg_id, sender_addr, subject, thread_id,
                           msg_id_header, references, plain, html_body,
                           pending_store)
            return
    try:
        output, exit_code, timed_out, stopped, truncated = terminal.run_command(
            body, stop_event=state.stop_requested)
        if timed_out:
            status = "timeout"
        elif stopped:
            status = "stopped"
        elif exit_code == 0:
            status = "done"
        else:
            status = "error"
    except Exception as exc:
        log.exception("terminal command failed to start")
        output = f"[terminal error] {exc}"
        exit_code, timed_out, stopped, truncated = None, False, False, False
        status = "error"
    runstate.finish(thread_id, status)
    if thread_id in thread_sessions:
        sessions.set_status(thread_sessions, thread_id, status)
    ui.apply_status(svc, labels, msg_id, ui.end_status(status),
                    remove=[STATUS_LABELS["active"], STATUS_LABELS["waiting"]])
    try:
        plain, html_body = tui.render_terminal(
            body, output, exit_code, timed_out, stopped, truncated)
        plain += ui.nav_footer_plain()
        html_body += ui.nav_footer_html()
    except Exception:
        # a render bug must never wedge the queue: fall back to the raw output
        log.exception("terminal render failed; replying with the raw output")
        plain = (f"{output}\n\n-- email-agent v{version.CURRENT_VERSION} "
                 f"[{tui.MODE_LABEL}] --")
        html_body = None
    _deliver_reply(svc, labels, msg_id, sender_addr, subject, thread_id,
                   msg_id_header, references, plain, html_body, pending_store)


class _RetryLater(Exception):
    """Transient failure before any processing (e.g. the Gmail fetch): the
    next poll pass should retry instead of labeling the message FAILED."""


def handle_message(svc, ref, labels, thread_sessions, backend):
    """Top-level guard: an unexpected processing error must never leave the
    message unprocessed — that would re-run the agent/terminal command on
    every poll pass (duplicate side effects). Label it FAILED instead; an
    operator clears the label to retry. Transient fetch errors, and errors
    after a reply is already cached, keep the normal retry behavior."""
    try:
        _handle_message(svc, ref, labels, thread_sessions, backend)
    except _RetryLater as exc:
        log.warning("transient error handling message %s; retrying next "
                    "pass: %s", ref.get("id"), exc)
        return
    except Exception:
        log.exception("unhandled error processing message %s", ref.get("id"))
        try:
            if ref["id"] in pending.load_pending():
                # a reply is already cached: the next pass retries the send
                # from the pending store without re-running the agent
                return
        except Exception:
            pass
        try:
            gmail.mark_message(svc, ref["id"], labels[FAILED_LABEL])
        except Exception:
            log.exception("could not label message %s as failed", ref.get("id"))


def _handle_message(svc, ref, labels, thread_sessions, backend):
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

    try:
        full = svc.users().messages().get(
            userId="me", id=msg_id, format="raw").execute()
        msg = message_from_bytes(base64.urlsafe_b64decode(full["raw"]))
    except Exception as exc:
        raise _RetryLater(str(exc))

    sender_addr = parseaddr(msg.get("From", ""))[1].lower()
    if sender_addr not in ALLOWED_SENDERS:
        log.info("skipping message from non-allowlisted sender %r", sender_addr)
        gmail.mark_message(svc, msg_id, labels[PROCESSED_LABEL])
        return
    if FROM_ADDRESS and sender_addr == FROM_ADDRESS.lower():
        # the daemon's own replies must never be processed as commands: with
        # a token configured they would otherwise trigger notice loops
        log.info("skipping own message %s", msg_id)
        gmail.mark_message(svc, msg_id, labels[PROCESSED_LABEL])
        return

    subject = " ".join(str(msg.get("Subject") or "(no subject)").split()) \
        or "(no subject)"
    body = parse.strip_quoted(parse.extract_body(msg))
    msg_id_header = msg.get("Message-ID", "")
    references = msg.get("References", "")
    thread_id = full["threadId"]
    # shared-secret gate (config: command_token): the From: header is
    # spoofable, so when a token is configured every email must carry it
    if not parse.message_has_token(body, subject, COMMAND_TOKEN):
        log.warning("message %s from %s lacks the configured command token; "
                    "ignored", msg_id, sender_addr)
        # tell the sender what is missing instead of silently consuming it
        try:
            gmail.send_reply(
                svc, sender_addr, subject,
                "email-agent: this message was ignored because it does not "
                "contain the configured command_token. Add the token to the "
                "subject or body and resend.",
                thread_id, msg_id_header, references)
        except Exception:
            log.exception("could not send command_token notice for %s", msg_id)
        gmail.mark_message(svc, msg_id, labels[PROCESSED_LABEL])
        return
    if COMMAND_TOKEN:
        # the secret authenticates the sender only: keep it out of agent
        # prompts, terminal commands, session titles and logs
        body = body.replace(COMMAND_TOKEN, "")
        subject = subject.replace(COMMAND_TOKEN, "").strip() or "(no subject)"
    log.info("handling %r from %s (thread %s)", subject, sender_addr, thread_id)

    # Reply commands (/status, /sessions, ...) are answered locally. A
    # leading /command line CHAINS with the text below it: every command line
    # is answered in order, and a non-command remainder falls through to the
    # agent flow below. Session mapping happens after the commands, so e.g.
    # "/resume 3" + a question runs the question in session 3.
    #
    # Terminal mode (thread entry "terminal": true) changes what the remainder
    # is: a shell command, not an agent prompt. Bare ("-nc") threads intercept
    # only /terminal and /stop — every other "/"-line is shell input too.
    def _mode_label():
        info = sessions.session_info(thread_sessions.get(thread_id))
        if info.get("terminal"):
            return ("terminal mode (bare)" if info.get("terminal_bare")
                    else "terminal mode")
        return "agent mode"

    tui.MODE_LABEL = _mode_label()
    implicit_agent = False
    cmd, cmd_args = parse.extract_command(body)
    if cmd:
        ctx = commands.CommandContext(svc, sender_addr, subject, thread_id,
                                      msg_id, msg_id_header, references,
                                      labels, thread_sessions, backend)
        while cmd:
            info = sessions.session_info(thread_sessions.get(thread_id))
            if (info.get("terminal") and info.get("terminal_bare")
                    and cmd not in ("terminal", "stop")):
                break  # bare mode: not a control command — the rest is shell input
            commands.respond(cmd, cmd_args, ctx)
            # /terminal exit may have flipped the mode mid-chain: the next
            # reply's badge must reflect the CURRENT mode
            tui.MODE_LABEL = _mode_label()
            body = parse.command_remainder(body)
            # a mail-client footer below the request is noise for chained
            # commands (config: signature_suffix + the RFC 3676 '--' rule);
            # regular messages keep their footer
            body = parse.strip_request_boilerplate(body, SIGNATURE_SUFFIX)
            cmd, cmd_args = parse.extract_command(body)
        if not body.strip() and ctx.implicit_request:
            # "/resume 3 -s" sugar: no explicit request in the email — run
            # the implicit one the command asked for. Implicit requests are
            # agent work by definition: they bypass terminal mode.
            body = ctx.implicit_request
            implicit_agent = True
        if not body.strip():
            # pure command: answered, nothing left for the agent
            gmail.mark_message(svc, msg_id, labels[PROCESSED_LABEL])
            return
        # remainder becomes the request; fall through to the agent flow

    info = sessions.session_info(thread_sessions.get(thread_id))
    if info.get("terminal") and not implicit_agent:
        if not TERMINAL_ENABLED:
            # kill switch: a thread flagged for terminal mode must never
            # execute shell commands while terminal_enabled is false
            plain, html_body = tui.render_plain_notice(
                "terminal commands are disabled by config "
                "(terminal_enabled: false) — nothing was executed")
            _deliver_reply(svc, labels, msg_id, sender_addr, subject, thread_id,
                           msg_id_header, references, plain, html_body,
                           pending_store)
            return
        # terminal mode: the body is a shell command, not an agent prompt
        _run_terminal(svc, labels, msg_id, sender_addr, subject, thread_id,
                      msg_id_header, references, thread_sessions, body,
                      pending_store)
        return

    if not AGENT_ENABLED:
        # kill switch: reply commands above still worked locally, but no
        # agent run — not even an implicit /resume -s request
        plain, html_body = tui.render_plain_notice(
            "agent execution is disabled by config (agent_enabled: false) — "
            "your message was not sent to the agent")
        _deliver_reply(svc, labels, msg_id, sender_addr, subject, thread_id,
                       msg_id_header, references, plain, html_body,
                       pending_store)
        return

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
            try:
                os.chmod(ATTACHMENT_DIR, 0o700)
            except OSError:
                pass
            path = ATTACHMENT_DIR / f"{thread_id[:8]}-{len(att_paths)}-{name}"
            att_paths.append(path)  # before write: cleanup covers partial writes
            write_private(path, data)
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
    if APPROVAL_MODE in ("confirm", "strict") and backend.supports_approvals:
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
    # ```email-image refs are validated here and attached as inline CID images
    image_infos, image_notes, images_for_send = {}, {}, []
    if EMAIL_IMAGES:
        try:
            infos, notes = _collect_inline_images(md.extract_images(summary))
            image_infos = {i["ref"]: i["cid"] for i in infos}
            image_notes = notes
            images_for_send = [{"cid": i["cid"], "path": i["path"],
                                "mime": i["mime"]} for i in infos]
        except Exception:
            log.exception("image collection failed; replying without images")
            image_infos, image_notes, images_for_send = {}, {}, []
    try:
        plain, html_body = tui.render_summary(state, summary, status,
                                              subject=subject,
                                              image_infos=image_infos,
                                              image_notes=image_notes)
        plain += ui.nav_footer_plain()
        html_body += ui.nav_footer_html()
    except Exception:
        # a render bug must never wedge the queue: an unmarked message would
        # be reprocessed forever, so fall back to the raw answer
        log.exception("summary render failed; replying with the raw answer")
        plain = (f"{summary}\n\n-- email-agent v{version.CURRENT_VERSION} "
                 f"[{tui.MODE_LABEL}] --")
        html_body = None
        images_for_send = []  # no HTML part → nothing can reference a CID

    _deliver_reply(svc, labels, msg_id, sender_addr, subject, thread_id,
                   msg_id_header, references, plain, html_body, pending_store,
                   images=images_for_send)
