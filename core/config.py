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
# Gmail-native UI: the daemon owns this label hierarchy so the Gmail sidebar
# acts as the agent's "session list" / status board. Slash-named labels render
# as a nested hierarchy in Gmail (both UI and API).
SESSION_LABEL = "Agent"
STATUS_LABELS = {"active": "Agent/Active", "waiting": "Agent/Waiting",
                 "done": "Agent/Done", "error": "Agent/Error"}
# Gmail API label colors (validated against the palette; ensure_labels falls
# back to uncolored if the API rejects one)
LABEL_COLORS = {"Agent": "#0b804b", "Agent/Active": "#eaa041",
                "Agent/Waiting": "#cc3a21", "Agent/Error": "#cc3a21"}

DEFAULTS = {
    "allowed_senders": [],       # required: addresses allowed to command the agent
    "from_address": None,        # optional; Gmail fills the authenticated sender if unset
    "poll_seconds": 10,
    "agent": "qwen",             # qwen | opencode — which CLI backend runs the agent
    "agent_enabled": True,       # false: normal messages get a notice, no agent run
    "terminal_enabled": True,    # false: /terminal enter refused, commands never run
    "agent_cwd": "~/email-agent-workspace",
    "permission_mode": "bypass_permissions",
    "qwen_bin": "qwen",
    "qwen_timeout": 900,
    "opencode_bin": "opencode",
    "opencode_model": None,      # optional provider/model override (e.g. anthropic/claude-sonnet-4-5)
    "opencode_args": [],         # extra CLI args appended to every opencode run
    "opencode_timeout": None,    # agent-run timeout; defaults to qwen_timeout
    "opencode_auto_approve": True,  # pass --auto: auto-approve permissions not explicitly denied
    "terminal_timeout": 120,     # seconds a /terminal-mode command may run;
                                 # afterwards the whole process group is killed
    "max_messages_per_pass": 20,
    "max_send_attempts": 3,      # reply-send tries before the message is labeled failed
    "model": None,               # optional qwen -m override
    "qwen_args": [],             # extra CLI args appended to every qwen call
    "log_file": None,            # optional additional log destination
    "progress_updates": "off",   # off | tools | all | live — tools/all batch events
                                 # into TUI-style digest emails; live sends one
                                 # plain email per event (legacy behavior)
    "progress_batch_events": 5,  # digest flush threshold: buffered event count
    "progress_flush_seconds": 25,  # digest flush threshold: elapsed seconds
    "ui_labels": True,           # maintain the Agent label hierarchy in Gmail
    "ui_daemon_address": None,   # address the "New task" button composes to;
                                 # defaults to from_address
    "update_check": True,        # check the GitHub releases feed for new versions
    "update_check_hours": 24,    # throttle between release checks
    "update_repo": "ep16180/email-to-computer",  # repo whose releases are watched
    "auto_update": False,        # apply updates in place between poll passes
                                 # (git pull --ff-only + pip install + exit for
                                 # supervisor restart; requires the service install)
    "signature_suffix": [],      # trailing sign-off lines (e.g. ["Sincerely,", "Your Name"])
                                 # stripped from the request when a /command line
                                 # chains it; regular messages are untouched.
                                 # Case-insensitive, *emphasis* markers ignored.
                                 # Keep personal suffixes in config.json (gitignored),
                                 # never in committed code.
    "agent_approval_mode": "off",  # off | confirm | strict — gate approval_tools on an
                                   # email reply (qwen backend only; "confirm" is an
                                   # alias of "strict")
    "approval_mode": "off",      # DEPRECATED legacy alias of agent_approval_mode
    "terminal_approval_mode": "off",  # off | strict — every /terminal command needs an
                                      # email YES before it runs (fail-closed on
                                      # timeout; "confirm" is an alias of "strict")
    "terminal_approval_timeout": 600,  # seconds a terminal command waits for approval
    "approval_tools": ["Bash", "Write", "Edit"],
    "approval_timeout": 600,     # seconds a tool call waits for an approval reply
    "command_token": None,       # optional shared secret: every email must contain
                                 # it in the subject or body (From: is spoofable)
    "email_images": True,        # attach agent-referenced images (```email-image
                                 # fences in the answer) to summary replies as
                                 # inline CID attachments; kill switch
    "preview_root": "",          # directory the admin panel's /preview endpoint
                                 # serves (default: agent_cwd — the agent workspace)
    "panel_url": "",             # optional URL (http/https) linked from summary
                                 # email footers as the panel's "live view"
}


