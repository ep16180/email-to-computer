#!/usr/bin/env bash
# Install/uninstall the email-agent daemon as an OS service.
# macOS: launchd (~/Library/LaunchAgents)   Linux: systemd user unit
# Usage: ./services/install-service.sh [install|uninstall]   (default: install)
set -euo pipefail
ACTION="${1:-install}"
DIR="$(cd "$(dirname "$0")/.." && pwd)"
PY="$DIR/.venv/bin/python"
LOOP="$DIR/loop.py"
LOG="$DIR/agent.log"
OS="$(uname -s)"
QWEN_PATH="$(command -v qwen 2>/dev/null || true)"
QWEN_DIR="$(dirname "${QWEN_PATH:-/nonexistent}")"
BASE_PATH="$QWEN_DIR:$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"

if [ "$ACTION" = "install" ]; then
  # Two loop.py instances double-poll the mailbox and send duplicate replies.
  # A tmux/screen run is a real process too, so pgrep catches every case.
  RUNNING="$(pgrep -f "loop\.py" 2>/dev/null || true)"
  if [ -n "$RUNNING" ]; then
    echo "ERROR: a loop.py instance is already running (PID(s): $RUNNING)." >&2
    echo "Stop it first or two daemons will double-poll the mailbox," >&2
    echo "e.g.: tmux kill-session -t email-agent   (or kill the process)" >&2
    echo "Re-run with FORCE=1 to install anyway." >&2
    [ "${FORCE:-0}" = "1" ] || exit 1
  fi
fi

case "$OS" in
Darwin)
  LABEL="com.user.email-agent"
  PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
  if [ "$ACTION" = "uninstall" ]; then
    launchctl unload "$PLIST" 2>/dev/null || true
    rm -f "$PLIST"
    echo "Removed $PLIST"
    exit 0
  fi
  mkdir -p "$HOME/Library/LaunchAgents"
  launchctl unload "$PLIST" 2>/dev/null || true
  cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>$LABEL</string>
    <key>ProgramArguments</key>
    <array><string>$PY</string><string>$LOOP</string></array>
    <key>WorkingDirectory</key><string>$DIR</string>
    <key>RunAtLoad</key><true/>
    <key>KeepAlive</key><true/>
    <key>ThrottleInterval</key><integer>10</integer>
    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key><string>$BASE_PATH</string>
    </dict>
    <key>StandardOutPath</key><string>$LOG</string>
    <key>StandardErrorPath</key><string>$LOG</string>
</dict>
</plist>
EOF
  launchctl load "$PLIST"
  echo "Installed launchd service: $PLIST"
  echo "Logs: $LOG"
  echo "The daemon now starts at login and restarts on crash (KeepAlive, 10s throttle)."
  ;;
Linux)
  UNIT="$HOME/.config/systemd/user/email-agent.service"
  if [ "$ACTION" = "uninstall" ]; then
    systemctl --user disable --now email-agent.service 2>/dev/null || true
    rm -f "$UNIT"
    systemctl --user daemon-reload
    echo "Removed $UNIT"
    exit 0
  fi
  mkdir -p "$(dirname "$UNIT")"
  cat > "$UNIT" <<EOF
[Unit]
Description=Email-driven Qwen Code agent
After=network-online.target

[Service]
ExecStart=$PY $LOOP
WorkingDirectory=$DIR
Restart=always
RestartSec=5
Environment=PATH=$BASE_PATH
StandardOutput=append:$LOG
StandardError=append:$LOG

[Install]
WantedBy=default.target
EOF
  systemctl --user daemon-reload
  systemctl --user enable --now email-agent.service
  echo "Installed systemd user service: $UNIT"
  echo "Logs: $LOG  (or: journalctl --user -u email-agent -f)"
  echo "The daemon now starts at login and restarts on crash (Restart=always, 5s delay)."
  echo "To survive logout on a headless server: sudo loginctl enable-linger \$USER"
  ;;
*)
  echo "Unsupported OS: $OS. Run loop.py in tmux/screen instead (see README)."
  exit 1
  ;;
esac