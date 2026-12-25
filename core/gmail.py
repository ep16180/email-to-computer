"""Gmail API layer: service construction, labels, fetch, in-thread reply, marking."""
import base64
import logging
import os
import re
import stat
from pathlib import Path

from email.encoders import encode_base64
from email.message import EmailMessage
from email.mime.base import MIMEBase
from email.utils import formatdate, make_msgid
from googleapiclient.discovery import build

from .sanitize import magic_image_mime

from .auth import get_credentials
from .config import (ALLOWED_SENDERS, FAILED_LABEL, FROM_ADDRESS,
                     LABEL_COLORS, MAX_MESSAGES_PER_PASS, PROCESSED_LABEL,
                     SESSION_LABEL, STATUS_LABELS, UI_LABELS)

log = logging.getLogger("email-agent")


def make_service():
    return build("gmail", "v1", credentials=get_credentials(), cache_discovery=False)


def _create_label(svc, name):
    body = {"name": name,
            "labelListVisibility": "labelShow",
            "messageListVisibility": "show"}
    color = LABEL_COLORS.get(name)
    if color:
        # colors are cosmetic: retry uncolored if the API rejects the palette.
        # Gmail requires backgroundColor AND textColor to be defined together.
        try:
            return svc.users().labels().create(
                userId="me",
                body={**body, "color": {"backgroundColor": color,
                                        "textColor": "#ffffff"}}).execute()
        except Exception:
            log.info("label %s: color %s rejected; creating uncolored", name, color)
    return svc.users().labels().create(userId="me", body=body).execute()


def ensure_labels(svc):
    """Return {label_name: label_id} for all labels the daemon needs."""
    labels = svc.users().labels().list(userId="me").execute().get("labels", [])
    for lbl in labels:
        # hyphenated label names are not searchable via the Gmail search API
        if lbl["name"] == "email-agent-processed":
            svc.users().labels().delete(userId="me", id=lbl["id"]).execute()
            log.info("removed obsolete hyphenated label")
    names = [PROCESSED_LABEL, FAILED_LABEL]
    if UI_LABELS:
        # the Agent hierarchy is the Gmail-native "session board"; slash names
        # render as a nested sidebar group
        names += [SESSION_LABEL] + [STATUS_LABELS[s]
                                    for s in ("active", "waiting", "done", "error")]
    out = {}
    for name in names:
        existing = svc.users().labels().list(userId="me").execute().get("labels", [])
        found = next((lbl["id"] for lbl in existing if lbl["name"] == name), None)
        if found:
            out[name] = found
        else:
            created = _create_label(svc, name)
            log.info("created label %s", name)
            out[name] = created["id"]
    return out


def fetch_unprocessed(svc):
    # Gmail's from: search failed to match the full allowlisted address, so
    # pre-filter by domain; handle_message does the strict From check.
    # in:anywhere: default search excludes spam/trash, and Gmail spam-filters
    # first-time senders.
    # FAILED_LABEL messages are excluded: retries are exhausted, operator decides.
    clauses = [f"(from:{addr.split('@', 1)[1]} in:anywhere "
               f"-label:{PROCESSED_LABEL} -label:{FAILED_LABEL})"
               for addr in sorted(ALLOWED_SENDERS)]
    query = " OR ".join(clauses)
    res = svc.users().messages().list(
        userId="me", q=query, maxResults=MAX_MESSAGES_PER_PASS
    ).execute()
    return res.get("messages", [])


def mark_message(svc, msg_id, label_id, remove_labels=()):
    svc.users().messages().modify(
        userId="me", id=msg_id,
        body={"addLabelIds": [label_id],
              "removeLabelIds": ["UNREAD", "SPAM", *remove_labels]},
    ).execute()


def send_notice(svc, to_addr, subject, body):
    """Standalone notification email (no thread context), e.g. update alerts."""
    notice = EmailMessage()
    notice["To"] = to_addr
    if FROM_ADDRESS:
        notice["From"] = FROM_ADDRESS
    notice["Subject"] = subject
    notice["Date"] = formatdate(localtime=True)
    notice["Message-ID"] = make_msgid()
    notice.set_content(body)
    raw = base64.urlsafe_b64encode(notice.as_bytes()).decode()
    return svc.users().messages().send(userId="me", body={"raw": raw}).execute()


# fullmatch (not ^...$ with match): Python's $ also matches before a trailing
# newline, which would let a CID ending in \n through into a MIME header
_CID_SAFE_RE = re.compile(r"[A-Za-z0-9._-]{1,80}")
_INLINE_IMAGE_MAX = 15 * 1024 * 1024  # per-image hard cap at send time
_INLINE_IMAGE_SUBTYPES = ("png", "jpeg", "gif", "webp")
_INLINE_READ_CHUNK = 64 * 1024


