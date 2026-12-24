"""Approval manager: bridges tool-call and terminal-command approval requests
to the email thread.

While an agent run is active (agent_approval_mode=strict) — or while a
terminal command awaits approval (terminal_approval_mode=strict) — a
background thread:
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
import os
import threading
from email import message_from_bytes
from email.utils import parseaddr
from pathlib import Path

from core import gmail, parse
from core.config import (ALLOWED_SENDERS, COMMAND_TOKEN, PROCESSED_LABEL,
                         STATUS_LABELS, UI_LABELS)
from core.fsutil import write_private

log = logging.getLogger("email-agent")

ALLOW_WORDS = {"yes", "y", "approve", "approved", "ok", "okay", "go", "allow"}
DENY_WORDS = {"no", "n", "deny", "denied", "block", "blocked", "stop", "cancel"}


class ApprovalsManager:
    def __init__(self, svc, labels, to_addr, subject, thread_id,
                 in_reply_to, references, approvals_dir, timeout,
                 poll_interval=2.0, msg_id=None):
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
        # the user message that triggered the run: gets Agent/Waiting while a
        # gate is open (the Gmail-native "needs your input" badge)
        self.msg_id = msg_id
        self.waiting_label_id = (labels.get(STATUS_LABELS["waiting"])
                                 if UI_LABELS else None)
        self._stop = threading.Event()
        self._thread = None
        self._seen_msg_ids = set()
        self._emailed = set()
        self._counter = 0
        self._lock = threading.Lock()

    # ---- lifecycle ----

    def start(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.dir, 0o700)   # request files can hold tool inputs
        except OSError:
            pass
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
        for path in list(self.dir.glob("*.json")) + list(self.dir.glob("*.decision")) \
                + list(self.dir.glob("*.tmp")):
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
            if self._stop.is_set():
                return  # no new request emails once stopped (timeout race)
            rid = req_path.stem
            if rid in self._emailed:
                continue
            try:
                request = json.loads(req_path.read_text())
            except (OSError, json.JSONDecodeError):
                continue  # partial/stray file: retry on a later pass
            if not isinstance(request, dict) or "tool_name" not in request:
                continue  # not a gate request (stray file in the dir)
            self._emailed.add(rid)  # only after a successful parse
            self._counter += 1
            lead = request.get("title") or "The agent wants to run:"
            window = (f"{int(self.timeout // 60)} minute(s)"
                      if self.timeout >= 60 else f"{int(self.timeout)} second(s)")
            tool_input = request.get("tool_input") or {}
            if not isinstance(tool_input, dict):
                tool_input = {}
            if request.get("tool_name") == "terminal":
                # the full command must be visible before a YES: a silent
                # prefix truncation could approve unseen command text
                command = str(tool_input.get("command") or "")
                if len(command) > 8000:
                    command = command[:8000] + "\n...[command truncated]"
                detail = f"terminal command:\n{command}"
            elif request.get("tool_name") == "Bash":
                # same rule as terminal: show the whole shell command
                command = str(tool_input.get("command") or "")
                if len(command) > 8000:
                    command = command[:8000] + "\n...[command truncated]"
                detail = f"Bash command:\n{command}"
            else:
                detail = (f"{request.get('tool_name', '?')}: "
                          f"{parse.summarize_tool_input(tool_input, 400)}")
            body = (
                f"[approval {self._counter}] {lead}\n\n"
                f"{detail}\n\n"
                f"Reply YES to allow, NO to block.\n"
                f"No reply within {window} → blocked for safety."
            )
            try:
                gmail.send_reply(self.svc, self.to_addr, self.subject, body,
                                 self.thread_id, self.in_reply_to, self.references)
                log.info("approval request emailed (%s: %s)",
                         request.get("tool_name"), rid)
                if not self._stop.is_set():
                    self._set_waiting(True)
            except Exception:
                log.exception("failed to email approval request %s", rid)
                self._emailed.discard(rid)

    def _set_waiting(self, add):
        """Badge the user's message with Agent/Waiting (cosmetic; never fatal)."""
        if not (self.waiting_label_id and self.msg_id):
            return
        try:
            self.svc.users().messages().modify(
                userId="me", id=self.msg_id,
                body={"addLabelIds": [self.waiting_label_id] if add else [],
                      "removeLabelIds": [] if add else [self.waiting_label_id]},
            ).execute()
        except Exception:
            log.exception("approvals: waiting-label update failed")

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
            subject = " ".join(str(msg.get("Subject") or "").split())
            # shared-secret gate: a decision only counts when the email also
            # carries the configured command token (From: is spoofable)
            if not parse.message_has_token(text, subject, COMMAND_TOKEN):
                continue
            if COMMAND_TOKEN:
                # the secret authenticates the sender only: strip it so the
                # decision word is order-independent ("YES tok" / "tok YES")
                text = text.replace(COMMAND_TOKEN, "").strip()
            word = text.split()[0].lower().strip(".,!:") if text else ""
            # a "/"-prefixed word is a command: /yes /no /stop still count as
            # decisions, but /status etc. fall through to the main loop
            bare = word[1:] if word.startswith("/") else word
            decision = None
            if bare in ALLOW_WORDS:
                decision = "allow"
            elif bare in DENY_WORDS:
                decision = "deny: user declined over email"
            if decision is None:
                continue  # not a decision — leave for the main loop to process
            rid = self._oldest_pending()
            if rid is None:
                log.warning("approval reply %r but no pending request", word)
                continue
            write_private(self.dir / f"{rid}.decision", decision)
            gmail.mark_message(self.svc, msg_id, self.labels[PROCESSED_LABEL])
            if self._oldest_pending() is None:
                # keep the badge while other gates are still open
                self._set_waiting(False)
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