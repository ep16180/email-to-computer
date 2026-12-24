"""Filesystem helpers for private state files."""
import os


def write_private(path, data):
    """Write text/bytes to `path`, created 0600 from the start.

    Uses os.open with an explicit mode so there is no umask window in which
    a state file (email content, tool inputs, tokens) is world-readable.
    """
    if isinstance(data, str):
        data = data.encode()
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
