#!/usr/bin/env bash
# One-time setup: venv + dependencies + config scaffold.
set -euo pipefail
cd "$(dirname "$0")"
PYTHON="${PYTHON:-python3}"

command -v "$PYTHON" >/dev/null 2>&1 || { echo "error: $PYTHON not found"; exit 1; }

"$PYTHON" -m venv .venv
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -r requirements.txt

if [ ! -f config.json ]; then
  cp config.example.json config.json
  echo "==> Created config.json — EDIT allowed_senders before running!"
fi
if [ ! -f credentials.json ]; then
  echo "==> NOTE: credentials.json missing. Download the OAuth client (Desktop app)"
  echo "    from Google Cloud Console and save it in this directory (README step 1)."
fi
AGENT="${AGENT:-qwen}"
if [ "$AGENT" = "opencode" ]; then
  if ! command -v opencode >/dev/null 2>&1; then
    echo "==> WARNING: 'opencode' not found on PATH. Install OpenCode and sign in first."
  fi
else
  if ! command -v qwen >/dev/null 2>&1; then
    echo "==> WARNING: 'qwen' not found on PATH. Install Qwen Code and sign in first."
  fi
fi

echo
echo "Setup complete. Next steps:"
echo "  1. Edit config.json (allowed_senders is required)"
echo "  2. Put credentials.json in this directory"
echo "  3. .venv/bin/python core/auth.py # browser sign-in as the DAEMON mailbox"
echo "  4. .venv/bin/python loop.py --once"