"""Reply commands: /status /sessions /open <n> /tail [n] /stop /help.

Commands are answered locally by the daemon — no agent run, no quota. They
are handled by the main poll loop, so while a run is executing a command
reply lands after that run finishes (the daemon processes one message at a
time). During an approval wait the ApprovalsManager itself honours /yes,
/no and /stop (a "/"-prefixed decision word counts as that decision).

respond() never raises: a failing command is logged and the message is still
marked processed by the caller, so one bad reply can't wedge the queue.
"""
import logging

from agents import tui, ui
from core import gmail, runstate, sessions

log = logging.getLogger("email-agent")


class CommandContext:
    def __init__(self, svc, sender_addr, subject, thread_id, msg_id, msg_id_header,
                 references, labels, thread_sessions):
        self.svc = svc
        self.sender_addr = sender_addr
        self.subject = subject
        self.thread_id = thread_id
        self.msg_id = msg_id
        self.msg_id_header = msg_id_header
        self.references = references
        self.labels = labels
        self.thread_sessions = thread_sessions


# ---------- handlers (each returns (plain, html) or None) ----------

def _status(ctx, args):
    state = runstate.get(ctx.thread_id)
    info = sessions.session_info(ctx.thread_sessions.get(ctx.thread_id, {}))
    if state is None:
        info["session_id"] = info["session_id"] or "(no run recorded)"
    return tui.render_status(state, info)


def _session_rows(ctx):
    rows = []
    for tid, value in ctx.thread_sessions.items():
        info = sessions.session_info(value)
        rows.append((tid, info))
    rows.sort(key=lambda r: r[1].get("updated") or 0, reverse=True)
    return [(n + 1, info.get("title") or "(no title)", info.get("status"),
             info.get("updated"), (info.get("session_id") or "?")[:12], tid)
            for n, (tid, info) in enumerate(rows)]


def _sessions(ctx, args):
    return tui.render_sessions(_session_rows(ctx))


def _open(ctx, args):
    rows = _session_rows(ctx)
    if not rows:
        return tui.render_sessions([])
    try:
        n = int(args[0]) if args else 1
    except ValueError:
        return tui.render_help("open")
    if n < 1 or n > len(rows):
        return tui.render_help("open")
    row = rows[n - 1]
    events = runstate.recent(row[5], 8)
    return tui.render_open(row, events)


def _tail(ctx, args):
    n = 10
    if args:
        try:
            n = max(1, min(50, int(args[0])))
        except ValueError:
            return tui.render_help("tail")
    return tui.render_tail(runstate.recent(ctx.thread_id, n), n)


def _stop(ctx, args):
    state = runstate.get(ctx.thread_id)
    requested = False
    if state is not None and state.status == "running":
        state.stop_requested.set()
        requested = True
        log.info("stop requested for thread %s", ctx.thread_id)
    return tui.render_stop(requested)


def _help(ctx, args):
    return tui.render_help()


_COMMANDS = {"status": _status, "sessions": _sessions, "open": _open,
             "tail": _tail, "stop": _stop, "help": _help}


def respond(cmd, args, ctx):
    """Answer a command in-thread. Never raises."""
    handler = _COMMANDS.get(cmd)
    try:
        result = handler(ctx, args) if handler else tui.render_help(cmd)
        if result is None:
            return
        plain, html = result
        gmail.send_reply(ctx.svc, ctx.sender_addr, ctx.subject, plain,
                         ctx.thread_id, ctx.msg_id_header, ctx.references,
                         html=html)
        log.info("command /%s answered (thread %s)", cmd, ctx.thread_id)
    except Exception:
        log.exception("command /%s failed", cmd)