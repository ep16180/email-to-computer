"""Pending-reply store: replies generated but not yet delivered.

A reply is persisted here *before* the first send attempt. If sending fails
(transient Gmail errors, network), the next poll pass retries the send from
this store instead of re-running the agent — no quota spent, no duplicated
agent conversation. After MAX_SEND_ATTEMPTS failures the message is labeled
with FAILED_LABEL and dropped.

Keyed by Gmail message id. Atomic writes, same pattern as sessions.py.
Stored replies can hold agent output — written 0600.
"""
import json
import os

from .config import PENDING_FILE


def load_pending():
    if PENDING_FILE.exists():
        return json.loads(PENDING_FILE.read_text())
    return {}


def save_pending(pending):
    tmp = PENDING_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(pending, indent=2))
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(PENDING_FILE)


def delete_pending(msg_id):
    pending = load_pending()
    if msg_id in pending:
        del pending[msg_id]
        save_pending(pending)