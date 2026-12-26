#!/usr/bin/env python3
"""Admin panel — local dashboard for the email-agent daemon.

Serves a single-page dashboard (admin/index.html) plus small JSON APIs that
read the daemon's state files directly. Everything is behind a password gate:
`panel_password` in config.json (unset/empty → the panel refuses to start);
sign-in sets an HttpOnly session cookie (24 h, in-memory); failed logins are
throttled per IP.

    GET  /login            sign-in page (served instead of the dashboard)
    GET  /favicon.svg      browser icon (public, also used by the login page)
    POST /api/login        {"password": "..."} → session cookie + CSRF token
    POST /api/logout       drop the session
    GET  /                 the dashboard (requires a session)
    GET  /api/csrf         the session's CSRF token (required on mutations)
    GET  /api/status       version, backend, daemon process state, counts
    GET  /api/config       effective config (defaults merged), secrets redacted
    GET  /api/sessions     thread -> session state (terminal flags, status)
    GET  /api/approvals    pending approval requests in approvals/
    GET  /api/daemon       launchd/process state of the daemon
    GET  /api/update/check best-effort latest GitHub release vs. installed
    GET  /api/logs?lines=N tail of the daemon log
    GET  /preview/<path>   sandboxed live preview of workspace files
                           (config preview_root, else agent_cwd)
    POST /api/flags        {"key": value, ...} — whitelisted flags only
    POST /api/daemon/{start,stop,restart}   control the daemon
    POST /api/update       git pull --ff-only + pip install (then restart)

The panel never sends mail and never runs the agent itself. Its mutating
actions are limited to: writing whitelisted flags to config.json (atomic,
0600), starting/stopping/restarting the daemon via launchd (or a detached
loop.py when no service is installed), and applying a git update. Every
mutating POST requires the per-session CSRF token (X-CSRF-Token header).
/preview serves workspace files with a CSP sandbox header — previewed HTML
runs scripts in an isolated origin (no cookies, no panel API access). Binds
127.0.0.1 only unless --host / --tailscale says otherwise.

Usage:
    python admin/panel.py [--port 8760] [--root <project-dir>] [--log <path>]
                          [--tailscale]

`--tailscale` binds to this machine's Tailscale IPv4 instead of loopback, so
the dashboard is reachable from any device on your tailnet (WireGuard-encrypted)
and prints the MagicDNS name when available.

Stdlib only — no dependencies, works with the production venv python.
"""
from __future__ import annotations

import argparse
import hmac
import json
import logging
import os
import secrets
import stat
import subprocess
import sys
import threading
import time
from html import escape as _html_escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

HERE = Path(__file__).resolve().parent
ROOT = Path.cwd()

log = logging.getLogger("admin-panel")
log.setLevel(logging.INFO)  # independent of root config: audit lines always emit

# Mirrors core/config.py DEFAULTS (kept standalone so the panel still works
# when the daemon's own config import would fail validation).
DEFAULTS = {
    "allowed_senders": [],
    "from_address": None,
    "poll_seconds": 10,
    "agent": "qwen",
    "agent_enabled": True,
    "terminal_enabled": True,
    "agent_cwd": "~/email-agent-workspace",
    "permission_mode": "bypass_permissions",
    "qwen_bin": "qwen",
    "qwen_timeout": 900,
    "opencode_bin": "opencode",
    "opencode_model": None,
    "opencode_args": [],
    "opencode_timeout": None,
    "opencode_auto_approve": True,
    "terminal_timeout": 120,
    "max_messages_per_pass": 20,
    "max_send_attempts": 3,
    "model": None,
    "qwen_args": [],
    "log_file": None,
    "progress_updates": "off",
    "progress_batch_events": 5,
    "progress_flush_seconds": 25,
    "ui_labels": True,
    "ui_daemon_address": None,
    "update_check": True,
    "update_check_hours": 24,
    "update_repo": "ep16180/email-to-computer",
    "auto_update": False,
    "signature_suffix": [],
    "agent_approval_mode": "off",
    "terminal_approval_mode": "off",
    "terminal_approval_timeout": 600,
    "approval_tools": ["Bash", "Write", "Edit"],
    "approval_timeout": 600,
    "command_token": None,
    "panel_password": None,    # admin-panel login password (used by the panel
                               # only; the daemon ignores this key)
    "email_images": True,      # daemon: attach validated ```email-image refs
    "preview_root": "",        # /preview endpoint root (default: agent_cwd)
    "panel_url": "",           # URL linked from email footers (informational)
}

# Keys whose values are secrets: the API never returns them raw. The UI gets
# a redacted text placeholder instead (see redact_secret). Extend this tuple
# to redact more keys.
SECRET_KEYS = ("command_token", "panel_password")


def redact_secret(value):
    """Redacted text for a secret value: a fixed mask plus a length hint.

    Never reveals any part of the secret itself — just enough to confirm a
    value is configured (and its length) without exposing it.
    """
    if value is None:
        return None
    text = str(value)
    if not text:
        return ""
    return "•" * 10 + f" ({len(text)} chars)"


# ---------------------------------------------------------------------------
# editable flags: key -> validator (raises ValueError on bad input)
# ---------------------------------------------------------------------------


def _as_bool(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off"):
            return False
    raise ValueError("must be true or false")


def _as_mode(value):
    value = str(value).strip().lower()
    if value not in ("off", "confirm", "strict"):
        raise ValueError("must be one of off/confirm/strict")
    return value


def _as_int(lo, hi):
    def check(value):
        number = int(value)
        if not lo <= number <= hi:
            raise ValueError(f"must be a number between {lo} and {hi}")
        return number
    return check


EDITABLE_FLAGS = {
    "agent_enabled": _as_bool,
    "terminal_enabled": _as_bool,
    "email_images": _as_bool,
    "agent_approval_mode": _as_mode,
    "terminal_approval_mode": _as_mode,
    "terminal_approval_timeout": _as_int(5, 86400),
    "approval_timeout": _as_int(5, 86400),
    "poll_seconds": _as_int(2, 3600),
    "max_messages_per_pass": _as_int(1, 200),
}


# ---------------------------------------------------------------------------
# state readers (pure functions of the project root — easy to test)
# ---------------------------------------------------------------------------


def read_config_file(root):
    """Raw config.json contents ({} when missing/empty; marks parse errors)."""
    path = Path(root) / "config.json"
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text())
    except (json.JSONDecodeError, OSError):
        return {"_parse_error": True}
    return data if isinstance(data, dict) else {}


