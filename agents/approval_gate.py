#!/usr/bin/env python3
"""PreToolUse hook: gate a tool call on an out-of-band approval (e.g. email reply).

Runs as a qwen hook subprocess (stdin = hook event JSON). Writes a request
file into the approvals directory, then blocks until a decision file appears:

    <dir>/<rid>.json       request  {request_id, session_id, tool_name, tool_input, created_at}
    <dir>/<rid>.decision   "allow" | "deny"

exit 0 = allow, exit 2 = block (deny or timeout — safe default is block).
Stdlib only and standalone: no imports from the daemon packages.
"""
import json
import os
import sys
import time
import uuid
from datetime import datetime, timezone

POLL_INTERVAL = 2.0
DEFAULT_TIMEOUT = 600


def main():
    approvals_dir = os.environ.get("EMAIL_AGENT_APPROVALS_DIR")
    timeout = float(os.environ.get("EMAIL_AGENT_APPROVAL_TIMEOUT", DEFAULT_TIMEOUT))
    if not approvals_dir:
        sys.stderr.write("approval gate: EMAIL_AGENT_APPROVALS_DIR not set")
        return 2
    try:
        event = json.load(sys.stdin)
    except (json.JSONDecodeError, ValueError) as exc:
        sys.stderr.write(f"approval gate: bad hook input ({exc})")
        return 2

    rid = uuid.uuid4().hex[:12]
    os.makedirs(approvals_dir, exist_ok=True)
    try:
        os.chmod(approvals_dir, 0o700)  # request files can hold tool inputs
    except OSError:
        pass
    request_path = os.path.join(approvals_dir, f"{rid}.json")
    decision_path = os.path.join(approvals_dir, f"{rid}.decision")
    request = {
        "request_id": rid,
        "session_id": event.get("session_id", ""),
        "tool_name": event.get("tool_name", "?"),
        "tool_input": event.get("tool_input", {}),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        fd = os.open(request_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(request, f, indent=2)
    except OSError as exc:
        sys.stderr.write(f"approval gate: cannot write request file ({exc})")
        return 2

    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            try:
                with open(decision_path) as f:
                    decision = f.read().strip().lower()
            except OSError:
                decision = ""
            if decision == "allow":
                return 0
            if decision.startswith("deny"):
                reason = decision[4:].strip() if len(decision) > 4 else ""
                sys.stderr.write(reason or "blocked: approval denied by user")
                return 2
            time.sleep(POLL_INTERVAL)
        sys.stderr.write(
            f"blocked: no approval response within {int(timeout)}s — "
            "denied for safety")
        return 2
    finally:
        for path in (request_path, decision_path):
            try:
                os.unlink(path)
            except OSError:
                pass


if __name__ == "__main__":
    sys.exit(main())