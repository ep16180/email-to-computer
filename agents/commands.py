"""Reply commands: /status /sessions /open <n> /tail [n] /stop /opencode
/resume <n|id> /delete <n|id> /agents [n|now] /models [n|now] /terminal
/new /help (/agent and /model are aliases of /agents and /models).

Commands are answered locally by the daemon — no agent run, no quota. They
are handled by the main poll loop, so while a run is executing a command
reply lands after that run finishes (the daemon processes one message at a
time). During an approval wait the ApprovalsManager itself honours /yes,
/no and /stop (a "/"-prefixed decision word counts as that decision).

respond() never raises: a failing command is logged and the message is still
marked processed by the caller, so one bad reply can't wedge the queue.
"""
import logging
import time
import uuid

from agents import terminal, tui, ui
from core import gmail, runstate, sessions
from core.config import TERMINAL_ENABLED

log = logging.getLogger("email-agent")


class CommandContext:
    def __init__(self, svc, sender_addr, subject, thread_id, msg_id, msg_id_header,
                 references, labels, thread_sessions, backend=None):
        self.svc = svc
        self.sender_addr = sender_addr
        self.subject = subject
        self.thread_id = thread_id
        self.msg_id = msg_id
        self.msg_id_header = msg_id_header
        self.references = references
        self.labels = labels
        self.thread_sessions = thread_sessions
        self.backend = backend
        # set by a command that implies a follow-up agent request (e.g.
        # "/resume 3 -s"); dispatch runs it when the email has no explicit
        # request below the command lines
        self.implicit_request = None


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


LIST_LIMIT = 200       # aligned window: everything /opencode can show, /resume accepts
LISTING_TTL = 900      # seconds a /opencode snapshot stays valid for /resume <n>

# thread_id -> (rows, ts): binds /resume <n> to the listing the user actually
# saw, so a reorder between the two commands cannot attach the wrong session
_listing_cache = {}
# same snapshot binding for /agents and /models number switches
_agent_listing_cache = {}
_model_listing_cache = {}


def _attached_ids(ctx):
    """Session ids attached to THIS thread only.

    The marker must not leak attachment info across Gmail threads: only the
    current thread's own session is marked '<- this thread'.
    """
    cur = sessions.session_info(ctx.thread_sessions.get(ctx.thread_id))["session_id"]
    return {cur} if cur else set()


def _opencode(ctx, args):
    """/opencode [n] — list the opencode server's sessions (TUI + email)."""
    lister = getattr(ctx.backend, "list_sessions", None) if ctx.backend else None
    if lister is None:
        backend = ctx.backend.name if ctx.backend else "?"
        return tui.render_plain_notice(
            f"/opencode needs the opencode backend (current: {backend})")
    limit = 50
    if args:
        try:
            # int() accepts unicode digits and rejects look-alikes like '²'
            limit = max(1, min(LIST_LIMIT, int(args[0])))
        except ValueError:
            return tui.render_plain_notice(
                f"usage: /opencode [n]  (1-{LIST_LIMIT} sessions to list)")
    try:
        rows = lister(limit)
    except Exception as exc:
        return tui.render_plain_notice(f"could not list sessions: {exc}")
    _listing_cache[ctx.thread_id] = (rows, time.time())
    return tui.render_opencode_sessions(rows, _attached_ids(ctx))


SUMMARIZE_PROMPT = (
    "Summarize what has been done in this session so far: the goal, the key "
    "steps taken, results and decisions, and anything left unfinished. Be concise.")


