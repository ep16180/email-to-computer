"""Gmail API layer: service construction, labels, fetch, in-thread reply, marking."""
import base64
import logging

from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from googleapiclient.discovery import build

from .auth import get_credentials
from .config import (ALLOWED_SENDERS, FAILED_LABEL, FROM_ADDRESS,
                     MAX_MESSAGES_PER_PASS, PROCESSED_LABEL)

log = logging.getLogger("email-agent")


def make_service():
    return build("gmail", "v1", credentials=get_credentials(), cache_discovery=False)


def ensure_labels(svc):
    """Return {label_name: label_id} for all labels the daemon needs."""
    labels = svc.users().labels().list(userId="me").execute().get("labels", [])
    for lbl in labels:
        # hyphenated label names are not searchable via the Gmail search API
        if lbl["name"] == "email-agent-processed":
            svc.users().labels().delete(userId="me", id=lbl["id"]).execute()
            log.info("removed obsolete hyphenated label")
    out = {}
    for name in (PROCESSED_LABEL, FAILED_LABEL):
        existing = svc.users().labels().list(userId="me").execute().get("labels", [])
        found = next((lbl["id"] for lbl in existing if lbl["name"] == name), None)
        if found:
            out[name] = found
        else:
            created = svc.users().labels().create(userId="me", body={
                "name": name,
                "labelListVisibility": "labelShow",
                "messageListVisibility": "show",
            }).execute()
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


def mark_message(svc, msg_id, label_id):
    svc.users().messages().modify(
        userId="me", id=msg_id,
        body={"addLabelIds": [label_id], "removeLabelIds": ["UNREAD", "SPAM"]},
    ).execute()


def send_reply(svc, to_addr, subject, body, thread_id, in_reply_to, references):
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
    reply.set_content(body)
    raw = base64.urlsafe_b64encode(reply.as_bytes()).decode()
    svc.users().messages().send(
        userId="me", body={"raw": raw, "threadId": thread_id}
    ).execute()