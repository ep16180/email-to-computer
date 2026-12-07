"""Agent-facing modules: everything dedicated to talking to an AI agent.

Each module here handles parsed emails (from core.parse) and replies through
core.gmail. Future features (file access, notes, media, ...) are new modules
in this package; loop.py routes messages to them.
"""