def _resume(ctx, args):
    """/resume <n|ses_…> [-s] — attach this thread; -s auto-summarizes it."""
    lister = getattr(ctx.backend, "list_sessions", None) if ctx.backend else None
    if lister is None:
        backend = ctx.backend.name if ctx.backend else "?"
        return tui.render_plain_notice(
            f"/resume needs the opencode backend (current: {backend})")
    flags = [a for a in args if a.startswith("-")]
    positional = [a for a in args if not a.startswith("-")]
    unknown = [f for f in flags if f != "-s"]
    if unknown:
        return tui.render_plain_notice(
            f"unknown flag: {' '.join(unknown)} — "
            "usage: /resume <n|ses_…> [-s]")
    summarize = "-s" in flags
    if not positional:
        return tui.render_plain_notice(
            "usage: /resume <n>  (n from /opencode)  or  /resume ses_… id  "
            "[-s: auto-summarize after attaching]")
    try:
        rows = lister(LIST_LIMIT)
    except Exception as exc:
        return tui.render_plain_notice(f"could not list sessions: {exc}")
    by_id = {r["id"]: r for r in rows}
    arg = positional[0]
    target = None
    if arg.startswith("ses_"):
        # validate against the listing: --session CREATES unknown ids, so a
        # typo must not silently start a fresh session
        target = by_id.get(arg)
        if target is None:
            return tui.render_plain_notice(
                f"session {arg} not found in the last {LIST_LIMIT} — "
                "run /opencode to browse")
    else:
        try:
            n = int(arg)
        except ValueError:
            return tui.render_plain_notice(
                f"unknown target {arg!r} — use a number from /opencode or a ses_… id")
        # numbers resolve against THIS thread's recent /opencode snapshot when
        # one is fresh and covers the number (the listing the user saw); a
        # number beyond the snapshot falls back to the current listing — there
        # is nothing to bind to, so no drift risk. Either way the id must
        # still exist server-side
        snap = _listing_cache.get(ctx.thread_id)
        source = rows
        if snap and time.time() - snap[1] <= LISTING_TTL and n <= len(snap[0]):
            source = snap[0]
        if n < 1 or n > len(source):
            return tui.render_plain_notice(
                f"no session #{n} (there are {len(source)}) — run /opencode")
        target = source[n - 1]
        if target["id"] not in by_id:
            _listing_cache.pop(ctx.thread_id, None)
            return tui.render_plain_notice(
                "that session is no longer listed — run /opencode and retry")
    entry = sessions.session_info(ctx.thread_sessions.get(ctx.thread_id))
    entry["session_id"] = target["id"]
    entry["status"] = "resumed"
    entry["updated"] = time.time()
    note = ("auto-summarize (-s): the summary follows as the next reply."
            if summarize else None)
    result = _commit_attach(
        ctx, entry, lambda: tui.render_resume(target, note=note),
        f"thread {ctx.thread_id} attached to session {target['id']}")
    if (summarize
            and sessions.session_info(
                ctx.thread_sessions.get(ctx.thread_id))["session_id"] == target["id"]):
        # the attach committed: dispatch falls through to an agent run with
        # this prompt (only when the email has no explicit request of its own)
        ctx.implicit_request = SUMMARIZE_PROMPT
    return result


def _split_agents(rows):
    """Visible agents split into switchable primary modes and subagents."""
    primary = [a for a in rows if not a.get("hidden")
               and a.get("mode") in ("primary", "all")]
    subagents = [a for a in rows if not a.get("hidden")
                 and a.get("mode") not in ("primary", "all")]
    return primary, subagents


def _pref_entry(ctx):
    """sessions.json entry for this thread, creating a fresh session id if absent."""
    entry = sessions.session_info(ctx.thread_sessions.get(ctx.thread_id))
    if not entry.get("session_id"):
        fresh = (ctx.backend.new_session_id() if ctx.backend is not None
                 else "ses_" + uuid.uuid4().hex[:22])
        entry["session_id"] = fresh
        entry["title"] = ctx.subject
        entry["status"] = "new"
        entry["updated"] = time.time()
    return entry


def _backend_default(ctx, resolver_name, attr_name):
    """Resolve a backend default (model/agent), tolerating resolver errors."""
    if ctx.backend is None:
        return None
    resolver = getattr(ctx.backend, resolver_name, None)
    if callable(resolver):
        try:
            value = resolver()
        except Exception:
            value = None
        if value:
            return str(value)
    value = getattr(ctx.backend, attr_name, None)
    return str(value) if value else None


def _default_agent(ctx):
    return _backend_default(ctx, "resolve_default_agent", "default_agent")


def _default_model(ctx):
    return _backend_default(ctx, "resolve_default_model", "default_model")


