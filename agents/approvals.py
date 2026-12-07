"""Approval manager: bridges tool-call approval requests to the email thread.

While an agent run is active (approval_mode=confirm), a background thread:
  1. watches the approvals directory for request files written by the
     PreToolUse hook (agents/approval_gate.py) and emails an approval
     request into the conversation thread;
  2. polls the same thread for replies from the allowlisted sender and
     writes allow/deny decision files back for the hook to pick up.

Non-decision messages are left unlabeled so the main poll loop processes
them as normal conversation after the run finishes.
"""
import base64
import json
import logging
import threading
from email import message_from_bytes
from email.utils import parseaddr
from pathlib import Path

from core import gmail, parse
from core.config import ALLOWED_SENDERS, PROCESSED_LABEL

log = logging.getLogger("email-agent")

ALLOW_WORDS = {"yes", "y", "approve", "approved", "ok", "okay", "go", "allow"}
DENY_WORDS = {"no", "n", "deny", "denied", "block", "blocked", "stop", "cancel"}


class ApprovalsManager:
    def __init__(self, svc, labels, to_addr, subject, thread_id,
                 in_reply_to, references, approvals_dir, timeout,
                 poll_interval=2.0):
        self.svc = svc
        self.labels = labels
        self.to_addr = to_addr
        self.subject = subject
        self.thread_id = thread_id
        self.in_reply_to = in_reply_to
        self.references = references
        self.dir = Path(approvals_dir)
        self.timeout = timeout
        self.poll_interval = poll_interval
        self._stop = threading.Event()
        self._thread = None
        self._seen_msg_ids = set()
        self._emailed = set()
        self._counter = 0
        self._lock = threading.Lock()

    # ---- lifecycle ----

    def start(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        self._seen_msg_ids = self._list_thread_msg_ids()
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self, join_timeout=5):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=join_timeout)

    def cleanup(self):
        """Remove leftover request/decision files (call after the run ends)."""
        for path in list(self.dir.glob("*.json")) + list(self.dir.glob("*.decision")):
            try:
                path.unlink()
            except OSError:
                pass

    # ---- loop ----

    def _loop(self):
        while not self._stop.is_set():
            try:
                self._handle_new_requests()
                self._handle_replies()
            except Exception:
                log.exception("approvals manager error")
            self._stop.wait(self.poll_interval)

    def _handle_new_requests(self):
        for req_path in sorted(self.dir.glob("*.json")):
            rid = req_path.stem
            if rid in self._emailed:
                continue
            self._emailed.add(rid)
            try:
                request = json.loads(req_path.read_text())
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(request, dict) or "tool_name" not in request:
                continue  # not a gate request (stray file in the dir)
            self._counter += 1
            body = (
                f"[approval {self._counter}] The agent wants to run:\n\n"
                f"{request.get('tool_name', '?')}: "
                f"{parse.summarize_tool_input(request.get('tool_input'), 400)}\n\n"
                f"Reply YES to allow, NO to block.\n"
                f"No reply within {int(self.timeout // 60) or 1} minute(s) "
                f"→ blocked for safety."
            )
            try:
                gmail.send_reply(self.svc, self.to_addr, self.subject, body,
                                 self.thread_id, self.in_reply_to, self.references)
                log.info("approval request emailed (%s: %s)",
                         request.get("tool_name"), rid)
            except Exception:
                log.exception("failed to email approval request %s", rid)
                self._emailed.discard(rid)

    def _handle_replies(self):
        for msg_id in self._list_thread_msg_ids():
            if msg_id in self._seen_msg_ids:
                continue
            self._seen_msg_ids.add(msg_id)
            try:
                full = self.svc.users().messages().get(
                    userId="me", id=msg_id, format="raw").execute()
                msg = message_from_bytes(base64.urlsafe_b64decode(full["raw"]))
            except Exception:
                log.exception("approvals: cannot fetch message %s", msg_id)
                continue
            sender = parseaddr(msg.get("From", ""))[1].lower()
            if sender not in ALLOWED_SENDERS:
                continue  # our own updates, or non-allowlisted noise
            text = parse.strip_quoted(parse.extract_body(msg)).strip()
            word = text.split()[0].lower().strip(".,!:") if text else ""
            decision = None
            if word in ALLOW_WORDS:
                decision = "allow"
            elif word in DENY_WORDS:
                decision = "deny: user declined over email"
            if decision is None:
                continue  # not a decision — leave for the main loop to process
            rid = self._oldest_pending()
            if rid is None:
                log.warning("approval reply %r but no pending request", word)
                continue
            (self.dir / f"{rid}.decision").write_text(decision)
            gmail.mark_message(self.svc, msg_id, self.labels[PROCESSED_LABEL])
            log.info("approval %s for %s (reply %r)", decision, rid, word)

    def _valid_requests(self):
        """Request files (JSON with tool_name), oldest first. Stray files skipped."""
        out = []
        for p in self.dir.glob("*.json"):
            try:
                data = json.loads(p.read_text())
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(data, dict) and "tool_name" in data:
                out.append(p)
        out.sort(key=lambda p: p.stat().st_mtime)
        return out

    def _oldest_pending(self):
        for p in self._valid_requests():
            if not (self.dir / f"{p.stem}.decision").exists():
                return p.stem
        return None

    def _list_thread_msg_ids(self):
        # messages.list has no threadId param; a thread's messages come
        # from threads.get (format=minimal -> ids only)
        res = self.svc.users().threads().get(
            userId="me", id=self.thread_id, format="minimal").execute()
        return {m["id"] for m in res.get("messages", [])}