def _read_inline_image(img):
    """Read one inline image at SEND time, re-checking every gate.

    dispatch validated the file when the reply was built, but the pending
    store can retry a send much later — in between, the file (or a symlink
    swapped in its place) can change. So the send-time read repeats the
    gates: containment against the recorded workspace root, an O_NOFOLLOW
    open of the RESOLVED path (a final-component symlink swap after
    resolution then fails instead of following), a regular-file + size check
    BEFORE any bulk read, a chunked read with a hard cap, and a magic-byte
    recheck that the bytes really are the claimed image type. Returns the
    bytes, or None when the image must be skipped.
    """
    path = str(img.get("path") or "")
    mime = str(img.get("mime") or "")
    root = str(img.get("root") or "")
    maintype, _, subtype = mime.partition("/")
    if maintype != "image" or subtype not in _INLINE_IMAGE_SUBTYPES:
        log.warning("inline image %s: unsupported mime %r; skipping", path, mime)
        return None
    try:
        resolved = Path(path).resolve()
        if root:
            if not resolved.is_relative_to(Path(root).resolve()):
                log.warning("inline image %s: outside the workspace root; "
                            "skipping", path)
                return None
        fd = os.open(str(resolved), os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        log.warning("inline image %s: cannot open (%s); skipping", path, exc)
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            log.warning("inline image %s: not a regular file; skipping", path)
            return None
        chunks = []
        total = 0
        while True:
            chunk = os.read(fd, _INLINE_READ_CHUNK)
            if not chunk:
                break
            total += len(chunk)
            if total > _INLINE_IMAGE_MAX:
                log.warning("inline image %s: oversized (> %d bytes); skipping",
                            path, _INLINE_IMAGE_MAX)
                return None
            chunks.append(chunk)
        data = b"".join(chunks)
    except OSError as exc:
        log.warning("inline image %s: read failed (%s); skipping", path, exc)
        return None
    finally:
        os.close(fd)
    if magic_image_mime(data[:16]) != mime:
        log.warning("inline image %s: content is not a valid %s image; skipping",
                    path, subtype)
        return None
    return data


def send_reply(svc, to_addr, subject, body, thread_id, in_reply_to, references,
               html=None, inline_images=None, label_ids=None):
    """Send an in-thread reply. With `html`, sends multipart/alternative
    (plain first, HTML second) so TUI-styled mail degrades gracefully.

    With `inline_images` — [{"cid", "path", "mime", "root"?}, ...] as
    produced by dispatch's image validation — the message becomes
    multipart/related: the alternative part plus one inline image part per
    entry, each with Content-ID: <cid> so the HTML can reference it as
    cid:<cid>. Every image is re-validated at send time (see
    _read_inline_image); entries that fail any gate are skipped with a
    warning: a bad or missing image must never lose the reply.
    """
    # folded headers from the original message may contain newlines, which
    # the email module rejects when re-setting them
    in_reply_to = " ".join((in_reply_to or "").split())
    references = " ".join((references or "").split())
    reply = EmailMessage()
    reply["To"] = to_addr
    if FROM_ADDRESS:
        reply["From"] = FROM_ADDRESS
    reply["Subject"] = subject if subject.lower().startswith("re:") else f"Re: {subject}"
    reply["Date"] = formatdate(localtime=True)
    reply["Message-ID"] = make_msgid()
    if in_reply_to:
        reply["In-Reply-To"] = in_reply_to
    refs = (references + " " + in_reply_to).strip() if in_reply_to else references
    if refs:
        reply["References"] = refs
    images = [img for img in (inline_images or [])
              if isinstance(img, dict)
              and _CID_SAFE_RE.fullmatch(str(img.get("cid") or ""))
              and img.get("path") and img.get("mime")]
    if images:
        # Inline images need a multipart/related envelope. Two EmailMessage
        # API traps: make_related() refuses to convert FROM alternative, and
        # add_attachment() always forces the top level to mixed. So build the
        # related envelope first (To/From/... stay on top), attach the
        # finished alternative inside it, and add each image as a bare
        # base64 MIMEBase part — plain attach(), no forced conversion.
        reply.make_related()
        inner = EmailMessage()
        inner.set_content(body)
        if html:
            inner.add_alternative(html, subtype="html")
        reply.attach(inner)
        for img in images:
            data = _read_inline_image(img)
            if data is None:
                continue
            cid = str(img["cid"])
            maintype, _, subtype = str(img["mime"]).partition("/")
            part = MIMEBase(maintype, subtype)
            part.set_payload(data)
            encode_base64(part)
            part.add_header("Content-Disposition", f'inline; filename="{cid}"')
            part.add_header("Content-ID", f"<{cid}>")
            reply.attach(part)
    else:
        reply.set_content(body)
        if html:
            reply.add_alternative(html, subtype="html")
    raw = base64.urlsafe_b64encode(reply.as_bytes()).decode()
    send_body = {"raw": raw, "threadId": thread_id}
    if label_ids:
        send_body["labelIds"] = list(label_ids)
    return svc.users().messages().send(
        userId="me", body=send_body
    ).execute()