def config_view(root):
    """Effective config for the UI: defaults merged with the file, secrets
    replaced by redacted text. Secret keys (SECRET_KEYS) are never returned
    raw — only a mask + length hint via redact_secret()."""
    file_cfg = read_config_file(root)
    effective = dict(DEFAULTS)
    for key, value in file_cfg.items():
        if not key.startswith("_") and key in DEFAULTS:
            effective[key] = value
    view = dict(effective)
    view["_from_file"] = sorted(k for k in file_cfg if not k.startswith("_"))
    view["_parse_error"] = bool(file_cfg.get("_parse_error"))
    for key in SECRET_KEYS:
        token = file_cfg.get(key)
        view[key] = redact_secret(token)
        view[key + "_set"] = bool(token)
    return view


def read_sessions(root):
    """Normalized session list (handles legacy bare-id values)."""
    path = Path(root) / "sessions.json"
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text())
    except (json.JSONDecodeError, OSError):
        return [{"error": "sessions.json is not valid JSON"}]
    if not isinstance(data, dict):
        return [{"error": "sessions.json is not an object"}]
    out = []
    for thread, value in data.items():
        info = dict(value) if isinstance(value, dict) else {}
        if not isinstance(value, dict):
            info["session_id"] = str(value or "")
        out.append({
            "thread": str(thread),
            "session_id": str(info.get("session_id", "")),
            "title": str(info.get("title", "")),
            "status": str(info.get("status", "")),
            "terminal": bool(info.get("terminal")),
            "terminal_bare": bool(info.get("terminal_bare")),
            "updated": info.get("updated") or 0,
        })
    out.sort(key=lambda s: -(s["updated"] or 0))
    return out


def read_approvals(root):
    """Pending approval requests (one *.json per request in approvals/)."""
    directory = Path(root) / "approvals"
    out = []
    if not directory.exists():
        return out
    for path in sorted(directory.glob("*.json")):
        try:
            request = json.loads(path.read_text())
        except (json.JSONDecodeError, OSError):
            request = {}
        if not isinstance(request, dict):
            request = {}
        tool_input = request.get("tool_input")
        if not isinstance(tool_input, dict):
            tool_input = {}
        try:
            age = round(time.time() - path.stat().st_mtime)
        except OSError:
            age = 0
        out.append({
            "file": path.name,
            "request_id": str(request.get("request_id") or path.stem),
            "tool_name": str(request.get("tool_name") or "?"),
            "title": str(request.get("title") or ""),
            "session_id": str(request.get("session_id") or ""),
            "command": str(tool_input.get("command") or "")[:400],
            "age_seconds": age,
        })
    return out


def tail_lines(path, count=200, chunk=65536):
    """Last `count` lines of a file, read backwards (bounded memory)."""
    try:
        with open(path, "rb") as handle:
            handle.seek(0, 2)
            position = handle.tell()
            buffer = b""
            while position > 0 and buffer.count(b"\n") <= count:
                read_size = min(chunk, position)
                position -= read_size
                handle.seek(position)
                buffer = handle.read(read_size) + buffer
            lines = buffer.decode("utf-8", "replace").splitlines()
            return lines[-count:]
    except OSError:
        return []


def resolve_log_path(root, explicit=None):
    """Log file to snapshot: --log override, then config log_file, then the
    newest *.log in the project root."""
    if explicit:
        path = Path(explicit).expanduser()
        return path if path.exists() else None
    log_file = read_config_file(root).get("log_file")
    if log_file:
        path = Path(str(log_file)).expanduser()
        if not path.is_absolute():
            path = Path(root) / path
        return path if path.exists() else None
    root = Path(root)
    logs = [p for p in root.glob("*.log") if p.is_file()]
    if not logs:
        return None
    return max(logs, key=lambda p: p.stat().st_mtime)


def daemon_processes(root):
    """loop.py processes with their working directory (best effort)."""
    processes = []
    try:
        result = subprocess.run(["pgrep", "-f", "loop.py"],
                                capture_output=True, text=True, timeout=5)
        pids = result.stdout.split()
    except (OSError, subprocess.TimeoutExpired):
        return processes
    real_root = os.path.realpath(str(root))
    for pid in pids:
        if not pid.isdigit():
            continue
        cwd = ""
        try:
            info = subprocess.run(["lsof", "-a", "-p", pid, "-d", "cwd", "-Fn"],
                                  capture_output=True, text=True, timeout=5)
            for line in info.stdout.splitlines():
                if line.startswith("n"):
                    cwd = line[1:]
                    break
        except (OSError, subprocess.TimeoutExpired):
            pass
        processes.append({
            "pid": int(pid),
            "cwd": cwd,
            "is_this_install": bool(cwd)
            and os.path.realpath(cwd) == real_root,
        })
    return processes


def build_status(root, log_path=None):
    root = Path(root)
    version_file = root / "VERSION"
    try:
        version = version_file.read_text().strip() if version_file.exists() else "?"
    except OSError:
        version = "?"
    cfg = read_config_file(root)
    processes = daemon_processes(root)
    here = [p for p in processes if p["is_this_install"]]
    loaded = _service_loaded()
    return {
        "version": version,
        "backend": str(cfg.get("agent", DEFAULTS["agent"])),
        "agent_cwd": str(cfg.get("agent_cwd", DEFAULTS["agent_cwd"])),
        "daemon_running": bool(here) or loaded,
        "other_loop_processes": [p for p in processes if not p["is_this_install"]],
        "processes": processes,
        "daemon": {
            "service_label": SERVICE_LABEL,
            "plist_exists": _plist_path().exists(),
            "service_loaded": loaded,
            "running": bool(here) or loaded,
            "pids": [p["pid"] for p in here],
        },
        "counts": {
            "sessions": len(read_sessions(root)),
            "approvals": len(read_approvals(root)),
        },
        "log_path": str(log_path) if log_path else None,
        "server_time": time.time(),
    }


_flags_lock = threading.Lock()


def write_flags(root, patch):
    """Validate + apply an /api/flags patch to config.json (atomic, 0600).
    Returns (changes, error). Locked: concurrent writers must not interleave
    the read-modify-write (ThreadingHTTPServer serves requests in threads)."""
    if not isinstance(patch, dict) or not patch:
        return {}, "body must be a non-empty JSON object"
    with _flags_lock:
        return _write_flags_unlocked(root, patch)


def _write_flags_unlocked(root, patch):
    path = Path(root) / "config.json"
    current = read_config_file(root)
    if current.get("_parse_error"):
        return {}, "config.json is not valid JSON; fix it before editing flags"
    changes = {}
    for key, value in patch.items():
        validator = EDITABLE_FLAGS.get(key)
        if validator is None:
            return {}, f"{key!r} is not an editable flag"
        try:
            changes[key] = validator(value)
        except (TypeError, ValueError) as exc:
            return {}, f"{key}: {exc}"
    updated = dict(current)
    for key, value in changes.items():
        log.info("config flag: %s: %r -> %r", key,
                 current.get(key, DEFAULTS.get(key)), value)
    updated.update(changes)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump(updated, handle, indent=2)
        handle.write("\n")
    os.replace(tmp, path)
    return changes, None


