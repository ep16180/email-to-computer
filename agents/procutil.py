"""Shared subprocess helpers.

Backend CLIs and terminal commands are spawned with start_new_session=True so
each gets its own process group; kill_group() then takes down the shell/CLI
AND everything it spawned (a plain proc.kill() would leave children running).
"""
import os
import signal


def kill_group(proc):
    """SIGKILL proc's whole process group; fall back to killing proc alone.

    Never signals our own process group: a caller that forgot
    start_new_session must not take the daemon (or test runner) down with
    the child.
    """
    try:
        pgid = os.getpgid(proc.pid)
        if pgid != os.getpgrp():
            os.killpg(pgid, signal.SIGKILL)
            return
    except (ProcessLookupError, PermissionError, OSError):
        pass
    try:
        proc.kill()
    except Exception:
        pass