def _agents(ctx, args):
    """/agents — list agents / tell current; /agents <n|default> switches this thread."""
    lister = getattr(ctx.backend, "list_agents", None) if ctx.backend else None
    if lister is None:
        backend = ctx.backend.name if ctx.backend else "?"
        return tui.render_plain_notice(
            f"/agents needs the opencode backend (current: {backend})")
    if len(args) > 1 or (args and args[0].startswith("-")):
        return tui.render_plain_notice(
            "usage: /agents [n|now|default]  (n from the /agents listing)")
    if not args:
        try:
            rows = lister()
        except Exception as exc:
            return tui.render_plain_notice(f"could not list agents: {exc}")
        primary, subagents = _split_agents(rows)
        _agent_listing_cache[ctx.thread_id] = (primary, time.time())
        entry = sessions.session_info(ctx.thread_sessions.get(ctx.thread_id))
        return tui.render_agents(primary, subagents, current=entry.get("agent"),
                                 default=_default_agent(ctx))
    arg = args[0]
    if arg == "now":
        entry = sessions.session_info(ctx.thread_sessions.get(ctx.thread_id))
        override = entry.get("agent")
        active = override or _default_agent(ctx)
        return tui.render_current_agent(active, is_override=bool(override))
    if arg == "default":
        default = _default_agent(ctx)
        existing = sessions.session_info(ctx.thread_sessions.get(ctx.thread_id))
        if ctx.thread_id not in ctx.thread_sessions or not existing.get("agent"):
            return tui.render_agent_selected(None, reset=True, default=default)
        existing.pop("agent", None)
        existing["updated"] = time.time()
        return _commit_attach(
            ctx, existing,
            lambda: tui.render_agent_selected(None, reset=True, default=default),
            f"thread {ctx.thread_id} agent override cleared")
    try:
        rows = lister()
    except Exception as exc:
        return tui.render_plain_notice(f"could not list agents: {exc}")
    primary, _ = _split_agents(rows)
    by_id = {a["id"]: a for a in primary}
    try:
        n = int(arg)
    except ValueError:
        return tui.render_plain_notice(
            f"unknown target {arg!r} — use a number from /agents, 'now' or 'default'")
    snap = _agent_listing_cache.get(ctx.thread_id)
    source = primary
    if snap and time.time() - snap[1] <= LISTING_TTL and n <= len(snap[0]):
        source = snap[0]
    if n < 1 or n > len(source):
        return tui.render_plain_notice(
            f"no agent #{n} (there are {len(source)}) — run /agents")
    target = source[n - 1]
    if target["id"] not in by_id:
        _agent_listing_cache.pop(ctx.thread_id, None)
        return tui.render_plain_notice(
            "that agent is no longer available — run /agents and retry")
    entry = _pref_entry(ctx)
    entry["agent"] = target["id"]
    entry["updated"] = time.time()
    return _commit_attach(
        ctx, entry, lambda: tui.render_agent_selected(target),
        f"thread {ctx.thread_id} agent set: {target['id']}")


def _models(ctx, args):
    """/models — list models / tell current; /models <n|default> switches this thread."""
    lister = getattr(ctx.backend, "list_models", None) if ctx.backend else None
    if lister is None:
        backend = ctx.backend.name if ctx.backend else "?"
        return tui.render_plain_notice(
            f"/models needs the opencode backend (current: {backend})")
    if len(args) > 1 or (args and args[0].startswith("-")):
        return tui.render_plain_notice(
            "usage: /models [n|now|default]  (n from the /models listing)")
    if not args:
        try:
            rows = lister()
        except Exception as exc:
            return tui.render_plain_notice(f"could not list models: {exc}")
        _model_listing_cache[ctx.thread_id] = (rows, time.time())
        entry = sessions.session_info(ctx.thread_sessions.get(ctx.thread_id))
        override = entry.get("model")
        default = _default_model(ctx)
        return tui.render_models(rows, current=override or default,
                                 is_override=bool(override))
    arg = args[0]
    default = _default_model(ctx)
    if arg == "now":
        entry = sessions.session_info(ctx.thread_sessions.get(ctx.thread_id))
        override = entry.get("model")
        active = override or default
        return tui.render_current_model(active, is_override=bool(override))
    if arg == "default":
        existing = sessions.session_info(ctx.thread_sessions.get(ctx.thread_id))
        if ctx.thread_id not in ctx.thread_sessions or not existing.get("model"):
            return tui.render_model_selected(None, reset=True, default=default)
        existing.pop("model", None)
        existing["updated"] = time.time()
        return _commit_attach(
            ctx, existing,
            lambda: tui.render_model_selected(None, reset=True, default=default),
            f"thread {ctx.thread_id} model override cleared")
    try:
        rows = lister()
    except Exception as exc:
        return tui.render_plain_notice(f"could not list models: {exc}")
    known = set(rows)
    try:
        n = int(arg)
    except ValueError:
        return tui.render_plain_notice(
            f"unknown target {arg!r} — use a number from /models, 'now' or 'default'")
    snap = _model_listing_cache.get(ctx.thread_id)
    source = rows
    if snap and time.time() - snap[1] <= LISTING_TTL and n <= len(snap[0]):
        source = snap[0]
    if n < 1 or n > len(source):
        return tui.render_plain_notice(
            f"no model #{n} (there are {len(source)}) — run /models")
    target = source[n - 1]
    if target not in known:
        _model_listing_cache.pop(ctx.thread_id, None)
        return tui.render_plain_notice(
            "that model is no longer available — run /models and retry")
    entry = _pref_entry(ctx)
    entry["model"] = target
    entry["updated"] = time.time()
    return _commit_attach(
        ctx, entry, lambda: tui.render_model_selected(target),
        f"thread {ctx.thread_id} model set: {target}")


