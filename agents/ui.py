"""Gmail-native UI helpers: in-Gmail "button" URLs and the Agent label board.

Everything here stays inside Gmail — no external links:
- search URLs use Gmail's own #search/ hash fragment, so clicking navigates
  the already-open Gmail tab to a label view or query.
- the compose URL opens Gmail's built-in composer prefilled ("New task").
Both are community-documented Gmail behaviors (not official API); the plain
email alternative always renders the raw URL as a fallback, and every label
operation degrades to a no-op when the label is missing.
"""
import logging
from urllib.parse import quote

from core.config import (SESSION_LABEL, STATUS_LABELS, UI_DAEMON_ADDRESS,
                         UI_LABELS)

log = logging.getLogger("email-agent")

GMAIL_BASE = "https://mail.google.com/mail/u/0/"


def search_url(query):
    """Gmail-internal link that opens a search in the current Gmail tab."""
    return GMAIL_BASE + "#search/" + quote(query, safe="")


def compose_url(to_addr, subject="", body=""):
    """Gmail-internal link that opens a prefilled compose window.

    Two parameter sets are included on purpose: ?view=cm&fs=1 is the classic
    form, tf=cm is the currently-tested one; Gmail redirects on both today.
    """
    return (GMAIL_BASE + "?view=cm&fs=1&tf=cm"
            + f"&to={quote(str(to_addr or ''), safe='')}"
            + f"&su={quote(str(subject or ''), safe='')}"
            + f"&body={quote(str(body or ''), safe='')}")


def nav_links(daemon_address=None):
    """[(label, url)] in-Gmail navigation buttons.

    Targets are from:/body searches that return results in ANY mailbox: the
    daemon's Agent labels only exist in the daemon's own mailbox, so
    label-based buttons would be empty wherever the user actually reads agent
    mail (the allowlisted sender's inbox). "Agent mail" is the session list
    there; "Approvals" finds the approval requests (their body carries the
    word "approval"); "New task" opens a prefilled compose window.
    """
    addr = daemon_address or UI_DAEMON_ADDRESS
    if not addr:
        return []
    return [("Agent mail", search_url(f"from:{addr}")),
            ("Approvals", search_url(f"from:{addr} approval")),
            ("New task", compose_url(addr, "New task: ", ""))]


def nav_footer_html(daemon_address=None):
    links = nav_links(daemon_address)
    if not links:
        return ""
    buttons = "".join(
        f'<a href="{url}" style="display:inline-block;margin:0 8px 6px 0;'
        f'padding:6px 12px;background:#1e1e2e;color:#cdd6f4;text-decoration:none;'
        f'font-family:{_mono()};font-size:12px;border-radius:4px;">{_esc(label)}</a>'
        for label, url in links)
    raw = "<br>".join(_esc(f"{label}: {url}") for label, url in links)
    # standalone fragment (appended after the tui page): own bordered block
    return (f'<div style="margin:10px 12px;padding:10px 12px;background:#ffffff;'
            f'border:1px solid #d0d7de;border-radius:6px;">{buttons}'
            f'<div style="font-size:10px;color:#6c7086;word-break:break-all;'
            f'margin-top:6px;">{raw}</div></div>')


def nav_footer_plain(daemon_address=None):
    links = nav_links(daemon_address)
    if not links:
        return ""
    lines = ["", "-- gmail navigation --"]
    lines += [f"{label}: {url}" for label, url in links]
    return "\n".join(lines) + "\n"


def _mono():
    return "ui-monospace,SFMono-Regular,Menlo,Consolas,'DejaVu Sans Mono',monospace"


def _esc(text):
    import html
    return html.escape(str(text), quote=True)


# ---------- Agent label board ----------

def apply_status(svc, labels, msg_id, status, remove=()):
    """Add SESSION_LABEL (+ its status sublabel) to a message.

    No-op unless the labels map carries the Agent hierarchy (UI_LABELS off, or
    an older labels dict): the label board is cosmetic and must never break
    the core reply flow. `remove` is a list of label names to strip.
    """
    if not UI_LABELS or SESSION_LABEL not in labels:
        return
    add = [labels[SESSION_LABEL]]
    status_id = labels.get(STATUS_LABELS.get(status, ""))
    if status_id:
        add.append(status_id)
    remove_ids = [labels[name] for name in remove if name in labels]
    try:
        svc.users().messages().modify(
            userId="me", id=msg_id,
            body={"addLabelIds": add, "removeLabelIds": remove_ids}).execute()
    except Exception:
        log.exception("label board update failed (%s)", status)


def end_status(status):
    """Map a run status onto the label-board status (done/error)."""
    return "done" if status in ("done", "stopped") else "error"