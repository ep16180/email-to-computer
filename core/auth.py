#!/usr/bin/env python3
"""One-time OAuth bootstrap for the email agent. Run: python core/auth.py"""
import os
import sys
from pathlib import Path

from google.auth.transport.requests import Request
from google.auth.exceptions import RefreshError
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = ["https://www.googleapis.com/auth/gmail.modify"]
ROOT = Path(__file__).resolve().parents[1]  # token/credentials live at repo root
TOKEN_PATH = ROOT / "token.json"
CREDS_PATH = ROOT / "credentials.json"


def get_credentials():
    creds = None
    if TOKEN_PATH.exists():
        creds = Credentials.from_authorized_user_file(str(TOKEN_PATH), SCOPES)
    if creds and creds.valid:
        return creds
    # expired/revoked token: try a silent refresh, but never die on it —
    # a dead refresh token (daemon idle >7 days in Testing mode) must fall
    # through to the interactive flow instead of crashing the bootstrap
    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
        except RefreshError as exc:
            print(f"stored token is no longer valid ({exc}); re-authenticating",
                  file=sys.stderr)
            creds = None
    if not creds:
        if not CREDS_PATH.exists():
            raise SystemExit(
                f"Missing {CREDS_PATH}. In Google Cloud Console:\n"
                "1. Enable the Gmail API for your project\n"
                "2. OAuth consent screen: External, add scope gmail.modify, "
                "add the daemon mailbox as test user\n"
                "3. Credentials: Create OAuth client ID -> Desktop app -> download "
                "as credentials.json into this directory\n"
            )
        flow = InstalledAppFlow.from_client_secrets_file(str(CREDS_PATH), SCOPES)
        creds = flow.run_local_server(port=0)
    # write the token 0600 from creation (no umask window)
    fd = os.open(TOKEN_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(creds.to_json())
    return creds


if __name__ == "__main__":
    get_credentials()
    print(f"Authenticated. Token cached at {TOKEN_PATH}")
    print("Sign in as the DAEMON mailbox when the browser opens.")