def _terminal(ctx, args):
    """/terminal [enter|exit|status] [-nc|-yc] — shell-command mode for this thread.

    Terminal mode: every message below is executed directly in the shell (no
    AI in the loop). Non-strict (default, -yc): daemon commands keep working.
    Bare (-nc): only /terminal and /stop stay intercepted. The flag lives in
    the thread's sessions.json entry; dispatch.py acts on it.
    """
    flags = [a for a in args if a.startswith("-")]
    words = [a for a in args if not a.startswith("-")]
    unknown = [f for f in flags if f not in ("-nc", "-yc")]
    if unknown or ("-nc" in flags and "-yc" in flags) or len(words) > 1:
        return tui.render_plain_notice(
            "usage: /terminal [enter|exit|status] [-nc|-yc]  "
            "(-nc: bare interception — only /terminal and /stop stay commands)")
    bare = "-nc" in flags
    verb = words[0].lower() if words else "enter"
    if verb not in ("enter", "exit", "status"):
        return tui.render_plain_notice(
            f"unknown target {words[0]!r} — usage: "
            "/terminal [enter|exit|status] [-nc|-yc]")
    if verb == "enter" and not TERMINAL_ENABLED:
        return tui.render_plain_notice(
            "terminal commands are disabled by config (terminal_enabled: false)")
    info = sessions.session_info(ctx.thread_sessions.get(ctx.thread_id))
    on = bool(info.get("terminal"))
    if verb == "status":
        if not TERMINAL_ENABLED:
            return tui.render_plain_notice(
                "terminal commands are disabled by config "
                f"(terminal_enabled: false). current mode: {'terminal' if on else 'agent'}")
        return tui.render_terminal_status(on, bool(info.get("terminal_bare")))
    if verb == "exit":
        if not on:
            return tui.render_plain_notice("this thread is already in agent mode")
        info.pop("terminal", None)
        info.pop("terminal_bare", None)
        info["updated"] = time.time()
        tui.MODE_LABEL = "agent mode"  # the banner must show the NEW mode
        return _commit_attach(
            ctx, info, lambda: tui.render_terminal_exit(),
            f"thread {ctx.thread_id} terminal mode off")
    if on and bool(info.get("terminal_bare")) == bare:
        return tui.render_plain_notice(
            f"already in terminal mode ({'bare (-nc)' if bare else 'non-strict'}) — "
            "/terminal exit to leave, or the other flag to switch")
    entry = _pref_entry(ctx)
    entry["terminal"] = True
    entry["terminal_bare"] = bare
    entry["updated"] = time.time()
    tui.MODE_LABEL = "terminal mode (bare)" if bare else "terminal mode"
    return _commit_attach(
        ctx, entry, lambda: tui.render_terminal_enter(bare, terminal.TIMEOUT),
        f"thread {ctx.thread_id} terminal mode on "
        f"({'bare' if bare else 'non-strict'})")


