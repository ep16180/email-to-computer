"""OpenCode agent backend: headless `opencode run` invocations.

Talks to the opencode CLI as a subprocess (v2 `run --format json` event
stream) and is driven by agents/dispatch.py as a backend. Per-thread
conversations map to opencode sessions: each email thread gets one
`ses_...` session id, passed via --session (created on first use, continued
afterwards). Agent and model overrides selected per thread are passed via
--agent / --model.
"""
import json
import logging
import re
import secrets
import shutil
import subprocess
import threading

from agents import procutil
from core import parse
from core.config import (AGENT_CWD, CFG, OPENCODE_AUTO_APPROVE,
                         OPENCODE_TIMEOUT)

log = logging.getLogger("email-agent")

OPENCODE_BIN = shutil.which(str(CFG["opencode_bin"])) or str(CFG["opencode_bin"])
_tool_input_summary = parse.summarize_tool_input

# ---------- backend interface (see agents/dispatch.py) ----------

name = "opencode"
timeout = OPENCODE_TIMEOUT
supports_approvals = False  # email approval gates are qwen-hook based
default_model = CFG.get("opencode_model")
default_agent = "build"  # opencode's built-in default primary agent


def new_session_id():
    # opencode requires session ids to start with "ses"; --session creates
    # the session if it does not exist yet
    return "ses_" + secrets.token_hex(11)


def run_agent(prompt, session_id, resume, attachments=(), on_event=None, title=None,
              stop_event=None, session_out=None, agent=None, model=None):
    return _run_opencode(prompt, session_id, resume, attachments=attachments,
                         on_event=on_event, title=title, stop_event=stop_event,
                         session_out=session_out, agent=agent, model=model)


# ---------- opencode subprocess ----------

def session_title(title):
    # one line, bounded — the session list stays scannable
    return (" ".join(str(title or "").split()) or "email-agent")[:80]


def list_sessions(limit=50):
    """Discover opencode's own sessions via the CLI (newest first).

    Includes sessions started directly in the opencode TUI from ANY
    directory — the server-side session store is global, so the daemon can
    attach an email thread to one of them with --session. Returns
    [{id, title, updated(ms), directory}]; raises on CLI failure.
    """
    args = [OPENCODE_BIN, "session", "list", "--format", "json",
            "-n", str(max(1, int(limit)))]
    proc = subprocess.run(args, capture_output=True, text=True, timeout=30,
                          cwd=AGENT_CWD)
    if proc.returncode != 0:
        raise RuntimeError("opencode session list failed: "
                           f"{proc.stderr.strip()[:200]}")
    try:
        data = json.loads(proc.stdout or "[]")
    except ValueError:
        raise RuntimeError("opencode session list: unparseable output "
                           f"{proc.stdout.strip()[:200]!r}")
    out = []
    for s in data if isinstance(data, list) else []:
        if not isinstance(s, dict):
            continue
        sid = str(s.get("id") or "")
        if not sid:
            continue
        try:
            updated = int(s.get("updated") or 0)
        except (TypeError, ValueError):
            updated = 0
        out.append({"id": sid,
                    "title": " ".join(str(s.get("title") or "").split())[:80],
                    "updated": updated,
                    "directory": str(s.get("directory") or "")})
    return out


_SESSION_ID_RE = re.compile(r"ses_[A-Za-z0-9_-]{1,128}")
# first char may not be "-": values are passed as separate argv elements after
# --agent/--model, and a leading dash would be parsed as a flag
_AGENT_ID_RE = re.compile(r"[A-Za-z0-9_./][A-Za-z0-9_./-]{0,119}")
_MODEL_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./#-]{0,199}")


def list_agents():
    """List opencode's agents via `opencode debug agents` (JSON).

    Returns [{id, name, description, mode, hidden}]; includes subagents and
    hidden maintenance agents — callers decide what to show/allow. Raises
    RuntimeError on CLI failure.
    """
    proc = subprocess.run([OPENCODE_BIN, "debug", "agents"],
                          capture_output=True, text=True, timeout=30,
                          cwd=AGENT_CWD)
    if proc.returncode != 0:
        raise RuntimeError("opencode debug agents failed: "
                           f"{(proc.stderr or proc.stdout).strip()[:200]}")
    try:
        data = json.loads(proc.stdout or "[]")
    except ValueError:
        raise RuntimeError("opencode debug agents: unparseable output "
                           f"{proc.stdout.strip()[:200]!r}")
    out = []
    for a in data if isinstance(data, list) else []:
        if not isinstance(a, dict):
            continue
        aid = str(a.get("id") or "")
        if not aid or not _AGENT_ID_RE.fullmatch(aid):
            continue
        out.append({"id": aid,
                    "name": " ".join(str(a.get("name") or aid).split())[:80],
                    "description": " ".join(str(a.get("description") or "").split())[:160],
                    "mode": str(a.get("mode") or "primary").lower(),
                    "hidden": bool(a.get("hidden"))})
    return out


