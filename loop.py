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
from core import config, gmail, sessions, version

log = logging.getLogger("email-agent")

BACKENDS = {"qwen": qwen, "opencode": opencode}

_notify_last_try = 0.0  # notification retry cooldown (seconds, wall-clock)


def _notify_update(svc):
    """One-time email to every allowlisted sender when a release is out."""
    # collapse whitespace: a hostile/compromised feed must not inject
    # newlines into the notification's headers or body
    tag = " ".join(str(version.latest_version() or "").split())
    current = " ".join(str(version.CURRENT_VERSION).split())
    subject = f"email-agent update available: {tag}"
    body = (
        f"This daemon is running email-agent v{current}, "
        f"but {tag} is published.\n\n"
        "Manual update (on the agent machine, in the repo directory):\n"
        "  git pull\n"
        "  .venv/bin/pip install -r requirements.txt\n"
        "  macOS:  launchctl kickstart -k gui/$(id -u)/com.user.email-agent\n"
        "  Linux:  systemctl --user restart email-agent\n\n"
        'Automatic update: set "auto_update": true in config.json. The daemon '
        "then applies git pull --ff-only + pip install itself between poll "
        "passes and exits for the supervisor to restart it (requires the "
        "service install).\n\n"
        "Until updated, every reply footer carries a reminder.")
    sent = False
    for addr in sorted(config.ALLOWED_SENDERS):
        try:
            gmail.send_notice(svc, addr, subject, body)
            sent = True
        except Exception:
            log.exception("update notification to %s failed", addr)
    return sent


def _auto_update():
    """Opt-in self-update at the idle point between poll passes."""
    try:
        changed = version.run_auto_update()
    except Exception:
        log.exception("auto-update failed; continuing with reminders")
        return
    if changed:
        log.info("auto-update applied; exiting for supervisor restart "
                 "(launchd KeepAlive / systemd Restart=always)")
        # SystemExit is not an Exception: it passes through the poll loop's
        # catch-all and ends the process — the supervisor brings us back
        sys.exit(0)


def _update_pass(svc):
    if not config.UPDATE_CHECK:
        return
    global _notify_last_try
    available = version.maybe_check(config.UPDATE_REPO, config.UPDATE_CHECK_HOURS)
    if not available:
        return
    if not version.was_notified() and time.time() - _notify_last_try >= 3600:
        _notify_last_try = time.time()
        if _notify_update(svc):
            version.mark_notified()
    if config.AUTO_UPDATE:
        _auto_update()


def poll_once(svc, labels, thread_sessions, backend):
    _update_pass(svc)  # idle point: release check / notify / auto-update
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


def cleanup_stale_approvals():
    """Remove stale gate files from a previous run/crash (*.json, *.decision,
    *.tmp). Called at startup whenever either approval mode is active, so a
    crashed daemon can never leave requests that get re-emailed or answered."""
    for stale in list(config.APPROVALS_DIR.glob("*.json")) + list(
            config.APPROVALS_DIR.glob("*.decision")) + list(
            config.APPROVALS_DIR.glob("*.tmp")):
        stale.unlink(missing_ok=True)


def main():
    handlers = [logging.StreamHandler(sys.stderr)]
    if config.CFG.get("log_file"):
        log_path = os.path.expanduser(str(config.CFG["log_file"]))
        os.makedirs(os.path.dirname(log_path) or ".", exist_ok=True)
        handlers.append(logging.FileHandler(log_path))
        try:
            os.chmod(log_path, 0o600)   # logs can hold email/agent content
        except OSError:
            pass
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=handlers,
    )
    # the launchd-managed agent.log gets the same treatment (after handlers
    # exist, so the file is guaranteed to have been created)
    try:
        os.chmod(config.ROOT / "agent.log", 0o600)
    except OSError:
        pass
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
    # PIN the workspace root fd at startup — the trusted moment. Image
    # containment/walks anchor to this inode for the process lifetime, so a
    # later directory swap cannot redirect them; a missing root fails closed
    # (image attachments disabled until the next restart).
    root_path, root_fd = gmail.init_image_root()
    if root_fd is None:
        log.warning("workspace root unavailable (%s): inline image "
                    "attachments are disabled until the next restart",
                    config.AGENT_CWD)
    else:
        log.info("workspace root pinned: %s", root_path)
    svc = gmail.make_service()
    labels = gmail.ensure_labels(svc)
    log.info("email agent started: agent=%s version=v%s from=%s allowlist=%s cwd=%s poll=%ss",
             backend.name, version.CURRENT_VERSION, config.FROM_ADDRESS or "(authenticated user)",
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
    agent_gated = config.AGENT_APPROVAL_MODE in ("confirm", "strict")
    terminal_gated = config.TERMINAL_APPROVAL_MODE in ("confirm", "strict")
    if agent_gated or terminal_gated:
        # stale gate files from a crash must never be re-emailed or answered:
        # clean whenever EITHER approval mode is active, on any backend
        cleanup_stale_approvals()
    if agent_gated:
        if not backend.supports_approvals:
            log.warning("agent_approval_mode=%s has no effect with the %s backend — "
                        "email approval gates only work with qwen (use qwen, or "
                        "opencode's own permission config)",
                        config.AGENT_APPROVAL_MODE, backend.name)
        else:
            if config.APPROVAL_TIMEOUT >= backend.timeout:
                log.warning("approval_timeout (%ss) >= %s timeout (%ss): a waiting "
                            "approval can be killed mid-wait — raise the timeout",
                            config.APPROVAL_TIMEOUT, backend.name, backend.timeout)
            log.info("agent_approval_mode=%s: gated tools %s, reply window %ss",
                     config.AGENT_APPROVAL_MODE, config.APPROVAL_TOOLS,
                     config.APPROVAL_TIMEOUT)
    if terminal_gated:
        log.info("terminal_approval_mode=%s: every terminal command needs an email "
                 "YES (reply window %ss, fail-closed on timeout)",
                 config.TERMINAL_APPROVAL_MODE, config.TERMINAL_APPROVAL_TIMEOUT)
    if not config.AGENT_ENABLED:
        log.warning("agent_enabled=false: normal messages will not run the agent")
    if not config.TERMINAL_ENABLED:
        log.warning("terminal_enabled=false: /terminal commands are disabled")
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
