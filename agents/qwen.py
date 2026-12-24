"""Qwen Code agent backend: headless qwen runs.

Talks to the qwen CLI as a subprocess. Per-message email handling lives in
agents/dispatch.py, which drives this module as a backend.
"""
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import uuid
from pathlib import Path

from agents import procutil
from core import parse
from core.config import (AGENT_CWD, AGENT_APPROVAL_MODE, APPROVAL_TIMEOUT,
                         APPROVALS_DIR, APPROVAL_TOOLS, PERMISSION_MODE,
                         QWEN_TIMEOUT, CFG, ROOT)

_tool_input_summary = parse.summarize_tool_input

log = logging.getLogger("email-agent")

QWEN_BIN = shutil.which(str(CFG["qwen_bin"])) or str(CFG["qwen_bin"])
GATE_PATH = Path(__file__).resolve().parent / "approval_gate.py"

# ---------- backend interface (see agents/dispatch.py) ----------

name = "qwen"
timeout = QWEN_TIMEOUT
supports_approvals = True


def new_session_id():
    return str(uuid.uuid4())


def run_agent(prompt, session_id, resume, attachments=(), on_event=None,
              title=None, stop_event=None, session_out=None, agent=None,
              model=None):
    # title: qwen has no session-naming flag; accepted for interface parity.
    # agent/model: opencode session-mode overrides; qwen ignores them.
    # stop_event: qwen runs are not interruptible mid-stream here — during an
    # approval wait, /stop (or NO) blocks the tool call via the approval gate.
    if session_out is not None:
        session_out["session_id"] = session_id  # qwen retries reuse the id
    return run_qwen(prompt, session_id, resume, attachments=attachments,
                    on_event=on_event)


# ---------- qwen subprocess ----------

def parse_qwen_output(stdout):
    try:
        data = json.loads(stdout)
        if isinstance(data, dict):
            for key in ("response", "result", "text"):
                if key in data:
                    return str(data[key])
        return stdout.strip()
    except (json.JSONDecodeError, ValueError):
        return stdout.strip()


def _run_stream(args, prompt, on_event=None):
    """Run a stream-json command, logging actions live (helper entrypoint)."""
    proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True,
                            start_new_session=True)  # own group: watchdog can
    return _consume_stream(proc, prompt, on_event)   # kill the group safely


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


def _consume_stream(proc, prompt, on_event=None):
    """Consume a running stream-json process.

    Returns the final result text, or None if the process failed before
    producing a result event (caller falls back to json mode).
    Raises subprocess.TimeoutExpired on watchdog kill.
    """
    timed_out = threading.Event()
    finished = threading.Event()
    stderr_chunks = []
    stderr_thread = _drain_stderr(proc, stderr_chunks)

    def watchdog():
        # wait on `finished` so the thread exits as soon as the stream ends;
        # it only fires when the run genuinely exceeds the timeout budget
        if finished.wait(QWEN_TIMEOUT):
            return
        if proc.poll() is not None:  # exited on its own just in time
            finished.set()
            return
        timed_out.set()
        procutil.kill_group(proc)

    threading.Thread(target=watchdog, daemon=True).start()
    try:
        proc.stdin.write(prompt)
        proc.stdin.close()
    except (BrokenPipeError, OSError):
        pass  # child died before reading stdin; handled via rc below

    result_text = None
    tool_names = {}  # tool_use id -> name, for matching tool_result blocks
    try:
        for line in procutil.iter_stdout_lines(proc):
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            etype = ev.get("type")
            if etype == "assistant":
                for block in (ev.get("message") or {}).get("content", []):
                    btype = block.get("type")
                    if btype == "text" and (block.get("text") or "").strip():
                        log.info("agent> %s", block["text"].strip()[:300])
                        _emit(on_event, "text", block["text"].strip())
                    elif btype == "tool_use":
                        log.info("tool> %s %s", block.get("name"),
                                 _tool_input_summary(block.get("input")))
                        _emit(on_event, "tool",
                              {"name": block.get("name"), "input": block.get("input")})
                        if block.get("id"):
                            tool_names[block["id"]] = block.get("name") or "tool"
            elif etype == "user":
                for block in (ev.get("message") or {}).get("content", []):
                    if block.get("type") == "tool_result":
                        content = block.get("content")
                        text = content if isinstance(content, str) else json.dumps(content)
                        log.info("done< %s", str(text)[:200])
                        is_error = bool(block.get("is_error"))
                        _emit(on_event, "tool_result",
                              {"name": tool_names.get(block.get("tool_use_id"), "tool"),
                               "output": str(text),
                               "exit": 1 if is_error else None,
                               "status": "error" if is_error else "completed"})
            elif etype == "result":
                result_text = ev.get("result") or ev.get("response")
    finally:
        finished.set()

    rc = proc.wait()
    stderr_thread.join(timeout=5)
    # a watchdog kill (rc!=0) is a genuine timeout: raise instead of falling
    # into the json fallback, which would re-run the agent and duplicate
    # tool side-effects; a normal exit racing the watchdog (rc==0) is fine
    if timed_out.is_set() and rc != 0:
        raise subprocess.TimeoutExpired(proc.args, QWEN_TIMEOUT)
    if rc != 0:
        stderr_tail = "".join(stderr_chunks)[-2000:]
        log.warning("qwen stream exited rc=%s: %s", rc, stderr_tail)
        return None
    return result_text


