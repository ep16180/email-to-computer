"""OpenCode agent backend: headless `opencode run` invocations.

Talks to the opencode CLI as a subprocess (v2 `run --format json` event
stream) and is driven by agents/dispatch.py as a backend. Per-thread
conversations map to opencode sessions: each email thread gets one
`ses_...` session id, passed via --session (created on first use, continued
afterwards).
"""
import json
import logging
import secrets
import shutil
import subprocess
import threading

from core import parse
from core.config import (AGENT_CWD, APPROVAL_MODE, CFG, OPENCODE_AUTO_APPROVE,
                         OPENCODE_TIMEOUT)

log = logging.getLogger("email-agent")

OPENCODE_BIN = shutil.which(str(CFG["opencode_bin"])) or str(CFG["opencode_bin"])
_tool_input_summary = parse.summarize_tool_input

# ---------- backend interface (see agents/dispatch.py) ----------

name = "opencode"
timeout = OPENCODE_TIMEOUT
supports_approvals = False  # email approval gates are qwen-hook based


def new_session_id():
    # opencode requires session ids to start with "ses"; --session creates
    # the session if it does not exist yet
    return "ses_" + secrets.token_hex(11)


def run_agent(prompt, session_id, resume, attachments=(), on_event=None, title=None):
    return _run_opencode(prompt, session_id, resume, attachments=attachments,
                         on_event=on_event, title=title)


# ---------- opencode subprocess ----------

def session_title(title):
    # one line, bounded — the session list stays scannable
    return (" ".join(str(title or "").split()) or "email-agent")[:80]


def build_args(session_id, attachments=(), title=None):
    base = [OPENCODE_BIN, "run", "--format", "json",
            "--session", session_id, "--title", session_title(title)]
    if OPENCODE_AUTO_APPROVE:
        base.append("--auto")
    if CFG.get("opencode_model"):
        base += ["--model", str(CFG["opencode_model"])]
    base += [str(a) for a in CFG.get("opencode_args") or []]
    for path in attachments:
        base += ["--file", str(path)]
    return base


def _consume_stream(proc, on_event=None):
    """Consume a running `opencode run --format json` process.

    Returns the final answer text (text parts after the last tool call),
    or None if the process failed before producing any answer text.
    Raises subprocess.TimeoutExpired on watchdog kill.
    """
    timed_out = threading.Event()

    def watchdog():
        if not timed_out.wait(OPENCODE_TIMEOUT):
            timed_out.set()
            proc.kill()

    threading.Thread(target=watchdog, daemon=True).start()

    answer_parts = []   # text of the current (post-tool) segment
    error_text = []
    for line in proc.stdout:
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
            # narration before a tool call is process noise, not the reply
            answer_parts = []
        elif etype == "error":
            err = ev.get("error") or {}
            error_text.append(str(err.get("message") or err))
            log.error("opencode error event: %s", error_text[-1][:500])

    rc = proc.wait()
    if timed_out.is_set():
        raise subprocess.TimeoutExpired(proc.args, OPENCODE_TIMEOUT)
    if rc != 0:
        stderr_tail = (proc.stderr.read() or "")[-2000:]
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


def _run_opencode(prompt, session_id, resume, attachments=(), on_event=None,
                  title=None):
    args = build_args(session_id, attachments, title=title) + [prompt]
    try:
        proc = subprocess.Popen(
            args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, cwd=AGENT_CWD)
        text = _consume_stream(proc, on_event)
        if text is not None:
            return text
        if resume:
            log.warning("opencode session %s failed; starting fresh session",
                        session_id)
            return _run_opencode(prompt, new_session_id(), resume=False,
                                 attachments=attachments, on_event=on_event,
                                 title=title)
        raise RuntimeError("opencode produced no answer (see agent.log)")
    except subprocess.TimeoutExpired:
        raise