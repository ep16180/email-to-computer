"""Thread→session-state persistence with atomic writes.

Values are dicts: {"session_id": str, "title": str, "status": str,
"updated": float}. Older installs stored bare session-id strings;
session_info() reads both formats so an existing sessions.json keeps working.
State files can hold email subjects/replies — written 0600.
"""
import json
import os
import time

from .config import SESSIONS_FILE


def load_sessions():
    if SESSIONS_FILE.exists():
        return json.loads(SESSIONS_FILE.read_text())
    return {}


def save_sessions(sessions):
    tmp = SESSIONS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(sessions, indent=2))
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(SESSIONS_FILE)


def new_entry(session_id, title=""):
    return {"session_id": str(session_id), "title": str(title or ""),
            "status": "", "updated": time.time()}


def session_info(value):
    """Normalize a stored value (dict or legacy bare id) to the dict shape."""
    if isinstance(value, dict):
        info = dict(value)
        info.setdefault("session_id", "")
        info.setdefault("title", "")
        info.setdefault("status", "")
        info.setdefault("updated", 0)
        return info
    return {"session_id": str(value or ""), "title": "", "status": "", "updated": 0}


def set_status(thread_sessions, thread_id, status, touch=True):
    """Record a run status for a thread's session (persists immediately)."""
    info = session_info(thread_sessions.get(thread_id))
    info["status"] = status
    if touch:
        info["updated"] = time.time()
    thread_sessions[thread_id] = info
    save_sessions(thread_sessions)