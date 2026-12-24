"""Direct shell execution for terminal-mode threads — no AI in the loop.

When a thread is in terminal mode (sessions.json entry: "terminal": true),
every email body is a shell command: dispatch runs it through this module and
replies with the raw output + exit code instead of invoking the agent backend.

Each message gets a FRESH /bin/bash shell in the agent workspace (cd does not
persist between messages). Commands run as the daemon's user with its full
privileges — only reachable by the allowlisted sender, the same trust level
as the opencode backend's --auto mode.
"""
import logging
import os
import signal
import subprocess
import time

from core.config import AGENT_CWD, TERMINAL_TIMEOUT

log = logging.getLogger("email-agent")

SHELL_BIN = "/bin/bash"
TIMEOUT = TERMINAL_TIMEOUT          # seconds; config: terminal_timeout
MAX_OUTPUT = 64 * 1024              # head+tail cap on the replied output


def terminal_env():
    """Daemon env plus the usual user-bin locations — launchd hands the
    daemon a minimal PATH, and terminal users expect brew/opencode tools."""
    env = dict(os.environ)
    parts = [p for p in env.get("PATH", "").split(os.pathsep) if p]
    for extra in ("/opt/homebrew/bin", "/opt/homebrew/sbin", "/usr/local/bin",
                  os.path.expanduser("~/.opencode/bin")):
        if extra not in parts:
            parts.append(extra)
    env["PATH"] = os.pathsep.join(parts)
    return env


def cap_output(text, limit=MAX_OUTPUT):
    """(text, truncated): head+tail excerpt when the output exceeds `limit`."""
    text = str(text or "")
    if len(text) <= limit:
        return text, False
    head = (limit * 2) // 3
    tail = limit - head
    omitted = len(text) - limit
    marker = (f"\n... [{omitted:,} characters truncated: head {head:,} "
              f"+ tail {tail:,} kept] ...\n")
    return text[:head] + marker + text[-tail:], True


def _kill_group(proc):
    # the command runs in its own session/group (start_new_session), so one
    # signal takes down the shell AND everything it spawned
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except Exception:
            pass


def run_command(command, cwd=None, timeout=None, stop_event=None):
    """Run `command` in a fresh shell. Returns
    (output, exit_code, timed_out, stopped, truncated).

    stdout+stderr are merged into `output`. A timeout or a set stop_event
    kills the whole process group; whatever output was buffered is still
    collected.
    """
    timeout = int(timeout or TIMEOUT)
    proc = subprocess.Popen(
        [SHELL_BIN, "-c", str(command)],
        cwd=str(cwd or AGENT_CWD), stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, start_new_session=True, env=terminal_env())
    output = ""
    timed_out = stopped = False
    deadline = time.monotonic() + max(1, timeout)
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            if stop_event is not None and stop_event.is_set():
                stopped = True
                break
            try:
                # communicate() is resumable after TimeoutExpired, so polling
                # in small slices keeps a stop request responsive without
                # losing output
                out, _ = proc.communicate(timeout=min(remaining, 0.5))
                output = out or ""
                break
            except subprocess.TimeoutExpired:
                continue
    finally:
        if timed_out or stopped or proc.poll() is None:
            _kill_group(proc)
            try:
                more, _ = proc.communicate(timeout=10)
                output = (output or "") + (more or "")
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    output, _ = proc.communicate(timeout=10)
                except Exception:
                    output = output or ""
    output, truncated = cap_output(output)
    log.info("terminal command: %r -> exit %s%s",
             " ".join(str(command).split())[:200], proc.returncode,
             " (killed)" if timed_out or stopped else "")
    return output, proc.returncode, timed_out, stopped, truncated