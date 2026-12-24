"""MIME parsing: turn a parsed email message into generic pieces.

Feature modules get bodies, attachments, and quote-stripping from here;
nothing in this file knows about agents or the Gmail API.
"""
import logging
import os
import re

from email.header import decode_header, make_header

log = logging.getLogger("email-agent")

MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024


def extract_body(msg):
    def decode_part(part):
        payload = part.get_payload(decode=True)
        charset = part.get_content_charset() or "utf-8"
        return payload.decode(charset, "replace")

    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain":
                disp = part.get("content-disposition", "")
                if "attachment" not in disp:
                    return decode_part(part)
        return ""
    if msg.get_content_type() == "text/plain":
        return decode_part(msg)
    return ""


def extract_attachments(msg):
    """Return [(filename, bytes)] for MIME parts carrying a filename or attachment disposition."""
    out = []
    if not msg.is_multipart():
        return out
    for part in msg.walk():
        filename = part.get_filename()
        disp = (part.get("content-disposition") or "").lower()
        if not filename and "attachment" not in disp:
            continue
        data = part.get_payload(decode=True)
        if not data:
            log.warning("attachment part %r had no inline data", filename)
            continue
        if filename:
            name = os.path.basename(str(make_header(decode_header(str(filename)))))
        else:
            name = f"attachment-{len(out)}"
        out.append((name, data))
    return out


def summarize_tool_input(inp, limit=150):
    """One-line human summary of a tool call's input dict (for logs/emails).

    Long dict values are cut with an explicit truncation marker so a reader
    can never mistake a prefix for the full input.
    """
    if not isinstance(inp, dict):
        return str(inp)[:limit]
    for key in ("command", "file_path", "pattern", "url", "query", "prompt", "path"):
        if key in inp:
            text = str(inp[key])
            if len(text) > limit:
                text = text[:limit] + "...[truncated]"
            return f"{key}={text!r}"
    return str(inp)[:limit]


QUOTED_BREAK = re.compile(r"^(On .+wrote:$|-{2,}\s*Original Message\s*-+$|>+ .*$)")


def strip_quoted(text):
    out = []
    for line in text.splitlines():
        if QUOTED_BREAK.match(line.strip()):
            break
        out.append(line)
    return "\n".join(out).strip()


def message_has_token(text, subject, token):
    """Shared-secret sender gate (config: command_token).

    The From: header is spoofable (Gmail's API returns it verbatim, and the
    poll query's in:anywhere includes Spam), so when command_token is set,
    every email must carry the secret in its quote-stripped body or subject.
    Empty token = check disabled.
    """
    if not token:
        return True
    return token in str(text or "") or token in str(subject or "")


# ---------- reply commands (/status, /sessions, ...) ----------

COMMAND_RE = re.compile(r"^/([A-Za-z]\w*)(?:[ \t]+(.*))?$")


def extract_command(text):
    """Return (name, args) if the first non-empty line is a /command.

    Applied to quote-stripped bodies, so a reply above a quoted thread works.
    While an approval gate is open, "/"-prefixed decision words (/yes, /no,
    /stop) count as decisions; other "/"-commands fall through to the main
    loop (see agents/approvals.py), so commands and YES/NO cannot collide.
    """
    if not text:
        return None, []
    first = next((ln for ln in text.splitlines() if ln.strip()), "")
    m = COMMAND_RE.match(first.strip())
    if not m:
        return None, []
    args = (m.group(2) or "").strip()
    return m.group(1).lower(), (args.split() if args else [])


def command_remainder(text):
    """Everything after the first non-empty line (the request below a command).

    Consistent with extract_command: it skips the same leading blank lines and
    returns the rest of the body, stripped. '' when the command was the only
    line. Used to chain "/resume 3" + a request in one email.
    """
    lines = str(text or "").splitlines()
    idx = 0
    while idx < len(lines) and not lines[idx].strip():
        idx += 1
    return "\n".join(lines[idx + 1:]).strip()


def _sig_norm(line):
    """Lowercase, collapse whitespace, drop markdown emphasis markers."""
    s = " ".join(str(line).split()).lower()
    return s.strip("*_ \t")


def strip_signature(text, patterns):
    """Strip a trailing sign-off block (config: signature_suffix).

    `patterns` are case-insensitive literal lines; emphasis markers (*name*,
    _name_) and surrounding whitespace are ignored when matching, so one
    plain "Some Name" entry covers "Some Name", "*Some Name*", "_Some Name_".
    Blank lines between/above matched lines are consumed; repeated sign-offs
    ("Sincerely," twice) are handled line by line. Only the END of `text` is
    stripped; a signature-only text becomes ''. With no patterns the text is
    returned unchanged.
    """
    if not text:
        return text or ""
    lowered = {_sig_norm(p) for p in (patterns or [])}
    lowered.discard("")
    if not lowered:
        return text
    lines = str(text).splitlines()
    cut = len(lines)
    while cut > 0:
        norm = _sig_norm(lines[cut - 1])
        if not norm or norm in lowered:
            cut -= 1
            continue
        break
    return "\n".join(lines[:cut])


def strip_request_boilerplate(text, patterns):
    """Cut mail-client boilerplate from a chained-command request.

    Two rules, in order:
    1. RFC 3676: a standalone '--' line starts the boilerplate zone —
       everything from that line on is dropped (legal disclaimers, footers).
    2. The remaining trailing sign-off lines matching `patterns`
       (see strip_signature) are dropped — this also covers clients that put
       the signature ABOVE the '--' separator.

    Applied only to the request below chained /command lines; regular message
    bodies are never touched.
    """
    if not text:
        return text or ""
    lines = str(text).splitlines()
    cut = len(lines)
    for i, ln in enumerate(lines):
        if ln.strip() == "--":
            cut = i
            break
    return strip_signature("\n".join(lines[:cut]), patterns)