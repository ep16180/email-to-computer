"""Build version stamp + update checks against the GitHub releases feed.

CURRENT_VERSION comes from the VERSION file at the repo root (bumped in the
release commit), falling back to `git describe --tags`, then "dev".

The daemon checks the repo's latest GitHub release (throttled, best-effort,
offline-safe — never raises into the poll loop) and:
  - stamps every reply footer with its version,
  - emails the allowlisted senders once when a newer release appears,
  - keeps a reminder line in every reply footer until the update lands,
  - optionally (config `auto_update`) applies the update itself between
    poll passes: clean-tree guard, `git pull --ff-only`, pip install of the
    updated requirements.txt, then exit — the supervisor (launchd
    KeepAlive / systemd Restart=always) restarts it on the new code.
    Requires the service install (services/install-service.sh); a tmux run
    would just die on exit.
"""
import json
import logging
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

log = logging.getLogger("email-agent")

ROOT = Path(__file__).resolve().parents[1]
VERSION_FILE = ROOT / "VERSION"
DEFAULT_REPO = "ep16180/email-to-computer"
FETCH_TIMEOUT = 10


def _read_version_file():
    try:
        text = VERSION_FILE.read_text().strip()
        return text or None
    except OSError:
        return None


def _git_version():
    try:
        out = subprocess.run(["git", "describe", "--tags", "--always"],
                             cwd=ROOT, capture_output=True, text=True, timeout=5)
        if out.returncode != 0:
            return None
        return out.stdout.strip().lstrip("vV") or None
    except Exception:
        return None


def get_version():
    return _read_version_file() or _git_version() or "dev"


CURRENT_VERSION = get_version()


# ---------- update state (module-global; the daemon is one process) ----------

_lock = threading.Lock()
_state = {"latest": None, "available": False, "last_check": 0.0, "notified": False}


def latest_version():
    with _lock:
        return _state["latest"]


def update_available():
    with _lock:
        return _state["available"]


def was_notified():
    with _lock:
        return _state["notified"]


def mark_notified():
    with _lock:
        _state["notified"] = True


def update_reminder():
    """Full reminder line (notification email / logs); '' when up to date."""
    with _lock:
        if not _state["available"]:
            return ""
        return (f"update available: {_state['latest']} "
                f"(running v{CURRENT_VERSION})")


def reminder_short():
    """Compact footer reminder; '' when up to date."""
    with _lock:
        if not _state["available"]:
            return ""
        return f"\u2b06 update: {_state['latest']} (running v{CURRENT_VERSION})"


# ---------- GitHub releases feed ----------

def _http_get_json(url):
    req = urllib.request.Request(url, headers={
        "User-Agent": "email-agent",
        "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT) as resp:
        return json.loads(resp.read().decode())


def latest_release(repo=DEFAULT_REPO, fetch=None):
    """Tag name of the latest published GitHub release, or None (best-effort).

    Drafts and prereleases are excluded by the /releases/latest endpoint.
    """
    fetch = fetch or _http_get_json
    try:
        data = fetch(f"https://api.github.com/repos/{repo}/releases/latest")
        tag = str((data or {}).get("tag_name") or "").strip()
        return tag or None
    except Exception:
        log.debug("update check failed", exc_info=True)
        return None


def _version_key(text):
    """(1, 2, 0) for 'v1.2.0'/'1.2'; None when not comparable."""
    base = str(text or "").strip().lstrip("vV").split("-")[0].split("+")[0]
    nums = []
    for piece in base.split("."):
        if not piece.isdigit():
            return None
        nums.append(int(piece))
    return tuple(nums) if nums else None


def maybe_check(repo=DEFAULT_REPO, hours=24, fetch=None):
    """Throttled release check. Returns whether an update is available.

    At most one fetch per `hours`; failures keep the previous state and are
    retried after the next interval. Never raises.
    """
    now = time.time()
    with _lock:
        if _state["last_check"] and now - _state["last_check"] < hours * 3600:
            return _state["available"]
        _state["last_check"] = now
    tag = latest_release(repo, fetch=fetch)
    if not tag:
        with _lock:
            # fetch failed (offline/rate-limited): retry in ~5 minutes instead
            # of waiting the full interval
            _state["last_check"] = time.time() - hours * 3600 + 300
        return update_available()
    key_new = _version_key(tag)
    key_cur = _version_key(CURRENT_VERSION) or (0, 0, 0)  # dev builds: anything newer
    available = bool(key_new and key_new > key_cur)
    with _lock:
        became = available and not _state["available"]
        _state["latest"] = tag
        _state["available"] = available
    if became:
        log.info("update available: %s (running v%s)", tag, CURRENT_VERSION)
    return available


# ---------- self-update (opt-in; runs between poll passes, i.e. idle) ----------

def _git(root, *args):
    proc = subprocess.run(["git", *args], cwd=root, capture_output=True,
                          text=True, timeout=120)
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: "
                           f"{proc.stderr.strip()[:200]}")
    return proc.stdout


def _pip_install(req_path):
    proc = subprocess.run([sys.executable, "-m", "pip", "install", "-q",
                           "-r", req_path], capture_output=True, text=True,
                          timeout=600)
    if proc.returncode != 0:
        raise RuntimeError(f"pip install failed: {proc.stderr.strip()[:200]}")


def run_auto_update(root=ROOT, git=None, pip_install=None):
    """Apply an update in place. Returns True when the working copy changed
    and the process should exit for the supervisor to restart it; False when
    already up to date. Raises RuntimeError on any guard failure — the
    caller then falls back to reminder mode and keeps running.

    Guards: clean working tree (no local modifications to tracked files;
    gitignored runtime state is fine), fast-forward-only pull, deps
    reinstalled from the updated requirements.txt.
    """
    git = git or (lambda *args: _git(root, *args))
    pip_install = pip_install or _pip_install
    status = git("status", "--porcelain")
    if status.strip():
        raise RuntimeError("working tree not clean; refusing to auto-update")
    before = git("rev-parse", "HEAD").strip()
    git("pull", "--ff-only")
    after = git("rev-parse", "HEAD").strip()
    if before == after:
        return False  # tag-only release: nothing to apply
    req = Path(root) / "requirements.txt"
    if req.exists():
        pip_install(str(req))
    return True