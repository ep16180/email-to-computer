#!/usr/bin/env python3
"""Daemon entrypoint: poll the mailbox, dispatch to agent handlers, reply in-thread.

Thin orchestrator — all email machinery lives in core/, all agent logic in
agents/. To add a feature, add a module in agents/ and route to it here.

Reads settings from config.json (see config.example.json).

Usage: python loop.py          (loop forever)
       python loop.py --once   (single poll pass, for testing)
"""
import logging
import os
import sys
import time

from agents import dispatch, opencode, qwen
from core import config, gmail, sessions

log = logging.getLogger("email-agent")

BACKENDS = {"qwen": qwen, "opencode": opencode}


def poll_once(svc, labels, thread_sessions, backend):
    refs = gmail.fetch_unprocessed(svc)
    if not refs:
        log.debug("no unprocessed messages")
        return
    log.info("found %d unprocessed message(s)", len(refs))
    for ref in refs:
        try:
            dispatch.handle_message(svc, ref, labels, thread_sessions, backend)
        except Exception:
            log.exception("unhandled error processing message %s", ref.get("id"))


def main():
    handlers = [logging.StreamHandler(sys.stderr)]
    if config.CFG.get("log_file"):
        log_path = os.path.expanduser(str(config.CFG["log_file"]))
        os.makedirs(os.path.dirname(log_path) or ".", exist_ok=True)
        handlers.append(logging.FileHandler(log_path))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=handlers,
    )
    once = "--once" in sys.argv
    if not config.ALLOWED_SENDERS:
        raise SystemExit(
            "config.json: 'allowed_senders' is empty — refusing to run. "
            "Copy config.example.json to config.json and list the addresses "
            "allowed to command the agent (this is the security gate)."
        )
    backend = BACKENDS.get(config.AGENT)
    if backend is None:
        raise SystemExit(
            f"config.json: unknown agent {config.AGENT!r} — "
            f"expected one of {sorted(BACKENDS)}"
        )
    thread_sessions = sessions.load_sessions()
    svc = gmail.make_service()
    labels = gmail.ensure_labels(svc)
    log.info("email agent started: agent=%s from=%s allowlist=%s cwd=%s poll=%ss",
             backend.name, config.FROM_ADDRESS or "(authenticated user)",
             sorted(config.ALLOWED_SENDERS), config.AGENT_CWD, config.POLL_SECONDS)
    if backend.name == "qwen" and config.PERMISSION_MODE == "bypass_permissions":
        log.warning("permission_mode=bypass_permissions: the agent can read and write "
                    "anything this user account can; agent_cwd (%s) is a convention, "
                    "not a sandbox — see README 'Security' for isolation options",
                    config.AGENT_CWD)
    if backend.name == "opencode" and opencode.OPENCODE_AUTO_APPROVE:
        log.warning("opencode_auto_approve=true: runs with --auto, so the agent can "
                    "read and write anything this user account can; agent_cwd (%s) is "
                    "a convention, not a sandbox — see README 'Security'",
                    config.AGENT_CWD)
    if config.APPROVAL_MODE == "confirm":
        if not backend.supports_approvals:
            log.warning("approval_mode=confirm has no effect with the %s backend — "
                        "email approval gates only work with qwen (use qwen, or "
                        "opencode's own permission config)", backend.name)
        else:
            if config.APPROVAL_TIMEOUT >= backend.timeout:
                log.warning("approval_timeout (%ss) >= %s timeout (%ss): a waiting "
                            "approval can be killed mid-wait — raise the timeout",
                            config.APPROVAL_TIMEOUT, backend.name, backend.timeout)
            for stale in config.APPROVALS_DIR.glob("*"):
                stale.unlink(missing_ok=True)
            log.info("approval_mode=confirm: gated tools %s, reply window %ss",
                     config.APPROVAL_TOOLS, config.APPROVAL_TIMEOUT)
    while True:
        try:
            poll_once(svc, labels, thread_sessions, backend)
        except Exception:
            log.exception("poll pass failed; retrying")
            try:
                svc = gmail.make_service()
            except Exception:
                log.exception("re-auth failed")
        if once:
            break
        time.sleep(config.POLL_SECONDS)


if __name__ == "__main__":
    main()