def load_config(path=None):
    """Load config.json (or `path`). Validates security-relevant values and
    raises SystemExit with a clear message on invalid ones."""
    cfg = dict(DEFAULTS)
    config_path = Path(path) if path else CONFIG_FILE
    if config_path.exists():
        try:
            user_cfg = json.loads(config_path.read_text())
        except json.JSONDecodeError as exc:
            raise SystemExit(f"config.json is not valid JSON: {exc}")
        for key in user_cfg:
            if key.startswith("_") or key in DEFAULTS:
                cfg[key] = user_cfg[key]
            else:
                print(f"warning: ignoring unknown config key {key!r}", file=sys.stderr)
        # legacy alias: approval_mode -> agent_approval_mode
        if "approval_mode" in user_cfg:
            if "agent_approval_mode" not in user_cfg:
                cfg["agent_approval_mode"] = user_cfg["approval_mode"]
            print("warning: 'approval_mode' is deprecated; use "
                  "'agent_approval_mode'", file=sys.stderr)
    else:
        print("warning: no config.json found; using defaults "
              "(allowed_senders is empty — the agent will refuse to run)", file=sys.stderr)
    for key in ("agent_approval_mode", "terminal_approval_mode"):
        value = str(cfg[key]).lower()
        if value not in ("off", "confirm", "strict"):
            raise SystemExit(f"config.json: {key} must be one of "
                             f"off/confirm/strict, got {value!r}")
        cfg[key] = value
    timeout = cfg.get("terminal_approval_timeout")
    try:
        cfg["terminal_approval_timeout"] = (int(timeout)
                                            if timeout is not None else 600)
    except (TypeError, ValueError):
        raise SystemExit("config.json: terminal_approval_timeout must be a "
                         "number of seconds")
    if cfg["terminal_approval_timeout"] <= 0:
        raise SystemExit("config.json: terminal_approval_timeout must be a "
                         "positive number of seconds")
    if cfg.get("command_token") and len(str(cfg["command_token"]).strip()) < 8:
        raise SystemExit("config.json: command_token must be at least 8 characters")
    # panel_url lands in email footers as an <a href> — only http(s) ever
    # passes (a javascript: URL there would be a stored-XSS vector in every
    # recipient's mail)
    panel_url = str(cfg.get("panel_url") or "").strip()
    if panel_url and not panel_url.lower().startswith(("http://", "https://")):
        raise SystemExit("config.json: panel_url must start with http:// or "
                         "https:// (or be empty)")
    if len(panel_url) > 500:
        raise SystemExit("config.json: panel_url is too long (max 500 characters)")
    cfg["panel_url"] = panel_url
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
AGENT_ENABLED = _as_bool(CFG["agent_enabled"])
TERMINAL_ENABLED = _as_bool(CFG["terminal_enabled"])
POLL_SECONDS = int(CFG["poll_seconds"])
AGENT_CWD = os.path.expanduser(str(CFG["agent_cwd"]))
PERMISSION_MODE = str(CFG["permission_mode"])
QWEN_TIMEOUT = int(CFG["qwen_timeout"])
MAX_MESSAGES_PER_PASS = int(CFG["max_messages_per_pass"])
MAX_SEND_ATTEMPTS = int(CFG["max_send_attempts"])
PROGRESS_UPDATES = str(CFG["progress_updates"]).lower()
AGENT_APPROVAL_MODE = CFG["agent_approval_mode"]
APPROVAL_MODE = AGENT_APPROVAL_MODE  # deprecated alias (legacy config name)
TERMINAL_APPROVAL_MODE = CFG["terminal_approval_mode"]
TERMINAL_APPROVAL_TIMEOUT = CFG["terminal_approval_timeout"]
APPROVAL_TOOLS = [str(t) for t in CFG["approval_tools"]]
APPROVAL_TIMEOUT = int(CFG["approval_timeout"])
OPENCODE_TIMEOUT = int(CFG["opencode_timeout"] or CFG["qwen_timeout"])
OPENCODE_AUTO_APPROVE = _as_bool(CFG["opencode_auto_approve"])
TERMINAL_TIMEOUT = int(CFG.get("terminal_timeout") or 120)
UI_LABELS = _as_bool(CFG["ui_labels"])
UI_DAEMON_ADDRESS = CFG.get("ui_daemon_address") or FROM_ADDRESS
PROGRESS_BATCH_EVENTS = int(CFG["progress_batch_events"])
PROGRESS_FLUSH_SECONDS = int(CFG["progress_flush_seconds"])
SIGNATURE_SUFFIX = [str(s) for s in (CFG.get("signature_suffix") or []) if str(s).strip()]
COMMAND_TOKEN = str(CFG.get("command_token") or "").strip()
UPDATE_CHECK = _as_bool(CFG["update_check"])
UPDATE_CHECK_HOURS = int(CFG["update_check_hours"])
UPDATE_REPO = str(CFG["update_repo"])
AUTO_UPDATE = _as_bool(CFG["auto_update"])
EMAIL_IMAGES = _as_bool(CFG["email_images"])
PREVIEW_ROOT = str(CFG.get("preview_root") or "").strip()
# scheme validation happens in load_config() (fail at startup, not at render)
PANEL_URL = str(CFG.get("panel_url") or "").strip()
