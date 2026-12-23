"""In-memory per-thread run state: event ring buffer, tool log, token totals.

Powers the /status and /tail commands and the TUI-style digest emails.
Volatile by design: state is rebuilt per run and a daemon restart loses it
(the mailbox remains the source of truth). One RunState per thread, replaced
when a new run begins on that thread.
"""
import threading
import time
from collections import deque

from . import parse

MAX_EVENTS = 60          # ring buffer depth for /tail and digests
MAX_TOOLS = 50           # tool log depth for the summary email


class RunState:
    def __init__(self, thread_id, subject, session_id, backend):
        self.thread_id = thread_id
        self.subject = subject
        self.session_id = session_id
        self.backend = backend
        self.started = time.time()
        self.last_activity = time.time()
        self.status = "running"   # running | done | error | timeout | stopped
        self.steps = 0
        self.tokens_in = 0
        self.tokens_out = 0
        self.cost = 0.0
        # per-step tok/s samples: "read" = input-token processing speed,
        # "write" = output-token generation speed (opencode step_finish events)
        self.rates_in = []
        self.rates_out = []
        self._last_step_t = self.started
        self.tools = []           # [{name, input, output, exit, status, t}]
        self.events = deque(maxlen=MAX_EVENTS)
        self.stop_requested = threading.Event()

    def duration(self):
        return max(0, int(self.last_activity - self.started))


_lock = threading.RLock()
_runs = {}


def begin(thread_id, subject, session_id, backend):
    """Start (or restart) the run state for a thread; returns the RunState."""
    with _lock:
        state = RunState(thread_id, subject, session_id, backend)
        _runs[thread_id] = state
        return state


def get(thread_id):
    with _lock:
        return _runs.get(thread_id)


def finish(thread_id, status):
    with _lock:
        state = _runs.get(thread_id)
        if state is not None:
            state.status = status
            state.last_activity = time.time()


def recent(thread_id, n=10):
    state = get(thread_id)
    return list(state.events)[-n:] if state else []


def all_runs():
    with _lock:
        return list(_runs.values())


# ---------- event recording ----------

def record(state, kind, payload):
    """Record one backend event (kind: tool | tool_result | text | step | error).

    Called from the dispatch on_event wrapper; never raises into the backend.
    """
    if state is None:
        return
    now = time.time()
    try:
        with _lock:
            state.events.append({"t": now, "kind": kind,
                                 "line": _describe(kind, payload)})
            state.last_activity = now
            if kind == "tool":
                state.tools.append({
                    "name": str((payload or {}).get("name") or "tool"),
                    "input": (payload or {}).get("input"),
                    "output": None, "exit": None, "status": "running", "t": now})
                if len(state.tools) > MAX_TOOLS:
                    del state.tools[:len(state.tools) - MAX_TOOLS]
            elif kind == "tool_result":
                payload = payload or {}
                entry = _find_open(state, str(payload.get("name") or "tool"))
                out = str(payload.get("output") or "")
                if entry is not None:
                    entry.update(output=out, exit=payload.get("exit"),
                                 status=str(payload.get("status") or "completed"),
                                 t=now)
                else:
                    state.tools.append({
                        "name": str(payload.get("name") or "tool"),
                        "input": None, "output": out,
                        "exit": payload.get("exit"),
                        "status": str(payload.get("status") or "completed"),
                        "t": now})
            elif kind == "step":
                state.steps += 1
                tokens = (payload or {}).get("tokens") or {}
                step_in = _as_int(tokens.get("input"))
                step_out = _as_int(tokens.get("output"))
                state.tokens_in += step_in
                state.tokens_out += step_out
                state.cost += _as_float((payload or {}).get("cost"))
                # tok/s samples over this step's duration (event timestamps are
                # epoch ms; fall back to wall-clock when absent)
                t_ms = _as_float((payload or {}).get("t"))
                t = t_ms / 1000.0 if t_ms > 0 else now
                dur = t - state._last_step_t
                state._last_step_t = t
                if dur > 0.05:
                    if step_in > 0:
                        state.rates_in.append(step_in / dur)
                    if step_out > 0:
                        state.rates_out.append(step_out / dur)
    except Exception:
        # run-state bookkeeping must never break an agent run
        pass


def _find_open(state, name):
    for entry in reversed(state.tools):
        if entry["name"] == name and entry["status"] == "running":
            return entry
    return None


def _as_int(value):
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _as_float(value):
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _describe(kind, payload):
    """One-line human description of an event (for /tail and digests)."""
    payload = payload or {}
    if kind == "tool":
        return f"{payload.get('name', 'tool')}: " \
               f"{parse.summarize_tool_input(payload.get('input'), 120)}"
    if kind == "tool_result":
        out = " ".join(str(payload.get("output") or "").split())[:120]
        exit_code = payload.get("exit")
        suffix = f" exit={exit_code}" if exit_code is not None else ""
        return f"{payload.get('name', 'tool')} done{suffix}: {out}"
    if kind == "text":
        return " ".join(str(payload).split())[:160]
    if kind == "step":
        tokens = payload.get("tokens") or {}
        return (f"step: +{_as_int(tokens.get('input'))} in / "
                f"+{_as_int(tokens.get('output'))} out")
    if kind == "error":
        return f"error: {str(payload)[:160]}"
    return f"{kind}: {str(payload)[:120]}"