# ---------------------------------------------------------------------------
# daemon control + update
#
# These are the only mutating system actions the panel offers. They prefer
# launchd (the daemon's supervisor) and fall back to a detached loop.py
# process when no service plist is installed. Every action is dry-runnable
# (returns the planned commands without executing) so tests can verify the
# logic without ever starting the daemon.
# ---------------------------------------------------------------------------

SERVICE_LABEL = "com.user.email-agent"


def _uid():
    try:
        return os.getuid()
    except AttributeError:
        return 501


def _plist_path():
    return Path.home() / "Library" / "LaunchAgents" / f"{SERVICE_LABEL}.plist"


def _run(cmd, cwd=None, timeout=30):
    """subprocess.run that returns None instead of raising on OSError."""
    try:
        return subprocess.run(cmd, capture_output=True, text=True,
                              timeout=timeout, cwd=cwd)
    except (OSError, subprocess.TimeoutExpired):
        return None


def _service_pid():
    """PID of the launchd-managed daemon (from `launchctl print`), or None."""
    result = _run(["launchctl", "print", f"gui/{_uid()}/{SERVICE_LABEL}"],
                  timeout=10)
    if not result or result.returncode != 0:
        return None
    for line in (result.stdout or "").splitlines():
        line = line.strip()
        if line.startswith("pid = "):
            try:
                return int(line.split("=", 1)[1].strip())
            except ValueError:
                return None
    return None


def _service_loaded():
    """True when the launchd service is loaded in this user's gui domain."""
    result = _run(["launchctl", "print", f"gui/{_uid()}/{SERVICE_LABEL}"])
    return bool(result) and result.returncode == 0


def _loop_pids(root):
    return [p["pid"] for p in daemon_processes(root) if p["is_this_install"]]


def daemon_status(root):
    root = Path(root)
    pids = _loop_pids(root)
    loaded = _service_loaded()
    return {
        "service_label": SERVICE_LABEL,
        "plist_exists": _plist_path().exists(),
        "service_loaded": loaded,
        "running": bool(pids) or loaded,
        "pids": pids,
    }


def _spawn_loop(root):
    """Fallback start (no launchd plist): run loop.py detached in its own
    session so it survives, logging to agent.log like the service does."""
    root = Path(root)
    py = root / ".venv" / "bin" / "python"
    if not py.exists():
        py = Path(sys.executable)
    env = dict(os.environ)
    env["PATH"] = (f"{Path.home()}/.opencode/bin:/opt/homebrew/bin:"
                   f"/usr/local/bin:/usr/bin:/bin")
    with open(root / "agent.log", "ab") as log:
        subprocess.Popen([str(py), "loop.py"], cwd=str(root), env=env,
                         stdout=log, stderr=log, start_new_session=True)


def _kill_pids(pids):
    for pid in pids:
        try:
            os.kill(pid, 15)  # SIGTERM: the daemon has cleanup to do
        except OSError:
            pass


def run_daemon_action(action, root, dry_run=False):
    """start / stop / restart the daemon. Returns (ok, message, planned).

    `planned` is the list of commands that would run (or did run); with
    dry_run=True nothing is executed. launchd is preferred; a detached
    loop.py process is the fallback when no service plist exists.
    """
    root = Path(root)
    if action not in ("start", "stop", "restart"):
        return False, f"unknown action {action!r}", []
    domain = f"gui/{_uid()}"
    target = f"{domain}/{SERVICE_LABEL}"
    plist = _plist_path()
    running = bool(_loop_pids(root)) or _service_loaded()

    if action == "start" and running:
        return True, "daemon already running", []

    # ---- plan ----
    if action == "start":
        mode = "launchd" if plist.exists() else "process"
        planned = ([["launchctl", "bootstrap", domain, str(plist)]]
                   if mode == "launchd" else [["spawn", "loop.py"]])
    elif action == "stop":
        mode, planned = "launchd", [["launchctl", "bootout", target]]
    else:  # restart
        if _service_loaded():
            mode = "launchd"
            planned = [["launchctl", "kickstart", "-k", target]]
        elif plist.exists():
            # service is known NOT loaded here: a bootout would fail (and
            # abort the restart before bootstrap), so bootstrap directly
            mode = "launchd"
            planned = [["launchctl", "bootstrap", domain, str(plist)]]
        else:
            mode = "process"
            planned = [["kill", "loop.py"], ["spawn", "loop.py"]]

    if dry_run:
        return True, "dry-run", planned

    # ---- process fallback ----
    if mode == "process":
        if action == "stop":
            # unreachable via the planner (stop is always launchd mode, whose
            # post-bootout sweep covers the no-plist case); defensive only:
            # kill, verify, never spawn, on a stop
            pids = _loop_pids(root)
            _kill_pids(pids)
            time.sleep(0.5)
            if _loop_pids(root):
                return False, ("stop issued but a fallback process survived "
                               "SIGTERM"), planned
            return True, ("stopped" if pids else "not running"), planned
        _kill_pids(_loop_pids(root))
        time.sleep(1)
        # recheck before spawning: an old process that resisted SIGTERM must
        # not be joined by a second daemon (duplicate mailbox polling)
        survivors = _loop_pids(root)
        if survivors:
            return False, ("aborted: daemon process(es) survived SIGTERM "
                           f"({', '.join(map(str, survivors))}) — stop them "
                           "before retrying"), planned
        try:
            _spawn_loop(root)
        except OSError as exc:
            return False, f"spawn failed: {exc}", planned
        time.sleep(1)
        word = "started" if action == "start" else "restarted"
        ok = bool(_loop_pids(root))
        return ok, (word if ok else f"{word}; not detected yet — check agent.log"), planned

    # ---- restart safety: never leave a second daemon behind ----
    # Two loop.py instances double-poll the mailbox and send duplicate
    # replies. Before a launchd restart, terminate any daemon process that
    # launchd does not own (a leftover process-mode fallback, or a stray
    # while the service is loaded) and abort if any survive SIGTERM.
    if action == "restart":
        managed = _service_pid() if _service_loaded() else None
        strays = [p for p in _loop_pids(root) if p != managed]
        if strays:
            _kill_pids(strays)
            time.sleep(1)
            still = [p for p in _loop_pids(root) if p != managed]
            if still:
                return False, ("restart aborted: daemon process(es) "
                               f"survived SIGTERM ({', '.join(map(str, still))})"
                               " — stop them before restarting"), planned

    # ---- launchd ----
    for cmd in planned:
        result = _run(cmd, timeout=30)
        if result is None:
            return False, f"{' '.join(cmd)} failed to run", planned
        if result.returncode != 0 and action != "stop":
            # bootout of an already-unloaded service is expected; anything
            # else on start/restart is a real failure
            err = (result.stderr or result.stdout).strip()[:160]
            return False, f"{' '.join(cmd)}: {err}", planned
    if action == "stop":
        time.sleep(0.5)
        _kill_pids(_loop_pids(root))  # belt-and-braces after bootout
        time.sleep(0.5)
        if _loop_pids(root) or _service_loaded():
            return False, ("stop issued but the daemon is still detected — "
                           "check agent.log / panel log"), planned
        return True, "stopped", planned
    time.sleep(1)
    if action == "start":
        ok = bool(_loop_pids(root)) or _service_loaded()
        return ok, ("started" if ok else "start issued; not detected yet — check agent.log"), planned
    return True, "restarted", planned


