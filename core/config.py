"""Shared configuration, runtime paths, and constants.

Everything generic that modules need: where state lives on disk, what the
daemon is allowed to do, and the security gate (ALLOWED_SENDERS). No Gmail
API knowledge and no agent knowledge live here.
"""
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONFIG_FILE = ROOT / "config.json"
SESSIONS_FILE = ROOT / "sessions.json"
PENDING_FILE = ROOT / "send_pending.json"
ATTACHMENT_DIR = ROOT / "attachments"
APPROVALS_DIR = ROOT / "approvals"
PROCESSED_LABEL = "QwenProcessed"
FAILED_LABEL = "QwenSendFailed"

DEFAULTS = {
    "allowed_senders": [],       # required: addresses allowed to command the agent
    "from_address": None,        # optional; Gmail fills the authenticated sender if unset
    "poll_seconds": 10,
    "agent": "qwen",             # qwen | opencode — which CLI backend runs the agent
    "agent_cwd": "~/email-agent-workspace",
    "permission_mode": "bypass_permissions",
    "qwen_bin": "qwen",
    "qwen_timeout": 900,
    "opencode_bin": "opencode",
    "opencode_model": None,      # optional provider/model override (e.g. anthropic/claude-sonnet-4-5)
    "opencode_args": [],         # extra CLI args appended to every opencode run
    "opencode_timeout": None,    # agent-run timeout; defaults to qwen_timeout
    "opencode_auto_approve": True,  # pass --auto: auto-approve permissions not explicitly denied
    "max_messages_per_pass": 20,
    "max_send_attempts": 3,      # reply-send tries before the message is labeled failed
    "model": None,               # optional qwen -m override
    "qwen_args": [],             # extra CLI args appended to every qwen call
    "log_file": None,            # optional additional log destination
    "progress_updates": "off",   # off | tools | all — email live updates during a run
    "approval_mode": "off",      # off | confirm — gate approval_tools on an email reply
    "approval_tools": ["Bash", "Write", "Edit"],
    "approval_timeout": 600,     # seconds a tool call waits for an approval reply
}


def load_config():
    cfg = dict(DEFAULTS)
    if CONFIG_FILE.exists():
        try:
            user_cfg = json.loads(CONFIG_FILE.read_text())
        except json.JSONDecodeError as exc:
            raise SystemExit(f"config.json is not valid JSON: {exc}")
        for key in user_cfg:
            if key.startswith("_") or key in DEFAULTS:
                cfg[key] = user_cfg[key]
            else:
                print(f"warning: ignoring unknown config key {key!r}", file=sys.stderr)
    else:
        print("warning: no config.json found; using defaults "
              "(allowed_senders is empty — the agent will refuse to run)", file=sys.stderr)
    return cfg


def _as_bool(value):
    """Strict-ish boolean for config values: bool('false') is True in Python,
    so a config typo would silently enable a security-relevant flag."""
    if isinstance(value, bool):
        return value
    s = str(value).strip().lower()
    if s in ("true", "1", "yes", "on"):
        return True
    if s in ("false", "0", "no", "off"):
        return False
    raise SystemExit(f"config.json: cannot interpret {value!r} as a boolean "
                     "(use true/false)")


CFG = load_config()
ALLOWED_SENDERS = {str(s).lower() for s in CFG["allowed_senders"] if "@" in str(s)}
FROM_ADDRESS = CFG.get("from_address")
AGENT = str(CFG["agent"]).lower()
POLL_SECONDS = int(CFG["poll_seconds"])
AGENT_CWD = os.path.expanduser(str(CFG["agent_cwd"]))
PERMISSION_MODE = str(CFG["permission_mode"])
QWEN_TIMEOUT = int(CFG["qwen_timeout"])
MAX_MESSAGES_PER_PASS = int(CFG["max_messages_per_pass"])
MAX_SEND_ATTEMPTS = int(CFG["max_send_attempts"])
PROGRESS_UPDATES = str(CFG["progress_updates"]).lower()
APPROVAL_MODE = str(CFG["approval_mode"]).lower()
APPROVAL_TOOLS = [str(t) for t in CFG["approval_tools"]]
APPROVAL_TIMEOUT = int(CFG["approval_timeout"])
OPENCODE_TIMEOUT = int(CFG["opencode_timeout"] or CFG["qwen_timeout"])
OPENCODE_AUTO_APPROVE = _as_bool(CFG["opencode_auto_approve"])