def list_models():
    """List models exposed by `opencode models` (one provider/model per line).

    Returns a de-duplicated list in CLI order; raises on CLI failure.
    """
    proc = subprocess.run([OPENCODE_BIN, "models"],
                          capture_output=True, text=True, timeout=30,
                          cwd=AGENT_CWD)
    if proc.returncode != 0:
        raise RuntimeError("opencode models failed: "
                           f"{(proc.stderr or proc.stdout).strip()[:200]}")
    out, seen = [], set()
    for line in (proc.stdout or "").splitlines():
        model = line.strip()
        if not model or not _MODEL_RE.fullmatch(model) or model in seen:
            continue
        seen.add(model)
        out.append(model)
    return out


def resolve_default_model():
    """The model a run with no per-thread override will actually use:
    config.json opencode_model first, else opencode's own config default."""
    configured = CFG.get("opencode_model")
    if configured:
        return str(configured)
    return opencode_config_model()


def opencode_config_model():
    """Best-effort read of opencode's configured default model.

    `opencode debug config` lists config sources with a normalized `info`
    object (`model: {providerID, model}` or `provider/model`). Returns None
    on any failure — callers treat it as "opencode default unknown".
    """
    try:
        proc = subprocess.run([OPENCODE_BIN, "debug", "config"],
                              capture_output=True, text=True, timeout=15,
                              cwd=AGENT_CWD)
        if proc.returncode != 0:
            return None
        data = json.loads(proc.stdout or "[]")
    except Exception:
        return None
    found = None
    for entry in data if isinstance(data, list) else [data]:
        info = entry.get("info") if isinstance(entry, dict) else None
        if not isinstance(info, dict):
            continue
        m = info.get("model")
        full = ""
        if isinstance(m, str):
            full = m.strip()
        elif isinstance(m, dict):
            prov = str(m.get("providerID") or m.get("provider") or "").strip()
            mid = str(m.get("model") or m.get("modelID") or "").strip()
            full = f"{prov}/{mid}" if prov and mid else ""
        if full and _MODEL_RE.fullmatch(full):
            found = full  # later config sources override earlier ones
    return found


def delete_session(session_id):
    """Permanently delete an opencode session (and its child sessions).

    The id is re-validated and passed as a single argv element (never a
    shell); raises RuntimeError on an invalid id or CLI failure.
    """
    sid = str(session_id or "")
    if not _SESSION_ID_RE.fullmatch(sid):
        raise RuntimeError(f"invalid session id: {sid[:80]!r}")
    proc = subprocess.run([OPENCODE_BIN, "session", "delete", sid],
                          capture_output=True, text=True, timeout=30,
                          cwd=AGENT_CWD)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[:200]
        raise RuntimeError(f"opencode session delete failed: {detail}")


def build_args(session_id, attachments=(), title=None, agent=None, model=None):
    if str(session_id).startswith("-"):
        raise ValueError(f"invalid session id: {session_id!r}")
    if agent and str(agent).startswith("-"):
        raise ValueError(f"invalid agent override: {agent!r}")
    effective_model = model or CFG.get("opencode_model")
    if effective_model and str(effective_model).startswith("-"):
        raise ValueError(f"invalid model override: {effective_model!r}")
    base = [OPENCODE_BIN, "run", "--format", "json",
            "--session", session_id, "--title", session_title(title)]
    if OPENCODE_AUTO_APPROVE:
        base.append("--auto")
    if effective_model:
        base += ["--model", str(effective_model)]
    if agent:
        base += ["--agent", str(agent)]
    base += [str(a) for a in CFG.get("opencode_args") or []]
    for path in attachments:
        base += ["--file", str(path)]
    return base


def _drain_stderr(proc, chunks):
    """Read stderr on a background thread so a chatty child can never fill
    the pipe buffer and deadlock against our stdout-only reading."""
    def drain():
        try:
            data = proc.stderr.read()
        except (ValueError, OSError):
            data = ""
        if data:
            chunks.append(data)
    t = threading.Thread(target=drain, daemon=True)
    t.start()
    return t