# ---------------------------------------------------------------------------
# update (mirrors core/version.py: clean-tree guard, ff-only pull, deps)
# ---------------------------------------------------------------------------


def _update_repo(root):
    return str(read_config_file(root).get("update_repo")
               or "ep16180/email-to-computer")


def _version_key(text):
    nums = []
    for piece in str(text or "").strip().lstrip("vV").split("-")[0].split("."):
        if not piece.isdigit():
            return None
        nums.append(int(piece))
    return tuple(nums) if nums else None


def check_latest_release(root, timeout=8):
    """Best-effort: (current, latest, available) against the GitHub releases
    feed. `available` is None when the check or comparison fails (offline)."""
    import urllib.request
    current, latest = None, None
    version_file = Path(root) / "VERSION"
    if version_file.exists():
        current = version_file.read_text().strip() or None
    try:
        request = urllib.request.Request(
            f"https://api.github.com/repos/{_update_repo(root)}/releases/latest",
            headers={"User-Agent": "admin-panel",
                     "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            latest = str(json.loads(response.read().decode())
                         .get("tag_name") or "").strip() or None
    except Exception:
        latest = None
    available = None
    if latest and current:
        key_new, key_cur = _version_key(latest), _version_key(current)
        if key_new and key_cur:
            available = key_new > key_cur
    return {"current": current, "latest": latest, "available": available,
            "repo": _update_repo(root)}


def run_update(root, dry_run=False):
    """Apply an update in place: clean-tree guard, `git pull --ff-only`,
    then pip install of the updated requirements.txt with the daemon's venv.
    Returns (ok, message, planned). The daemon must be restarted to run the
    new code (the panel's Restart button, or launchd KeepAlive)."""
    root = Path(root)
    venv_py = root / ".venv" / "bin" / "python"
    if not venv_py.exists():
        venv_py = Path(sys.executable)
    requirements = root / "requirements.txt"
    planned = [
        ["git", "-C", str(root), "status", "--porcelain"],
        ["git", "-C", str(root), "pull", "--ff-only"],
    ]
    if requirements.exists():
        planned.append([str(venv_py), "-m", "pip", "install", "-q",
                        "-r", str(requirements)])
    if dry_run:
        return True, "dry-run", planned

    status = _run(planned[0], timeout=30)
    if status is None:
        return False, "git is not available", planned
    if status.stdout.strip():
        return False, ("working tree not clean; refusing to update "
                       "(commit or stash local changes first)"), planned
    pull = _run(planned[1], timeout=120)
    if pull is None or pull.returncode != 0:
        err = (pull.stderr or pull.stdout).strip()[:200] if pull else "git failed"
        return False, f"git pull failed: {err}", planned
    changed = "Already up to date" not in (pull.stdout or "")
    if requirements.exists():
        pip = _run(planned[2], timeout=600)
        if pip is None or pip.returncode != 0:
            err = (pip.stderr or pip.stdout).strip()[:200] if pip else "pip failed"
            return False, f"pip install failed: {err}", planned
    message = ("updated — restart the daemon to apply" if changed
               else "already up to date")
    return True, message, planned


def tailscale_ipv4():
    """This machine's Tailscale IPv4, or None when Tailscale is unavailable.

    Tries the `tailscale` CLI from PATH first, then the macOS app bundle.
    """
    candidates = (["tailscale"],
                  ["/Applications/Tailscale.app/Contents/MacOS/Tailscale"])
    for base in candidates:
        try:
            result = subprocess.run(base + ["ip", "-4"],
                                    capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if result.returncode != 0:
            continue
        for token in result.stdout.split():
            if token.count(".") == 3 and token.replace(".", "").isdigit():
                return token
    return None


def tailscale_dns_name():
    """MagicDNS name of this node (without the trailing dot), or None."""
    candidates = (["tailscale"],
                  ["/Applications/Tailscale.app/Contents/MacOS/Tailscale"])
    for base in candidates:
        try:
            result = subprocess.run(base + ["status", "--self", "--json"],
                                    capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if result.returncode != 0:
            continue
        try:
            data = json.loads(result.stdout)
            name = str(data.get("Self", {}).get("DNSName", "")).rstrip(".")
        except (json.JSONDecodeError, AttributeError):
            continue
        if name:
            return name
    return None


# ---------------------------------------------------------------------------
# password gate
#
# Every page and API call requires a session; sign-in sets an HttpOnly,
# SameSite=Lax cookie. Fail-closed: the panel refuses to start when
# `panel_password` is unset/empty in config.json, and login always fails
# when no password is configured. Sessions live in memory only — restarting
# the panel signs everyone out.
# ---------------------------------------------------------------------------

SESSION_COOKIE = "panel_session"
SESSION_TTL = 86400           # seconds: cookie Max-Age + server-side expiry
LOGIN_MAX_BODY = 4096
THROTTLE_LIMIT = 8            # failures per IP ...
THROTTLE_WINDOW = 60          # ... before a 60s cooldown kicks in

_sessions_lock = threading.Lock()
_sessions = {}                # token -> {"issued": ts, "csrf": token}
_throttle_lock = threading.Lock()
_failures = {}                # ip -> [count, last_ts]


def cookie_value(header, name):
    """Value of `name` in a Cookie header string, or None."""
    for part in (header or "").split(";"):
        if "=" in part:
            key, value = part.split("=", 1)
            if key.strip() == name:
                return value.strip()
    return None


def issue_session():
    token = secrets.token_urlsafe(32)
    now = time.time()
    with _sessions_lock:
        expired = [t for t, rec in _sessions.items()
                   if now - rec["issued"] > SESSION_TTL]
        for old in expired:
            del _sessions[old]
        # every session carries its own CSRF token: mutating POSTs must echo
        # it back in an X-CSRF-Token header. A sandboxed preview iframe can
        # neither read it (opaque origin) nor set custom headers without a
        # preflight, so it can never forge a state-changing request.
        _sessions[token] = {"issued": now, "csrf": secrets.token_urlsafe(24)}
    return token


def _session_record(token):
    """The session's record when valid, else None (expired entries dropped)."""
    if not token:
        return None
    with _sessions_lock:
        rec = _sessions.get(token)
        if rec is None:
            return None
        if time.time() - rec["issued"] > SESSION_TTL:
            del _sessions[token]
            return None
        return rec


def session_valid(token):
    return _session_record(token) is not None


def session_csrf(token):
    rec = _session_record(token)
    return rec["csrf"] if rec else ""


def csrf_ok(token, provided):
    """Timing-safe check of a request's X-CSRF-Token against the session's.
    Compared as UTF-8 bytes: compare_digest rejects non-ASCII str operands
    (a crafted header would raise TypeError instead of getting a clean 403)."""
    rec = _session_record(token)
    if not rec or not provided:
        return False
    return hmac.compare_digest(rec["csrf"].encode("utf-8"),
                               str(provided).encode("utf-8"))


def drop_session(token):
    with _sessions_lock:
        _sessions.pop(token, None)


def panel_password(root):
    """Configured panel password (stripped), or '' when unset/empty."""
    value = read_config_file(root).get("panel_password")
    return str(value).strip() if value else ""


def check_password(expected, provided):
    """Timing-safe comparison. Empty expected never matches (fail closed);
    the provided value is stripped so paste artifacts don't lock anyone out.
    Compared as UTF-8 bytes: compare_digest rejects non-ASCII str operands."""
    if not expected:
        return False
    return hmac.compare_digest(expected.encode("utf-8"),
                               str(provided or "").strip().encode("utf-8"))


def login_throttled(ip, now=None):
    now = now if now is not None else time.time()
    with _throttle_lock:
        stale = [k for k, (_, ts) in _failures.items() if now - ts > 3600]
        for key in stale:
            del _failures[key]
        record = _failures.get(ip)
        return bool(record) and record[0] >= THROTTLE_LIMIT \
            and now - record[1] < THROTTLE_WINDOW


def note_login_failure(ip):
    now = time.time()
    with _throttle_lock:
        record = _failures.get(ip)
        if record:
            record[0] += 1
            record[1] = now
        else:
            _failures[ip] = [1, now]


def clear_login_failures(ip):
    with _throttle_lock:
        _failures.pop(ip, None)


def session_cookie(token):
    return (f"{SESSION_COOKIE}={token}; Path=/; HttpOnly; "
            f"SameSite=Lax; Max-Age={SESSION_TTL}")


def cleared_cookie():
    return (f"{SESSION_COOKIE}=; Path=/; HttpOnly; "
            f"SameSite=Lax; Max-Age=0")


# ---------------------------------------------------------------------------
# project preview (/preview)
#
# Serves files from the agent workspace (config preview_root, else agent_cwd)
# so HTML projects can be viewed live in the dashboard. Every response is
# CSP-sandboxed: previewed HTML runs with scripts allowed but in an opaque
# origin — no cookies, no panel API access (credentialed fetches fail), no
# top navigation, no form submission. Path containment is enforced after
# resolve(), so symlink escapes are rejected too. Read-only: no upload, no
# write, no delete.
# ---------------------------------------------------------------------------

PREVIEW_MAX_FILE = 10 * 1024 * 1024
PREVIEW_LIST_LIMIT = 2000
PREVIEW_CSP = "sandbox allow-scripts"
PREVIEW_MIME_TYPES = {
    ".html": "text/html",
    ".htm": "text/html",
    ".css": "text/css",
    ".js": "text/javascript",
    ".mjs": "text/javascript",
    ".json": "application/json",
    ".txt": "text/plain",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".pdf": "application/pdf",
}


def _preview_content_type(name):
    """Return a fixed MIME type for a preview filename, never request text."""
    return PREVIEW_MIME_TYPES.get(Path(name).suffix.lower(),
                                  "application/octet-stream")


def preview_base(root):
    """Directory /preview serves: config preview_root, else the agent
    workspace (agent_cwd). Resolved; None when missing or not a directory.
    RuntimeError is caught too: Path.resolve() raises it on symlink loops."""
    cfg = read_config_file(root)
    value = str(cfg.get("preview_root") or "").strip()
    if not value:
        value = str(cfg.get("agent_cwd") or "~/email-agent-workspace")
    try:
        path = Path(value).expanduser().resolve()
    except (OSError, ValueError, RuntimeError):
        return None
    return path if path.is_dir() else None


_preview_pins = {}       # project root str -> (base_path, base_fd)
_preview_pins_lock = threading.Lock()


def _pin_directory(resolved):
    """Pin an already-resolved absolute path as a directory fd: component-
    safe walk from "/" with O_NOFOLLOW over every component of the resolved
    path (a component swapped to a symlink after resolution fails the pin),
    then an inode verification (fstat vs lstat) that the fd IS the path.
    Raises OSError/ValueError/RuntimeError on failure; returns the fd."""
    parts = resolved.parts
    if len(parts) < 2:
        raise ValueError("cannot pin a degenerate path")
    slash_fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        fd = _walk_from_fd(slash_fd, parts[1:])
    finally:
        os.close(slash_fd)
    try:
        st_fd = os.fstat(fd)
        st_path = os.lstat(str(resolved))
        identity_ok = ((st_fd.st_dev, st_fd.st_ino)
                       == (st_path.st_dev, st_path.st_ino))
    except BaseException:
        # the path vanished (or stat failed) between walk and verification:
        # the fd must be closed on EVERY failure path, never leaked
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    if not identity_ok:
        try:
            os.close(fd)
        except OSError:
            pass
        raise OSError("root identity changed during pin")
    return fd


def init_preview_root(root, force=False):
    """(Re-)pin the preview root for `root` — the ONLY place a pin is
    established. main() calls this at startup (the trusted moment);
    preview_base_pair() falls back to it for library/test callers.

    Idempotent under a lock for SUCCESSFUL pins (concurrent callers share
    one pin; no duplicate fds). FAIL CLOSED: a missing/unopenable root
    caches (None, None) and /preview stays disabled — the next EXPLICIT
    init call retries (force=True always re-pins).
    NOTE: pins are per-process — after changing preview_root in
    config.json, RESTART the panel to re-pin (the pin anchors the inode the
    startup state had, by design)."""
    key = str(root)
    with _preview_pins_lock:
        cached = _preview_pins.get(key)
        if cached is not None and cached[1] is not None and not force:
            return cached  # a successful pin exists: idempotent
        if force and cached and cached[1] is not None:
            try:
                os.close(cached[1])
            except OSError:
                pass
            _preview_pins.pop(key, None)
        path = preview_base(root)
        if path is None:
            _preview_pins[key] = (None, None)
            return (None, None)
        try:
            fd = _pin_directory(path)
        except (OSError, RuntimeError, ValueError) as exc:
            log.warning("preview root pin failed (%s); /preview is disabled "
                        "until re-init", exc)
            _preview_pins[key] = (None, None)
            return (None, None)
        cached = (path, fd)
        _preview_pins[key] = cached
        return cached


def preview_base_pair(root):
    """(base_path, pinned_fd) for the preview root, or (None, None).

    The directory fd is pinned ONCE per project root and held for the
    process lifetime: a later rename/symlink swap of the configured path
    cannot redirect the preview walk, because every open is anchored to the
    pinned inode (dir_fd), not to the mutable path. Restarting the panel
    re-pins."""
    cached = _preview_pins.get(str(root))
    if cached is not None:
        return cached
    return init_preview_root(root)


def resolve_preview_path(base, rel):
    """(Path, None) when `rel` resolves inside base; (None, reason) otherwise.
    resolve() follows symlinks, so the containment check rejects any target
    outside base — including '..' walks and symlink escapes."""
    if "\x00" in rel:
        return None, "invalid path"
    try:
        candidate = (base / rel).resolve()
    except (OSError, ValueError, RuntimeError):
        # RuntimeError: Path.resolve() raises it on symlink loops
        return None, "invalid path"
    if candidate != base and not candidate.is_relative_to(base):
        return None, "path escapes the preview root"
    return candidate, None


def _walk_from_fd(root_fd, parts):
    """openat-style walk from an ALREADY-OPEN directory fd: every component
    is opened relative to the previous fd with O_NOFOLLOW, so a symlink
    swapped in ANY position of the path fails the open instead of being
    followed. The root fd is never closed here (it is pinned); intermediate
    fds are closed on success and failure; the returned final fd belongs to
    the caller."""
    # Validate at this boundary as well as in the HTTP handler. Each component
    # must be a single, ordinary name; never turn this helper into a general
    # path join for callers that have not performed their own validation.
    if not isinstance(parts, (list, tuple)) or not parts:
        raise ValueError("invalid path components")
    for part in parts:
        if (not isinstance(part, str) or not part
                or part in (".", "..")
                or "/" in part or "\\" in part or "\x00" in part
                or os.path.isabs(part) or os.path.splitdrive(part)[0]):
            raise ValueError("invalid path component")
    owned = []
    current = root_fd
    try:
        for part in parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY,
                            dir_fd=current)
            owned.append(child)
            current = child
        final = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW, dir_fd=current)
        return final
    finally:
        for fd in owned:
            try:
                os.close(fd)
            except OSError:
                pass


def _entry_kind(st, name):
    """("dir"|"link"|suffix-kind, size) from an lstat result — symlinks are
    MARKED, never followed: a listing must not disclose the type/size of an
    outside symlink target (clicking one is rejected by the walk anyway)."""
    mode = st.st_mode
    if stat.S_ISLNK(mode):
        return ("link", 0)
    if stat.S_ISDIR(mode):
        return ("dir", 0)
    if stat.S_ISREG(mode):
        return (Path(name).suffix.lstrip(".").lower() or "file", st.st_size)
    return ("file", 0)


def _preview_listing_entries(fd):
    """[(name, kind, size)] for a directory fd — dirs first, case-insensitive,
    dotfiles skipped, symlinks marked (not followed). None when the fd
    cannot be listed."""
    try:
        names = os.listdir(fd)
    except OSError:
        return None
    entries = []
    for name in names:
        if name.startswith("."):
            continue
        try:
            st = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except OSError:
            continue
        kind, size = _entry_kind(st, name)
        entries.append((name, kind, size))
    entries.sort(key=lambda e: (e[1] != "dir", e[0].lower()))
    return entries


def _render_listing(rel, entries):
    """Static HTML listing for `rel` (a base-relative path, "." = root) from
    pre-sorted (name, kind, size) entries. No scripts."""
    def esc(text):
        return _html_escape(str(text))

    rel_parts = [p for p in rel.split("/") if p and p != "."]
    rows = []
    if rel_parts:
        parent = str(Path(rel).parent)
        up = "/preview/" + "/".join(quote(seg) for seg in parent.split("/") if seg)
        rows.append(f'<li><a href="{up or "/preview/"}">↑ ..</a></li>')
    shown = 0
    for name, kind, size in entries:
        shown += 1
        if shown > PREVIEW_LIST_LIMIT:
            rows.append('<li class="muted">… more entries omitted</li>')
            break
        href = "/preview/" + "/".join(quote(seg) for seg in rel_parts + [name])
        if kind == "dir":
            meta = '<span class="t">dir</span>'
        elif kind == "link":
            meta = '<span class="t">link</span>'
        else:
            meta = (f'<span class="t">{esc(kind)}</span>'
                    f'<span class="s">{size:,} B</span>')
        rows.append(f'<li><a href="{href}">{esc(name)}</a>{meta}</li>')
    if not rows:
        rows.append('<li class="muted">(empty)</li>')
    where = esc(rel) if rel_parts else "/"
    return (
        '<!doctype html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width">'
        '<title>preview: ' + where + '</title><style>'
        'body{font:13px/1.6 ui-monospace,SFMono-Regular,Menlo,monospace;'
        'color:#1d1d1f;background:#f5f5f7;margin:0;padding:16px}'
        'h1{font-size:13px;font-weight:600;color:#6e6e73;margin:0 0 12px}'
        'ul{list-style:none;margin:0;padding:0}'
        'li{padding:4px 0;border-bottom:1px solid #e8e8ed;display:flex;'
        'gap:10px;align-items:baseline}'
        'a{color:#0066cc;text-decoration:none}a:hover{text-decoration:underline}'
        '.t{color:#86868b;font-size:11px;margin-left:auto}'
        '.s{color:#86868b;font-size:11px;min-width:70px;text-align:right}'
        '.muted{color:#86868b}'
        '</style></head><body>'
        '<h1>preview: ' + where + '</h1><ul>' + "".join(rows) + '</ul>'
        '</body></html>')


def render_preview_listing(base, target):
    """Path-based listing builder (kept for tests/standalone use); the
    request handler builds entries from the PINNED directory fd instead."""
    rel = str(target.relative_to(base))
    try:
        children = sorted(target.iterdir(),
                          key=lambda p: (not p.is_dir(), p.name.lower()))
    except OSError:
        children = []
    entries = []
    for child in children:
        if child.name.startswith("."):
            continue
        try:
            st = child.lstat()  # symlinks are marked, never followed
        except OSError:
            continue
        kind, size = _entry_kind(st, child.name)
        entries.append((child.name, kind, size))
    entries.sort(key=lambda e: (e[1] != "dir", e[0].lower()))
    return _render_listing(rel, entries)


def _preview_headers():
    return [("Content-Security-Policy", PREVIEW_CSP),
            ("X-Content-Type-Options", "nosniff"),
            ("Referrer-Policy", "no-referrer")]


# ---------------------------------------------------------------------------
# HTTP server
# ---------------------------------------------------------------------------


def _validated_header(name, value):
    """Return a header pair safe for BaseHTTPRequestHandler.

    Reject line breaks instead of trying to sanitize them: silently changing a
    header value can change its meaning. Header names also reject whitespace,
    colons, and control characters.
    """
    if (not isinstance(name, str) or not name
            or ":" in name
            or any(ord(c) <= 32 or ord(c) == 127 for c in name)):
        raise ValueError("invalid HTTP header name")
    value = str(value)
    if "\r" in value or "\n" in value:
        raise ValueError("invalid HTTP header value")
    return name, value


class PanelHandler(BaseHTTPRequestHandler):
    root = ROOT
    log_path_override = None

    # keep the panel quiet in the terminal
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, content_type="application/json",
              extra_headers=()):
        if isinstance(body, str):
            body = body.encode()
        # Validate before writing the status line or any headers. In particular,
        # never allow a future caller to inject CR/LF through content_type or
        # an extra header.
        content_type = _validated_header(
            "Content-Type", f"{content_type}; charset=utf-8")[1]
        validated_extra = [_validated_header(name, value)
                           for name, value in extra_headers]
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for name, value in validated_extra:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj))

    def _cookie(self, name):
        return cookie_value(self.headers.get("Cookie"), name)

    def _client_ip(self):
        return self.client_address[0] if self.client_address else "?"

    def _authenticated(self):
        return session_valid(self._cookie(SESSION_COOKIE))

    def _read_body(self, limit):
        """JSON body up to `limit` bytes; returns (obj, error_response)."""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > limit:
            return None, ({"error": f"body must be 1..{limit} bytes"}, 400)
        try:
            return json.loads(self.rfile.read(length)), None
        except json.JSONDecodeError:
            return None, ({"error": "body must be JSON"}, 400)

    def _handle_login(self):
        ip = self._client_ip()
        if login_throttled(ip):
            log.info("login THROTTLED for %s", ip)
            self._json({"error": "too many attempts — wait 60 seconds"}, 429)
            return
        body, err = self._read_body(LOGIN_MAX_BODY)
        if err:
            self._json(*err)
            return
        expected = panel_password(self.root)
        if not expected:
            # fail closed: no configured password means nobody can log in
            self._json({"error": "panel_password is not set in config.json"},
                       503)
            return
        provided = body.get("password") if isinstance(body, dict) else None
        if not check_password(expected, provided):
            note_login_failure(ip)
            log.info("login FAILED for %s", ip)
            self._json({"error": "wrong password"}, 401)
            return
        clear_login_failures(ip)
        log.info("login OK for %s", ip)
        token = issue_session()
        self._send(200, json.dumps({"ok": True, "csrf": session_csrf(token)}),
                   extra_headers=[("Set-Cookie", session_cookie(token))])

    def _preview_error(self, code, message):
        """Browser-facing error page for /preview (never JSON: this route is
        loaded inside an iframe)."""
        body = ('<!doctype html><html><head><meta charset="utf-8"><title>preview</title>'
                '<style>body{font:13px/1.6 ui-monospace,Menlo,monospace;color:#1d1d1f;'
                'background:#f5f5f7;padding:24px}</style></head><body><p>'
                + _html_escape(str(message)) + '</p></body></html>')
        self._send(code, body, "text/html",
                   extra_headers=_preview_headers())

    def _handle_preview(self):
        ip = self._client_ip()
        base, base_fd = preview_base_pair(self.root)
        if base is None or base_fd is None:
            self._preview_error(404, "preview root not configured or missing")
            return
        route = urlparse(self.path)
        rel = unquote(route.path[len("/preview"):])
        if len(rel) > 4096 or "\x00" in rel:
            self._preview_error(404, "invalid path")
            return
        parts = [p for p in rel.split("/") if p and p != "."]
        if ".." in parts:
            log.info("preview %r REJECTED (escapes) from %s", rel[:200], ip)
            self._preview_error(403, "path escapes the preview root")
            return
        if len(parts) > 64:
            self._preview_error(404, "path too deep")
            return
        # component-safe walk from the PINNED root fd: a symlink swapped in
        # anywhere along the path (including the root directory itself)
        # cannot redirect the walk — every open is anchored to the inode
        try:
            if parts:
                fd = _walk_from_fd(base_fd, parts)
                own_fd = True
            else:
                fd = base_fd      # pinned root fd — must NOT be closed here
                own_fd = False
        except (OSError, ValueError, RuntimeError) as exc:
            log.info("preview %r REJECTED (%s) from %s", rel[:200], exc, ip)
            self._preview_error(404, "not found")
            return
        try:
            st = os.fstat(fd)
            if stat.S_ISDIR(st.st_mode):
                # %r: the path comes from a URL — never log it with %s (a
                # newline in it would forge log lines)
                log.info("preview listing %r from %s", rel[:200] or "/", ip)
                entries = _preview_listing_entries(fd)
                if entries is None:
                    self._preview_error(404, "not found")
                    return
                self._send(200, _render_listing("/".join(parts) or ".",
                                                entries),
                           "text/html", extra_headers=_preview_headers())
                return
            if not stat.S_ISREG(st.st_mode):
                self._preview_error(404, "not found")
                return
            if st.st_size > PREVIEW_MAX_FILE:
                self._preview_error(413, "file exceeds the preview size limit "
                                         f"({PREVIEW_MAX_FILE // (1024 * 1024)} MB)")
                return
            # chunked read with the cap rechecked DURING the read (a file
            # growing after fstat cannot slip an unbounded read past us)
            chunks, total = [], 0
            while True:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > PREVIEW_MAX_FILE:
                    self._preview_error(413, "file exceeds the preview size "
                                             "limit")
                    return
                chunks.append(chunk)
            data = b"".join(chunks)
        except OSError as exc:
            log.info("preview %r read failed (%s) from %s", rel[:200], exc, ip)
            self._preview_error(404, "not found")
            return
        finally:
            if own_fd:
                os.close(fd)
        name = parts[-1] if parts else ""
        ctype = _preview_content_type(name)
        log.info("preview %r from %s: %s (%d bytes)", rel[:200] or "/", ip,
                 ctype, total)
        self._send(200, data, ctype, extra_headers=_preview_headers())

    def do_GET(self):
        parsed = urlparse(self.path)
        route = parsed.path
        try:
            if route == "/favicon.svg":
                self._send(200, (HERE / "browser.svg").read_bytes(),
                           "image/svg+xml")
            elif route == "/login":
                self._send(200, (HERE / "login.html").read_bytes(),
                           "text/html")
            elif not self._authenticated():
                # the dashboard itself is never served unauthenticated —
                # only the login page (JSON 401s for API callers)
                if route in ("/", "/index.html"):
                    self._send(200, (HERE / "login.html").read_bytes(),
                               "text/html")
                else:
                    self._json({"error": "authentication required"}, 401)
            elif route in ("/", "/index.html"):
                html = (HERE / "index.html").read_bytes()
                self._send(200, html, "text/html")
            elif route == "/api/csrf":
                self._json({"csrf": session_csrf(self._cookie(SESSION_COOKIE))})
            elif route == "/preview" or route.startswith("/preview/"):
                self._handle_preview()
            elif route == "/api/status":
                log_path = resolve_log_path(self.root, self.log_path_override)
                self._json(build_status(self.root, log_path))
            elif route == "/api/config":
                self._json(config_view(self.root))
            elif route == "/api/sessions":
                self._json({"sessions": read_sessions(self.root)})
            elif route == "/api/approvals":
                self._json({"approvals": read_approvals(self.root)})
            elif route == "/api/daemon":
                self._json(daemon_status(self.root))
            elif route == "/api/update/check":
                self._json(check_latest_release(self.root))
            elif route == "/api/logs":
                query = parse_qs(parsed.query)
                try:
                    lines = min(max(int(query.get("lines", ["200"])[0]), 1), 2000)
                except ValueError:
                    lines = 200
                log_path = resolve_log_path(self.root, self.log_path_override)
                self._json({
                    "path": str(log_path) if log_path else None,
                    "lines": tail_lines(log_path, lines) if log_path else [],
                })
            else:
                self._json({"error": "not found"}, 404)
        except OSError as exc:
            self._json({"error": f"server error: {exc}"}, 500)

    def do_POST(self):
        route = urlparse(self.path).path
        if route == "/api/login":
            self._handle_login()
            return
        if route == "/api/logout":
            token = self._cookie(SESSION_COOKIE)
            if token:
                drop_session(token)
            self._send(200, json.dumps({"ok": True}),
                       extra_headers=[("Set-Cookie", cleared_cookie())])
            return
        if not self._authenticated():
            self._json({"error": "authentication required"}, 401)
            return
        # every mutating endpoint requires the session's CSRF token in an
        # X-CSRF-Token header (login/logout are exempt: logout only drops
        # the caller's own session, login mints one). This also blocks a
        # sandboxed preview iframe: its opaque origin cannot read the token
        # and a simple form post cannot set the header.
        if not csrf_ok(self._cookie(SESSION_COOKIE),
                       self.headers.get("X-CSRF-Token")):
            log.info("POST %s REJECTED (CSRF) from %s", route, self._client_ip())
            self._json({"error": "CSRF token missing or wrong"}, 403)
            return
        if route in ("/api/daemon/start", "/api/daemon/stop",
                     "/api/daemon/restart"):
            action = route.rsplit("/", 1)[1]
            ok, message, planned = run_daemon_action(action, self.root)
            log.info("daemon %s from %s: ok=%s — %s", action,
                     self._client_ip(), ok, message)
            # always 200: the endpoint ran; the outcome is in ok/message
            self._json({"ok": ok, "action": action, "message": message,
                        "status": daemon_status(self.root)})
            return
        if route == "/api/update":
            ok, message, planned = run_update(self.root)
            log.info("update from %s: ok=%s — %s",
                     self._client_ip(), ok, message)
            self._json({"ok": ok, "message": message})
            return
        if route != "/api/flags":
            self._json({"error": "not found"}, 404)
            return
        patch, err = self._read_body(8192)
        if err:
            self._json(*err)
            return
        changes, error = write_flags(self.root, patch)
        if error:
            log.info("flags from %s: REJECTED — %s", self._client_ip(), error)
            self._json({"error": error}, 400)
            return
        log.info("flags from %s: %s", self._client_ip(),
                 ", ".join(f"{k}={v!r}" for k, v in changes.items()))
        self._json({"ok": True, "changes": changes,
                    "config": config_view(self.root)})