def _emit(on_event, kind, payload):
    if on_event is None:
        return
    try:
        on_event(kind, payload)
    except Exception:
        log.exception("progress callback failed")


def write_approval_settings():
    """Materialize the PreToolUse hook config; returns the --settings path.

    The hook runs approval_gate.py in exec form; its own wait budget is
    APPROVAL_TIMEOUT, and the hook-handler timeout gets +60s headroom so the
    CLI never kills the gate before it can report a denial.
    """
    matcher = "|".join(re.escape(t) for t in APPROVAL_TOOLS)
    settings = {"hooks": {"PreToolUse": [{
        "matcher": matcher,
        "hooks": [{
            "type": "command",
            "command": sys.executable,
            "args": [str(GATE_PATH)],
            "timeout": APPROVAL_TIMEOUT + 60,
            "name": "email-approval-gate",
        }],
    }]}}
    # NOT in APPROVALS_DIR: the approvals manager globs that dir for request
    # files and would treat this config as a bogus approval request
    path = ROOT / "approval_settings.json"
    path.write_text(json.dumps(settings))
    return path


def _approval_env():
    return {**os.environ,
            "EMAIL_AGENT_APPROVALS_DIR": str(APPROVALS_DIR),
            "EMAIL_AGENT_APPROVAL_TIMEOUT": str(APPROVAL_TIMEOUT)}


def run_qwen(prompt, session_id, resume, attachments=(), on_event=None):
    base = [QWEN_BIN, "-p", "--permission-mode", PERMISSION_MODE, "--cwd", AGENT_CWD]
    if CFG.get("model"):
        base += ["-m", str(CFG["model"])]
    base += [str(a) for a in CFG.get("qwen_args") or []]
    for path in attachments:
        base += ["--attachment", str(path)]
    sid_args = ["--resume", session_id] if resume else ["--session-id", session_id]
    env = None
    if AGENT_APPROVAL_MODE in ("confirm", "strict"):
        base += ["--settings", str(write_approval_settings())]
        env = _approval_env()

    proc = subprocess.Popen(
        base + ["--output-format", "stream-json"] + sid_args,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, env=env, start_new_session=True)
    text = _consume_stream(proc, prompt, on_event)
    if text is not None:
        return text
    log.warning("stream-json produced no result; falling back to json format")

    args = base + ["--output-format", "json"] + sid_args
    proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, env=env,
                            start_new_session=True)
    try:
        stdout, stderr = proc.communicate(input=prompt, timeout=QWEN_TIMEOUT)
    except subprocess.TimeoutExpired:
        procutil.kill_group(proc)   # shell + everything it spawned
        try:
            proc.wait(timeout=5)    # reap the CLI; never block on the pipes
        except Exception:
            pass
        raise subprocess.TimeoutExpired(args, QWEN_TIMEOUT)
    if proc.returncode != 0 and resume:
        log.warning("qwen --resume failed (rc=%s), starting fresh session", proc.returncode)
        return run_qwen(prompt, session_id, resume=False, attachments=attachments,
                        on_event=on_event)
    if proc.returncode != 0:
        raise RuntimeError(f"qwen exited {proc.returncode}: {stderr[-2000:]}")
    return parse_qwen_output(stdout)

