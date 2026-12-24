"""Direct shell execution for terminal-mode threads — no AI in the loop.

When a thread is in terminal mode (sessions.json entry: "terminal": true),
every email body is a shell command: dispatch runs it through this module and
replies with the raw output + exit code instead of invoking the agent backend.

Each message gets a FRESH /bin/bash shell in the agent workspace (cd does not
persist between messages). Commands run as the daemon's user with its full
privileges — only reachable by the allowlisted sender, the same trust level
as the opencode backend's --auto mode.

Output capture is BOUNDED IN MEMORY: only the first HEAD and last TAIL bytes
are kept, so a chatty command (`yes`, `cat /dev/zero`) cannot exhaust RAM —
the reply keeps head+tail with a truncation note. A timeout or /stop kills
the whole process group — including background children that outlive the
shell and hold the output pipe open. Limitation: a command can detach
children with setsid; those escape the process-group kill (no cgroups on
macOS) — the timeout still bounds how long the daemon waits; a detached
child can outlive it and leave one blocked reader thread until it exits.
"""
import logging
import os
import subprocess
import threading
import time

from agents import procutil
from core.config import AGENT_CWD, TERMINAL_TIMEOUT

log = logging.getLogger("email-agent")

SHELL_BIN = "/bin/bash"
TIMEOUT = TERMINAL_TIMEOUT          # seconds; config: terminal_timeout
MAX_OUTPUT = 64 * 1024              # head+tail cap on the replied output
_HEAD = MAX_OUTPUT * 2 // 3
_TAIL = MAX_OUTPUT - _HEAD

# environment whitelist: terminal commands must not inherit daemon-env secrets
_ENV_KEYS = ("HOME", "USER", "LOGNAME", "SHELL", "LANG", "LC_ALL", "LC_CTYPE",
             "TMPDIR", "TMP", "TEMP", "SSH_AUTH_SOCK")
_ENV_PATH_EXTRAS = ("/opt/homebrew/bin", "/opt/homebrew/sbin", "/usr/local/bin",
                    os.path.expanduser("~/.opencode/bin"))


def terminal_env():
    """Minimal env for terminal commands: whitelisted non-secret vars plus a
    PATH that includes the usual user-bin locations (launchd gives the daemon
    a minimal PATH, and terminal users expect brew/opencode tools)."""
    env = {k: os.environ[k] for k in _ENV_KEYS if k in os.environ}
    parts = [p for p in os.environ.get("PATH", "").split(os.pathsep) if p]
    for extra in _ENV_PATH_EXTRAS:
        if extra not in parts:
            parts.append(extra)
    env["PATH"] = os.pathsep.join(parts)
    return env


def run_command(command, cwd=None, timeout=None, stop_event=None):
    """Run `command` in a fresh shell. Returns
    (output, exit_code, timed_out, stopped, truncated).

    stdout+stderr are merged into `output` (decoded utf-8/replace, so binary
    output cannot crash the capture). Memory stays bounded: only the first
    _HEAD and last _TAIL bytes are retained while the command runs. The wait
    covers the whole process group, not just the shell: background children
    holding the output pipe open keep the wait alive until they exit or the
    deadline hits — then the whole group is killed and the reply is bounded.
    """
    timeout = int(timeout or TIMEOUT)
    proc = subprocess.Popen(
        [SHELL_BIN, "-c", str(command)],
        cwd=str(cwd or AGENT_CWD), stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        start_new_session=True, env=terminal_env())
    buf = {"total": 0, "head": b"", "tail": b""}
    buf_lock = threading.Lock()

    def reader():
        # bounded capture: first _HEAD bytes + last _TAIL bytes, nothing else
        while True:
            try:
                chunk = proc.stdout.read(65536)
            except (ValueError, OSError):
                break
            if not chunk:
                break
            with buf_lock:
                buf["total"] += len(chunk)
                if len(buf["head"]) < _HEAD:
                    take = min(len(chunk), _HEAD - len(buf["head"]))
                    buf["head"] += chunk[:take]
                    chunk = chunk[take:]
                if chunk:
                    buf["tail"] = (buf["tail"] + chunk)[-_TAIL:]

    reader_thread = threading.Thread(target=reader, daemon=True)
    reader_thread.start()
    timed_out = stopped = False
    deadline = time.monotonic() + max(1, timeout)
    # wait for the whole group: the shell may exit while background children
    # keep the output pipe open — that must not end the wait early
    while reader_thread.is_alive() or proc.poll() is None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            timed_out = True
            break
        if stop_event is not None and stop_event.is_set():
            stopped = True
            break
        time.sleep(0.1)
    if proc.poll() is None or reader_thread.is_alive():
        # deadline/stop hit with the group still alive (or children holding
        # the pipe open after the shell exited): kill the whole group
        procutil.kill_group(proc)
    reader_thread.join(timeout=2)  # bounded: a setsid child may hold the pipe
    if reader_thread.is_alive():
        log.warning("terminal reader still blocked after group kill "
                    "(detached child holds the pipe)")
    with buf_lock:
        total = buf["total"]
        head, tail = buf["head"], buf["tail"]
    omitted = total - (len(head) + len(tail))
    if omitted <= 0:
        raw, truncated = head + tail, False
    else:
        marker = (f"\n... [{omitted:,} bytes truncated: head {len(head):,} "
                  f"+ tail {len(tail):,} kept] ...\n").encode()
        raw, truncated = head + marker + tail, True
    output = raw.decode("utf-8", "replace")
    exit_code = proc.wait()
    log.info("terminal command: %r -> exit %s%s (%d bytes captured)",
             " ".join(str(command).split())[:200], exit_code,
             " (killed)" if timed_out or stopped else "", total)
    return output, exit_code, timed_out, stopped, truncated