def make_handler(root, log_path=None):
    class Handler(PanelHandler):
        pass
    Handler.root = str(root)
    Handler.log_path_override = log_path
    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=8760)
    parser.add_argument("--host", default="127.0.0.1",
                        help="bind address (default 127.0.0.1 only)")
    parser.add_argument("--root", default=str(ROOT),
                        help="project directory holding config.json etc.")
    parser.add_argument("--log", default=None,
                        help="log file to snapshot (default: config log_file "
                             "or newest *.log in --root)")
    parser.add_argument("--tailscale", action="store_true",
                        help="bind to this machine's Tailscale IP "
                             "(tailnet-only access instead of loopback)")
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        stream=sys.stdout,
    )
    bind_host = args.host
    if args.tailscale:
        tailnet_ip = tailscale_ipv4()
        if not tailnet_ip:
            parser.error("--tailscale: no Tailscale IPv4 found "
                         "(is Tailscale installed and running?)")
        bind_host = tailnet_ip
    if bind_host not in ("127.0.0.1", "localhost", "::1"):
        scope = ("your tailnet only (WireGuard-encrypted)"
                 if args.tailscale else "the network")
        print(f"note: binding to {bind_host} exposes panel data to {scope}",
              file=sys.stderr)
    root = Path(args.root).expanduser().resolve()
    if not panel_password(root):
        parser.error("panel_password is not set in config.json — the panel "
                     "refuses to run without a password (set it, then retry)")
    log.info("panel started: root=%s bind=%s:%d tailscale=%s",
             root, bind_host, args.port, args.tailscale)
    # PIN the preview root fd at startup — the trusted moment. The walk
    # anchors to this inode for the process lifetime, so a later directory
    # swap cannot redirect /preview; a missing root fails closed. Restarting
    # the panel re-pins (after a preview_root config change, restart).
    pbase, pfd = init_preview_root(root)
    if pfd is None:
        log.info("project preview: (disabled — preview root missing/unpinnable)")
    else:
        log.info("project preview: %s (root fd pinned at startup)", pbase)
    handler = make_handler(root, args.log)
    server = ThreadingHTTPServer((bind_host, args.port), handler)
    print(f"admin panel: http://{bind_host}:{args.port}  (root={root})",
          flush=True)
    if args.tailscale:
        dns_name = tailscale_dns_name()
        if dns_name:
            print(f"magic dns:   http://{dns_name}:{args.port}", flush=True)
    print("actions: config flags, daemon start/stop/restart (launchd), "
          "git update. Never sends mail, never runs the agent. "
          "Ctrl-C to stop.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
