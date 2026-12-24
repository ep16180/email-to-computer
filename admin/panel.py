#!/usr/bin/env python3
"""Admin panel — local dashboard for the email-agent daemon (rough draft).

Serves a single-page dashboard (admin/index.html) plus small JSON APIs that
read the daemon's state files directly:

    GET  /                 the dashboard
    GET  /api/status       version, backend, daemon process state, counts
    GET  /api/config       effective config (defaults merged), token masked
    GET  /api/sessions     thread -> session state (terminal flags, status)
    GET  /api/approvals    pending approval requests in approvals/
    GET  /api/daemon       launchd/process state of the daemon
    GET  /api/update/check best-effort latest GitHub release vs. installed
    GET  /api/logs?lines=N tail of the daemon log
    POST /api/flags        {"key": value, ...} — whitelisted flags only
    POST /api/daemon/{start,stop,restart}   control the daemon
    POST /api/update       git pull --ff-only + pip install (then restart)

The panel never sends mail and never runs the agent itself. Its mutating
actions are limited to: writing whitelisted flags to config.json (atomic,
0600), starting/stopping/restarting the daemon via launchd (or a detached
loop.py when no service is installed), and applying a git update. Binds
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
import json
import os
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
ROOT = Path.cwd()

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
}

# Keys whose values are secrets: the API never returns them raw. The UI gets
# a redacted text placeholder instead (see redact_secret). Extend this tuple
# to redact more keys.
SECRET_KEYS = ("command_token",)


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


def write_flags(root, patch):
    """Validate + apply an /api/flags patch to config.json (atomic, 0600).
    Returns (changes, error)."""
    if not isinstance(patch, dict) or not patch:
        return {}, "body must be a non-empty JSON object"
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
            mode = "launchd"
            planned = [["launchctl", "bootout", target],
                       ["launchctl", "bootstrap", domain, str(plist)]]
        else:
            mode = "process"
            planned = [["kill", "loop.py"], ["spawn", "loop.py"]]

    if dry_run:
        return True, "dry-run", planned

    # ---- process fallback ----
    if mode == "process":
        if action == "stop":
            pids = _loop_pids(root)
            _kill_pids(pids)
            return True, ("stopped" if pids else "not running"), planned
        _kill_pids(_loop_pids(root))
        time.sleep(1)
        try:
            _spawn_loop(root)
        except OSError as exc:
            return False, f"spawn failed: {exc}", planned
        time.sleep(1)
        word = "started" if action == "start" else "restarted"
        ok = bool(_loop_pids(root))
        return ok, (word if ok else f"{word}; not detected yet — check agent.log"), planned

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
# HTTP server
# ---------------------------------------------------------------------------


class PanelHandler(BaseHTTPRequestHandler):
    root = ROOT
    log_path_override = None

    # keep the panel quiet in the terminal
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, content_type="application/json"):
        if isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj))

    def do_GET(self):
        parsed = urlparse(self.path)
        route = parsed.path
        try:
            if route in ("/", "/index.html"):
                html = (HERE / "index.html").read_bytes()
                self._send(200, html, "text/html")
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
        if route in ("/api/daemon/start", "/api/daemon/stop",
                     "/api/daemon/restart"):
            action = route.rsplit("/", 1)[1]
            ok, message, planned = run_daemon_action(action, self.root)
            # always 200: the endpoint ran; the outcome is in ok/message
            self._json({"ok": ok, "action": action, "message": message,
                        "status": daemon_status(self.root)})
            return
        if route == "/api/update":
            ok, message, planned = run_update(self.root)
            self._json({"ok": ok, "message": message})
            return
        if route != "/api/flags":
            self._json({"error": "not found"}, 404)
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > 8192:
            self._json({"error": "body must be 1..8192 bytes"}, 400)
            return
        try:
            patch = json.loads(self.rfile.read(length))
        except json.JSONDecodeError:
            self._json({"error": "body must be JSON"}, 400)
            return
        changes, error = write_flags(self.root, patch)
        if error:
            self._json({"error": error}, 400)
            return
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