def _delete(ctx, args):
    """/delete <n|ses_…> — permanently delete an opencode session."""
    lister = getattr(ctx.backend, "list_sessions", None) if ctx.backend else None
    deleter = getattr(ctx.backend, "delete_session", None) if ctx.backend else None
    if lister is None or deleter is None:
        backend = ctx.backend.name if ctx.backend else "?"
        return tui.render_plain_notice(
            f"/delete needs the opencode backend (current: {backend})")
    if len(args) != 1 or args[0].startswith("-"):
        return tui.render_plain_notice(
            "usage: /delete <n|ses_…>  (n from /opencode; deletes the session "
            "and its child sessions permanently)")
    arg = args[0]
    try:
        rows = lister(LIST_LIMIT)
    except Exception as exc:
        return tui.render_plain_notice(f"could not list sessions: {exc}")
    by_id = {r["id"]: r for r in rows}
    if arg.startswith("ses_"):
        target = by_id.get(arg)
        if target is None:
            return tui.render_plain_notice(
                f"session {arg} not found in the last {LIST_LIMIT} — "
                "run /opencode to browse")
    else:
        try:
            n = int(arg)
        except ValueError:
            return tui.render_plain_notice(
                f"unknown target {arg!r} — use a number from /opencode or a ses_… id")
        # bind numbers to the listing the user last saw so a reorder between
        # /opencode and /delete cannot delete the wrong session; the chosen
        # id must still exist server-side
        snap = _listing_cache.get(ctx.thread_id)
        source = rows
        if snap and time.time() - snap[1] <= LISTING_TTL and n <= len(snap[0]):
            source = snap[0]
        if n < 1 or n > len(source):
            return tui.render_plain_notice(
                f"no session #{n} (there are {len(source)}) — run /opencode")
        target = source[n - 1]
        if target["id"] not in by_id:
            _listing_cache.pop(ctx.thread_id, None)
            return tui.render_plain_notice(
                "that session is no longer listed — run /opencode and retry")
    try:
        deleter(target["id"])
    except Exception as exc:
        return tui.render_plain_notice(
            f"could not delete session {target['id']}: {exc}")
    # forget any Gmail thread mappings that pointed at the deleted session:
    # their next email starts a fresh session instead of resurrecting the id
    affected = [tid for tid, value in ctx.thread_sessions.items()
                if sessions.session_info(value)["session_id"] == target["id"]]
    prev = {tid: ctx.thread_sessions.get(tid) for tid in affected}
    for tid in affected:
        ctx.thread_sessions.pop(tid, None)
    try:
        result = tui.render_delete(target, len(affected))
        if affected:
            sessions.save_sessions(ctx.thread_sessions)
    except Exception:
        for tid, value in prev.items():
            if value is not None:
                ctx.thread_sessions[tid] = value
        log.exception("session mapping cleanup after delete failed; rolled back")
        return tui.render_plain_notice(
            f"session {target['id']} was deleted on the server, but updating "
            "the local thread mapping failed — try /new on the affected thread")
    log.info("deleted opencode session %s (%d thread mapping(s) detached)",
             target["id"], len(affected))
    return result


def _new(ctx, args):
    """/new — detach this thread; the next email starts a fresh session."""
    entry = sessions.session_info(ctx.thread_sessions.get(ctx.thread_id))
    old = entry.get("session_id") or "(none)"
    if ctx.backend is not None:
        fresh = ctx.backend.new_session_id()
    else:
        # opencode requires the ses_ prefix; keep it even on the fallback path
        fresh = "ses_" + uuid.uuid4().hex[:22]
    entry["session_id"] = fresh
    entry["status"] = "new"
    entry["updated"] = time.time()
    _listing_cache.pop(ctx.thread_id, None)  # snapshot is stale after detaching
    return _commit_attach(
        ctx, entry, lambda: tui.render_new(old, fresh),
        f"thread {ctx.thread_id} detached: {old} -> {fresh}")


def _commit_attach(ctx, entry, render_fn, log_msg):
    """Commit `entry` as this thread's mapping: render FIRST, then save.

    Any failure rolls the in-memory mapping back, so a mutation is never
    left without a user-facing confirmation (and disk/memory can't diverge).
    """
    prev = ctx.thread_sessions.get(ctx.thread_id)
    ctx.thread_sessions[ctx.thread_id] = entry
    try:
        result = render_fn()                    # render before touching disk
        sessions.save_sessions(ctx.thread_sessions)
    except Exception:
        if prev is None:
            ctx.thread_sessions.pop(ctx.thread_id, None)
        else:
            ctx.thread_sessions[ctx.thread_id] = prev
        log.exception("session mapping change failed; rolled back")
        return tui.render_plain_notice(
            "could not update the session mapping — try again")
    if log_msg:
        log.info(log_msg)
    return result


_COMMANDS = {"status": _status, "sessions": _sessions, "open": _open,
             "tail": _tail, "stop": _stop, "help": _help,
             "opencode": _opencode, "oc": _opencode,
             "resume": _resume, "delete": _delete, "new": _new,
             "agents": _agents, "agent": _agents,
             "models": _models, "model": _models, "terminal": _terminal}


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