def _consume_stream(proc, on_event=None, stop_event=None):
    """Consume a running `opencode run --format json` process.

    Returns the final answer text (text parts after the last tool call),
    or None if the process failed before producing any answer text.
    Raises subprocess.TimeoutExpired on watchdog kill. When `stop_event`
    is set, the process is terminated at the next event boundary and None
    is returned (the caller renders a "stopped" summary).
    """
    timed_out = threading.Event()
    finished = threading.Event()
    stderr_chunks = []
    stderr_thread = _drain_stderr(proc, stderr_chunks)

    def watchdog():
        # wait on `finished` so the thread exits as soon as the stream ends;
        # it only fires when the run genuinely exceeds the timeout budget
        if finished.wait(OPENCODE_TIMEOUT):
            return
        if proc.poll() is not None:  # exited on its own just in time
            finished.set()
            return
        timed_out.set()
        procutil.kill_group(proc)

    threading.Thread(target=watchdog, daemon=True).start()

    answer_parts = []   # text of the current (post-tool) segment
    error_text = []
    stopped = False
    try:
        for line in procutil.iter_stdout_lines(proc):
            if stop_event is not None and stop_event.is_set():
                log.info("stop requested; terminating opencode")
                stopped = True
                procutil.kill_group(proc)
                break
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            etype = ev.get("type")
            part = ev.get("part") or {}
            if etype == "text":
                text = (part.get("text") or "").strip()
                if text:
                    log.info("agent> %s", text[:300])
                    _emit(on_event, "text", text)
                    answer_parts.append(text)
            elif etype == "tool_use":
                state = part.get("state") or {}
                tool = part.get("tool") or state.get("title") or "tool"
                tool_input = state.get("input")
                log.info("tool> %s %s", tool, _tool_input_summary(tool_input))
                _emit(on_event, "tool", {"name": tool, "input": tool_input})
                status = str(state.get("status") or "")
                if status in ("completed", "error"):
                    # v2 delivers the finished part in one event: surface the
                    # output too (digests and the summary tool log use it)
                    md = (state.get("metadata") or {}).get("metadata") or {}
                    _emit(on_event, "tool_result",
                          {"name": tool, "output": state.get("output") or "",
                           "exit": md.get("exit"), "status": status})
                # narration before a tool call is process noise, not the reply
                answer_parts = []
            elif etype == "step_finish":
                tokens = part.get("tokens") or {}
                _emit(on_event, "step", {"tokens": tokens,
                                         "cost": part.get("cost") or 0,
                                         "reason": part.get("reason"),
                                         "t": ev.get("timestamp")})
            elif etype == "error":
                err = ev.get("error") or {}
                error_text.append(str(err.get("message") or err))
                log.error("opencode error event: %s", error_text[-1][:500])
                _emit(on_event, "error", error_text[-1])
    finally:
        finished.set()

    rc = proc.wait()
    stderr_thread.join(timeout=5)
    if stopped:
        # user-requested stop: "" tells the caller to render a stopped summary
        # (never retried as a failed session)
        return ""
    # a watchdog kill (rc!=0) is a genuine timeout; a normal exit racing the
    # watchdog (rc==0) still returns whatever answer was produced
    if timed_out.is_set() and rc != 0:
        raise subprocess.TimeoutExpired(proc.args, OPENCODE_TIMEOUT)
    if rc != 0:
        stderr_tail = "".join(stderr_chunks)[-2000:]
        log.warning("opencode stream exited rc=%s: %s%s", rc, stderr_tail,
                    (" | " + " | ".join(error_text)) if error_text else "")
        return None
    if not answer_parts:
        if error_text:
            log.warning("opencode produced no answer: %s", " | ".join(error_text)[:500])
        return None
    return "\n\n".join(answer_parts)


def _emit(on_event, kind, payload):
    if on_event is None:
        return
    try:
        on_event(kind, payload)
    except Exception:
        log.exception("progress callback failed")


def _prompt_arg(prompt):
    """A prompt starting with '-' would be parsed as a CLI flag (e.g. '-c'
    would continue the last session); a leading space keeps it a positional
    message, which is harmless for the model."""
    prompt = str(prompt)
    return " " + prompt if prompt.startswith("-") else prompt


def _run_opencode(prompt, session_id, resume, attachments=(), on_event=None,
                  title=None, stop_event=None, session_out=None, agent=None,
                  model=None):
    if session_out is not None:
        session_out["session_id"] = session_id  # refreshed on every retry
    args = build_args(session_id, attachments, title=title, agent=agent,
                      model=model) + [_prompt_arg(prompt)]
    proc = subprocess.Popen(
        args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, cwd=AGENT_CWD,
        start_new_session=True)
    text = _consume_stream(proc, on_event, stop_event=stop_event)
    if text is not None:
        # "" means the run was stopped by user request — not a failure to retry
        return text
    if resume and not (stop_event is not None and stop_event.is_set()):
        log.warning("opencode session %s failed; starting fresh session",
                    session_id)
        return _run_opencode(prompt, new_session_id(), resume=False,
                             attachments=attachments, on_event=on_event,
                             title=title, stop_event=stop_event,
                             session_out=session_out, agent=agent, model=model)
    raise RuntimeError("opencode produced no answer (see agent.log)")
