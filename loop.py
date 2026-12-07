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

from agents import qwen
from core import config, gmail, sessions

log = logging.getLogger("email-agent")


def poll_once(svc, label_id, thread_sessions):
    refs = gmail.fetch_unprocessed(svc)
    if not refs:
        log.debug("no unprocessed messages")
        return
    log.info("found %d unprocessed message(s)", len(refs))
    for ref in refs:
        try:
            qwen.handle_message(svc, ref, label_id, thread_sessions)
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
    thread_sessions = sessions.load_sessions()
    svc = gmail.make_service()
    label_id = gmail.ensure_label(svc)
    log.info("email agent started: from=%s allowlist=%s cwd=%s poll=%ss",
             config.FROM_ADDRESS or "(authenticated user)",
             sorted(config.ALLOWED_SENDERS), config.AGENT_CWD, config.POLL_SECONDS)
    while True:
        try:
            poll_once(svc, label_id, thread_sessions)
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