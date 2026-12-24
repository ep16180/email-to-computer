"""Shared subprocess helpers.

Backend CLIs and terminal commands are spawned with start_new_session=True so
each gets its own process group; kill_group() then takes down the shell/CLI
AND everything it spawned (a plain proc.kill() would leave children running).
"""
import logging
import os
import selectors
import signal
import time

log = logging.getLogger("email-agent")


def kill_group(proc):
    """SIGKILL proc's whole process group; fall back to killing proc alone.

    Never signals our own process group: a caller that forgot
    start_new_session must not take the daemon (or test runner) down with
    the child. If the group leader has already exited, its pid still IS the
    process-group id (start_new_session), so children can still be killed.
    """
    try:
        pgid = os.getpgid(proc.pid)
    except (ProcessLookupError, PermissionError, OSError):
        pgid = proc.pid  # leader gone; with start_new_session pgid == pid
    if pgid != os.getpgrp():
        try:
            os.killpg(pgid, signal.SIGKILL)
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass
    try:
        proc.kill()
    except Exception:
        pass


def iter_stdout_lines(proc):
    """Yield stdout lines without ever blocking past process exit.

    A plain `for line in proc.stdout` waits for pipe EOF, which never comes
    while a detached grandchild still holds the write end — wedging the
    daemon. select() with a timeout plus a poll() check bounds every wait,
    and os.read() avoids the buffered-reader/select interaction.
    """
    sel = selectors.DefaultSelector()
    sel.register(proc.stdout, selectors.EVENT_READ)
    pending = b""
    exit_at = None
    try:
        while True:
            if proc.poll() is not None and exit_at is None:
                exit_at = time.monotonic()
            if exit_at is not None and time.monotonic() - exit_at > 2:
                break  # direct child gone: don't follow detached writers forever
            if not sel.select(0.5):
                if proc.poll() is not None:
                    break  # exited and no more output on the pipe
                continue
            try:
                chunk = os.read(proc.stdout.fileno(), 65536)
            except OSError:
                break
            if not chunk:
                break  # EOF
            pending += chunk
            if len(pending) > 1024 * 1024:
                log.warning("oversized stdout line buffer; dropping middle")
                pending = pending[-65536:]
            while b"\n" in pending:
                line, pending = pending.split(b"\n", 1)
                yield line.decode("utf-8", "replace")
        if pending.strip():
            yield pending.decode("utf-8", "replace")
    finally:
        sel.close()
