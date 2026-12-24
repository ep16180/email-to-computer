"""TUI-style email renderers: every screen is a (plain, html) pair.

Design constraints (Gmail's sanitizer, per the official Gmail CSS design doc):
- <pre> is rewritten to pre-wrap, so every rendered line is hard-wrapped at
  COLS by the sender — box art must never rely on nowrap.
- <style> blocks can be dropped (clipped/"view as text" path, quoted replies),
  so every critical style is inlined on the element AND mirrored in <head>.
- No <details>, no flex/grid/positioning, no custom fonts (@font-face stripped).
- Mobile dark theme inverts email colors unless the head carries
  <meta name="color-scheme" content="light only">.
- Everything is HTML-escaped; box-drawing characters are plain Unicode text.

The plain part is what non-HTML clients (and Gmail's "view as text") show:
ASCII-only, no box art, same information.
"""
import html as _html
import textwrap
from datetime import datetime

from agents import md
from core import parse, version

COLS = 72  # hard-wrap width: pre-wrap reflows anything wider

MONO = "ui-monospace,SFMono-Regular,Menlo,Consolas,'DejaVu Sans Mono',monospace"

# palette — light-safe panels with a dark header bar (OpenCode-TUI inspired).
# Dark-on-light text survives mobile dark-mode inversion; the meta tag below
# opts the body out of automatic recoloring where supported.
PAGE_BG = "#f6f8fa"
PANEL_BG = "#ffffff"
HEAD_BG = "#1e1e2e"
HEAD_FG = "#cdd6f4"
BODY_FG = "#1f2328"
MUTED = "#6c7086"
GREEN = "#1a7f37"
AMBER = "#9a6700"
RED = "#cf222e"
BLUE = "#0969da"
BORDER = "#d0d7de"

# set by dispatch per message before any reply renders: every footer states
# which mode the reply comes from ("agent mode", "terminal mode",
# "terminal mode (bare)") — single-threaded poll loop, no locking needed
MODE_LABEL = "agent mode"

# set by dispatch at import: optional panel URL (config panel_url, validated
# http/https) linked from summary footers as the "live view" of the daemon
PANEL_URL = ""

TOOL_COLORS = {"bash": AMBER, "shell": AMBER, "write": GREEN, "edit": GREEN,
               "multiedit": GREEN, "read": BLUE, "webfetch": BLUE,
               "websearch": BLUE, "grep": BLUE, "glob": BLUE, "task": BLUE}
DEFAULT_TOOL_COLOR = BLUE


def _e(text):
    return _html.escape(str(text if text is not None else ""), quote=False)


def _clock(ts=None):
    return datetime.fromtimestamp(ts or datetime.now().timestamp()).strftime("%H:%M:%S")


def _short_id(session_id):
    sid = str(session_id or "")
    if not sid:
        return "?"
    return f"{sid[:8]}…{sid[-4:]}" if len(sid) > 14 else sid


def _trunc(text, width):
    text = " ".join(str(text or "").split())
    return text if len(text) <= width else text[:width - 1] + "…"


def hard_wrap(text, width=COLS, indent=""):
    """Wrap every source line to <= width columns (box-art safe)."""
    out = []
    for line in str(text if text is not None else "").splitlines():
        line = line.rstrip()
        avail = max(8, width - len(indent))
        if not line:
            out.append(indent)
            continue
        wrapped = textwrap.wrap(line, width=avail, break_long_words=True,
                                break_on_hyphens=False, placeholder="")
        out.extend(indent + piece for piece in (wrapped or [indent.rstrip()]))
    return out


def _pre(text, color=BODY_FG, size=13, extra=""):
    style = (f"font-family:{MONO};font-size:{size}px;line-height:1.5;margin:0;"
             f"color:{color};white-space:pre-wrap;word-break:break-word;{extra}")
    return f'<pre style="{style}">{_e(text)}</pre>'


def _tool_color(name):
    return TOOL_COLORS.get(str(name or "").lower(), DEFAULT_TOOL_COLOR)


# ---------- page shell ----------

def _page(header_text, panels, footer_text, footer_html=None):
    """panels: list of (body_html, border_color). footer_html (optional) is
    pre-rendered trusted markup for the footer cell — only render_summary
    passes it, to append the panel link."""
    panel_html = "".join(
        f'<tr><td style="background:{PANEL_BG};padding:10px 14px;'
        f'border-left:3px solid {color};border-bottom:1px solid {BORDER};">'
        f'{body}</td></tr>'
        for body, color in panels)
    return (
        '<html><head>'
        '<meta name="color-scheme" content="light only">'
        '<meta name="viewport" content="width=device-width">'
        '</head><body style="margin:0;padding:0;background:' + PAGE_BG + ';">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        'border="0" style="background:' + PAGE_BG + ';">'
        '<tr><td align="center" style="padding:12px;">'
        '<table role="presentation" width="640" cellpadding="0" cellspacing="0" '
        'border="0" style="width:640px;max-width:100%;border:1px solid ' + BORDER +
        ';border-radius:6px;overflow:hidden;background:' + PANEL_BG + ';">'
        '<tr><td style="background:' + HEAD_BG + ';padding:10px 14px;">'
        + _pre(header_text, HEAD_FG) + '</td></tr>'
        + panel_html +
        '<tr><td style="background:' + PAGE_BG + ';padding:8px 14px;'
        'border-top:1px solid ' + BORDER + ';">'
        + (footer_html if footer_html else _pre(footer_text, MUTED, 12)) +
        '</td></tr>'
        '</table></td></tr></table></body></html>')


# ---------- header / footer ----------

def _header(state=None, status_word=None, subject=None):
    backend = getattr(state, "backend", None) or "agent"
    sid = _short_id(getattr(state, "session_id", None))
    subj = _trunc(subject if subject is not None
                  else getattr(state, "subject", "") or "(no subject)", COLS - 26)
    line1 = f"┌─ {backend} · {sid} · {subj}"
    if state is not None:
        line2 = (f"│ {status_word or state.status} · {_clock(state.started)} · "
                 f"{len(state.tools)} tools · in {state.tokens_in:,} / "
                 f"out {state.tokens_out:,}")
    else:
        line2 = f"│ {status_word or ''} {_clock()}".rstrip()
    line3 = "└" + "─" * max(0, COLS - 2 - len(_safe_prefix(line1)))
    return "\n".join([_fit(line1), _fit(line2), line3])


def _safe_prefix(line):
    # width used by the ┌─ prefix so the closing rule lines up
    return line.split(" ", 1)[0] if line.startswith("┌") else ""


def _fit(line):
    return line if len(line) <= COLS else line[:COLS - 1] + "…"


def rate_line(state):
    """'read 1,234 tok/s (min …, max …) · write 45 tok/s (…)' or ''."""
    if state is None:
        return ""
    parts = []
    for label, rates in (("read", state.rates_in), ("write", state.rates_out)):
        if rates:
            parts.append(f"{label} {sum(rates) / len(rates):,.0f} tok/s "
                         f"(min {min(rates):,.0f}, max {max(rates):,.0f})")
    return " · ".join(parts)


def _footer(state=None, extra=""):
    if state is not None:
        base = (f"v{version.CURRENT_VERSION} [{MODE_LABEL}] · "
                f"tokens {state.tokens_in:,} in / {state.tokens_out:,} out · "
                f"steps {state.steps} · cost ${state.cost:.3f}")
        rates = rate_line(state)
        if rates:
            base += " · " + rates
    else:
        base = f"email-agent v{version.CURRENT_VERSION} [{MODE_LABEL}]"
    reminder = version.reminder_short()
    if reminder:
        base += " · " + reminder
    hints = "/status /sessions /tail /stop /help"
    # not _fit()-truncated: rates are information, and pre-wrap reflows them
    return f"{base} · reply {hints}" + (f" · {extra}" if extra else "")


# ---------- event rendering ----------

def _output_tail(output, head=3, tail=9, max_chars=1200):
    """Head+tail excerpt of a tool output; returns (text, kept, total)."""
    text = str(output or "").replace("\t", "    ")
    lines = text.splitlines()
    total = len(lines)
    if total <= head + tail and len(text) <= max_chars:
        return text, total, total
    kept = lines[:head] + ["…"] + lines[-tail:]
    out = "\n".join(kept)
    if len(out) > max_chars:
        out = out[:max_chars - 1] + "…"
    return out, head + tail, total


def render_event(kind, payload):
    """(text_block, color) for one event, used by digests and /tail."""
    payload = payload or {}
    if kind == "tool":
        name = payload.get("name", "tool")
        summary = _one_line(parse_summary(payload.get("input")), 200)
        return (f"● {name}  running…\n  {summary}", _tool_color(name))
    if kind == "tool_result":
        name = payload.get("name", "tool")
        exit_code = payload.get("exit")
        mark = "✔" if exit_code in (None, 0) else "✖"
        color = _tool_color(name) if exit_code in (None, 0) else RED
        head = f"{mark} {name}" + (f"  exit={exit_code}" if exit_code is not None else "")
        out, kept, total = _output_tail(payload.get("output"))
        if not out.strip():
            return (head, color)
        block = [head, "  output:"]
        block += ["    " + line for line in out.splitlines()]
        if kept < total:
            block.append(f"  ({kept} of {total} lines)")
        return ("\n".join(block), color)
    if kind == "text":
        return ("❝ " + _one_line(payload, 400), MUTED)
    if kind == "error":
        return ("✖ error: " + _one_line(payload, 300), RED)
    if kind == "step":
        return ("", MUTED)  # footers carry the token totals
    return (f"{kind}: " + _one_line(payload, 160), MUTED)


def _one_line(text, limit):
    return _trunc(text, limit)


def parse_summary(inp):
    return parse.summarize_tool_input(inp, 200)


# ---------- screens ----------

def render_digest(state, batch, mode="tools"):
    """Rolling 'redrawn screen' email: header + this batch's events + footer."""
    panels = []
    rendered = 0
    for kind, payload in batch:
        text, color = render_event(kind, payload)
        if not text.strip():
            continue
        rendered += 1
        if rendered > 5:
            break
        panels.append((_pre(text, color), color))
    if rendered > 5:
        panels.append((_pre(f"… +{rendered - 5} more events this flush", MUTED), MUTED))
    if not panels:
        panels = [(_pre("(no events)", MUTED), MUTED)]
    status_word = f"{len(batch)} event{'s' if len(batch) != 1 else ''}"
    plain_lines = [_plain_header(state, status_word), ""]
    for kind, payload in batch:
        text, _ = render_event(kind, payload)
        for line in (text or "").splitlines():
            plain_lines.append(_to_ascii(line))
        plain_lines.append("")
    plain_lines.append(_plain_footer(state))
    return "\n".join(plain_lines), _page(_header(state, status_word), panels,
                                         _footer(state))


def render_summary(state, answer, status="done", subject=None,
                   image_infos=None, image_notes=None):
    """Flagship final email: answer + tool log + token footer.

    The answer panel renders the agent's Markdown (headings, bold, lists,
    code blocks, links) as Gmail-safe inline-styled HTML; the plain part
    keeps the raw Markdown source, wrapped.

    image_infos / image_notes map ```email-image refs to validated CIDs
    (for <img src="cid:...">) or rejection reasons (for a muted note);
    they are passed through to md.render_markdown.
    """
    status = status or (state.status if state else "done")
    answer = str(answer or "").strip() or "(empty response)"
    answer_text = "\n".join(hard_wrap(answer))
    answer_html = (f'<div style="font-family:{MONO};font-size:13px;'
                   f'line-height:1.55;color:{BODY_FG};word-break:break-word;">'
                   + md.render_markdown(answer, image_infos=image_infos,
                                        image_notes=image_notes) + '</div>')
    panels = [(answer_html, GREEN if status in ("done", "stopped") else RED)]

    tool_lines = []
    if state is not None:
        for entry in state.tools[-12:]:
            summary = _one_line(parse_summary(entry.get("input")), 80)
            mark = "✔" if entry.get("status") != "running" and entry.get("exit") in (None, 0) \
                else ("✖" if entry.get("status") == "running" and entry.get("exit") not in (None, 0) else "●")
            tool_lines.append(f"{mark} {entry['name']} · {summary}")
        if len(state.tools) > 12:
            tool_lines.append(f"… +{len(state.tools) - 12} earlier tool calls")
    if tool_lines:
        panels.append((_pre("tool calls\n" + "\n".join(tool_lines), MUTED), BORDER))

    header = _header(state, status, subject=subject)
    plain = [_plain_header(state, status), "", answer_text, ""]
    if tool_lines:
        plain += ["-- tool calls --"] + [_to_ascii(t) for t in tool_lines] + [""]
    plain.append(_plain_footer(state))
    footer_text = _footer(state, status)
    footer_html = None
    if PANEL_URL:
        # the "live view" escape hatch: email footers link to the admin panel
        # (config panel_url, validated http/https in core.config)
        pre = _pre(footer_text, MUTED, 12)
        footer_html = pre[:-len("</pre>")] + (
            f' · <a href="{_html.escape(PANEL_URL, quote=True)}" '
            f'style="color:{MUTED};text-decoration:underline;">open panel</a>'
            "</pre>")
    return "\n".join(plain), _page(header, panels, footer_text,
                                   footer_html=footer_html)


def _mode_text(info):
    """'/status' mode line: agent vs terminal (and the interception flavor)."""
    info = info or {}
    if info.get("terminal"):
        return ("terminal (bare -nc)" if info.get("terminal_bare")
                else "terminal (non-strict)")
    return "agent"


def render_status(state, info=None):
    info = info or {}
    if state is None:
        lines = [f"mode:      {_mode_text(info)}",
                 f"session: {info.get('session_id') or '(none recorded)'}",
                 f"subject: {info.get('title') or '(unknown)'}",
                 "no run recorded for this thread (state is per daemon uptime)"]
        return _plain_block("status", lines), _page(
            _header(None, "status", subject=info.get("title")),
            [(_pre("\n".join(lines), BODY_FG), BORDER)], _footer())
    lines = [
        f"mode:      {_mode_text(info)}",
        f"backend:   {state.backend}",
        f"session:   {state.session_id}",
        f"status:    {state.status}",
        f"started:   {_clock(state.started)}  ({state.duration()}s ago)",
        f"steps:     {state.steps}",
        f"tools:     {len(state.tools)}",
        f"tokens:    {state.tokens_in:,} in / {state.tokens_out:,} out",
        f"cost:      ${state.cost:.3f}",
        f"version:   v{version.CURRENT_VERSION}",
    ]
    reminder = version.reminder_short()
    if reminder:
        lines.append("update:    " + reminder)
    rates = rate_line(state)
    if rates:
        lines.append(f"rates:     {rates}")
    if state.stop_requested.is_set():
        lines.append("stop:      requested")
    recent = list(state.events)[-5:]
    if recent:
        lines.append("last events:")
        lines += ["  " + _to_ascii(runstate_line(ev)) for ev in recent]
    return _plain_block("status", lines), _page(
        _header(state, state.status), [(_pre("\n".join(lines), BODY_FG), BORDER)],
        _footer(state))


def render_sessions(rows):
    """rows: [(n, title, status, updated_ts, short_id, thread_id)]."""
    if not rows:
        lines = ["(no sessions recorded yet)"]
        return _plain_block("sessions", lines), _page(
            _header(None, "sessions"), [(_pre("\n".join(lines), BODY_FG), BORDER)],
            _footer())
    lines = []
    for n, title, status, updated, sid, _tid in rows:
        when = _clock(updated) if updated else "?"
        title_text = _trunc(title, 40)
        lines.append(f"{n:>2}. {sid}  [{status or '?'}]  {when}  {title_text}")
    # _pre() escapes once — rows must stay raw or entities double-escape
    body = "\n".join(lines)
    return _plain_block("sessions", lines), _page(
        _header(None, f"{len(rows)} session(s)"), [(_pre(body, BODY_FG), BORDER)],
        _footer())


def render_open(row, events):
    n, title, status, updated, sid, tid = row
    lines = [f"session:  {sid}", f"subject:  {title or '(unknown)'}",
             f"status:   {status or '?'}",
             f"updated:  {_clock(updated) if updated else '?'}",
             f"thread:   {tid}"]
    if events:
        lines.append("recent events:")
        lines += ["  " + _to_ascii(runstate_line(ev)) for ev in events]
    else:
        lines.append("(no live events — run state is per daemon uptime)")
    return _plain_block(f"session {n}", lines), _page(
        _header(None, f"session {n}", subject=title),
        [(_pre("\n".join(lines), BODY_FG), BORDER)], _footer())


def render_tail(events, n):
    if not events:
        lines = ["(no events recorded — the daemon keeps state only while running)"]
        return _plain_block("tail", lines), _page(
            _header(None, "tail"), [(_pre("\n".join(lines), BODY_FG), BORDER)],
            _footer())
    lines = []
    for ev in events[-n:]:
        lines.append(f"{_clock(ev['t'])}  {_to_ascii(runstate_line(ev))}")
    body = "\n".join(lines)
    return _plain_block("tail", lines), _page(
        _header(None, f"tail {len(events)}"), [(_pre(body, BODY_FG), BORDER)],
        _footer())


def render_stop(requested):
    lines = ([f"stop requested for the current run ({_clock()})" if requested
              else "no run in progress on this thread"]
             + ["", "note: commands are handled between runs — while an agent",
                "run is executing, a /stop reply lands when it finishes.",
                "During an approval wait, /stop (or NO) blocks the tool call."])
    return _plain_block("stop", lines), _page(
        _header(None, "stop"), [(_pre("\n".join(lines), BODY_FG), AMBER)], _footer())


def render_help(unknown=None):
    lines = ([] if not unknown else [f"unknown command: /{unknown}", ""])
    lines += [
        "/status           this thread's run state (session, tools, tokens)",
        "/sessions         list agent sessions, most recently active first",
        "/open <n>         details for session #n from /sessions",
        "/tail [n]         last n recorded events (default 10)",
        "/stop             request stop (between runs; immediate during approvals)",
        "/opencode [n]     list opencode server sessions (TUI + email), newest first",
        "/resume <n|id> [-s]  attach to an existing session (-s: auto-summarize)",
        "/delete <n|id>    delete an opencode session (and its child sessions)",
        "/new              detach this thread; next email starts a fresh session",
        "/agents [n|now]   list agents / current; n switches this thread's agent (alias /agent)",
        "/models [n|now]   list models / current; n switches this thread's model (alias /model)",
        "/terminal [enter|exit|status]  run thread messages as shell commands (-nc: bare)",
        "/help             this help",
        "",
        "Chain: command lines first, your request below — e.g.",
        "'/resume 3' + 'summarize this session' in one email runs both.",
        "",
        "Approvals: reply YES or NO to an approval email (also /yes, /no).",
    ]
    return _plain_block("help", lines), _page(
        _header(None, "help"), [(_pre("\n".join(lines), BODY_FG), BORDER)], _footer())


def _when(ts_ms):
    """'HH:MM:SS' for today, 'MM/DD HH:MM' otherwise; '?' when unknown/invalid."""
    if not ts_ms:
        return "?"
    try:
        dt = datetime.fromtimestamp(ts_ms / 1000.0)
    except (OverflowError, OSError, ValueError):
        return "?"  # CLI-supplied timestamps are untrusted input
    if dt.date() == datetime.now().date():
        return dt.strftime("%H:%M:%S")
    return dt.strftime("%m/%d %H:%M")


def render_plain_notice(text):
    """Small plain+HTML notice (command feedback that isn't a full screen)."""
    lines = [str(text)]
    return _plain_block("notice", lines), _page(
        _header(None, "notice"), [(_pre("\n".join(lines), BODY_FG), BORDER)],
        _footer())


def render_opencode_sessions(rows, attached=frozenset()):
    """rows: [{id, title, updated(ms), directory}] newest first."""
    if not rows:
        lines = ["(no opencode sessions found)"]
        return _plain_block("opencode sessions", lines), _page(
            _header(None, "opencode sessions"),
            [(_pre("\n".join(lines), BODY_FG), BORDER)], _footer())
    lines = []
    for n, r in enumerate(rows, 1):
        mark = "  <- this thread" if r["id"] in attached else ""
        title = _trunc(r.get("title") or "(untitled)", 44)
        lines.append(f"{n:>2}. {_short_id(r['id'])}  {_when(r.get('updated'))}"
                     f"  {title}{mark}")
    lines.append("")
    lines.append("resume one:  /resume <n>   (or /resume ses_… id)")
    lines.append("delete one:  /delete <n>   (or /delete ses_… id)")
    lines.append("detach:      /new")
    return _plain_block("opencode sessions", lines), _page(
        _header(None, f"{len(rows)} opencode session(s)"),
        [(_pre("\n".join(lines), BODY_FG), BORDER)], _footer())


def render_resume(target, note=None):
    lines = [
        f"thread attached to session {target['id']}",
        f"title:    {target.get('title') or '(untitled)'}",
        f"updated:  {_when(target.get('updated'))}",
        f"original directory: {target.get('directory') or '?'}",
        "",
        "the next email in this thread continues that conversation.",
        "note: agent runs use the email workspace as working directory;",
        "the session's original project directory is unchanged on disk.",
        "detach any time with /new.",
    ]
    if note:
        lines += ["", note]
    return _plain_block("resume", lines), _page(
        _header(None, "session attached"),
        [(_pre("\n".join(lines), BODY_FG), GREEN)], _footer())


def render_agents(primary, subagents, current=None, default=None):
    """primary: switchable agents [{id,name,description,mode,hidden}];
    subagents: non-selectable visible subagents; current: thread override
    agent id or None; default: backend default agent id or None."""
    active = current or default
    lines = ["available agent modes (switch with /agents <n>):"]
    if not primary:
        lines.append("  (none listed)")
    for n, a in enumerate(primary, 1):
        mark = "  <- current" if active and a["id"] == active else ""
        lines.append(f"{n:>2}. {a['id']} — {a.get('name') or a['id']}{mark}")
        if a.get("description"):
            lines.append(f"    {_trunc(a['description'], 68)}")
    lines.append("")
    if current:
        lines.append(f"current: {current} (thread override)")
    elif default:
        lines.append(f"current: {default} (opencode default)")
    else:
        lines.append("current: (opencode default)")
    if subagents:
        lines.append("")
        lines.append("subagents (run by an agent via its subagent tool — not selectable modes):")
        for a in subagents:
            desc = (f" — {_trunc(a['description'], 62)}"
                    if a.get("description") else "")
            lines.append(f"  {a['id']}{desc}")
    lines.append("")
    lines.append("switch:  /agents <n>")
    lines.append("reset:   /agents default")
    return _plain_block("agents", lines), _page(
        _header(None, "agents"), [(_pre("\n".join(lines), BODY_FG), BORDER)],
        _footer())


def render_current_agent(active, is_override=False):
    if active:
        src = "thread override" if is_override else "opencode default"
        text = f"current agent for this thread: {active} ({src})"
    else:
        text = "current agent for this thread: (opencode default)"
    return render_plain_notice(text)


def render_current_model(active, is_override=False):
    if active:
        src = "thread override" if is_override else "opencode default"
        text = f"current model for this thread: {active} ({src})"
    else:
        text = "current model for this thread: (opencode default)"
    return render_plain_notice(text)


def render_agent_selected(target, reset=False, default=None):
    if reset:
        lines = ["agent override cleared for this thread.",
                 f"the next email uses the default agent ({default or 'opencode default'})."]
        title = "agent reset"
    else:
        lines = [
            f"agent for this thread: {target['id']}",
            f"name:        {target.get('name') or target['id']}",
            f"description: {target.get('description') or '(none)'}",
            "",
            "the next email in this thread runs with this agent.",
            "reset with /agents default.",
        ]
        title = "agent selected"
    return _plain_block("agent", lines), _page(
        _header(None, title), [(_pre("\n".join(lines), BODY_FG), GREEN)], _footer())


def render_models(models, current=None, is_override=False):
    lines = []
    if not models:
        lines.append("(no models listed)")
    for n, m in enumerate(models, 1):
        mark = "  <- current" if current and m == current else ""
        lines.append(f"{n:>3}. {m}{mark}")
    lines.append("")
    if current:
        src = "thread override" if is_override else "opencode default"
        lines.append(f"current: {current} ({src})")
    else:
        lines.append("current: (opencode default)")
    lines.append("switch:  /models <n>")
    lines.append("reset:   /models default")
    return _plain_block("models", lines), _page(
        _header(None, f"{len(models)} model(s)"),
        [(_pre("\n".join(lines), BODY_FG), BORDER)], _footer())


def render_model_selected(model, reset=False, default=None):
    if reset:
        lines = ["model override cleared for this thread.",
                 f"the next email uses the default model ({default or 'opencode default'})."]
        title = "model reset"
    else:
        lines = [f"model for this thread: {model}", "",
                 "the next email in this thread runs with this model.",
                 "reset with /models default."]
        title = "model selected"
    return _plain_block("model", lines), _page(
        _header(None, title), [(_pre("\n".join(lines), BODY_FG), GREEN)], _footer())


def render_delete(target, detached=0):
    lines = [
        f"session deleted: {target['id']}",
        f"title:     {target.get('title') or '(untitled)'}",
        f"updated:   {_when(target.get('updated'))}",
        f"directory: {target.get('directory') or '?'}",
        "",
        "its history and child sessions were permanently removed on the opencode server.",
    ]
    if detached:
        lines.append(f"detached {detached} Gmail thread mapping(s) — their next email "
                     "starts a fresh session.")
    else:
        lines.append("no Gmail thread was attached to it.")
    return _plain_block("delete", lines), _page(
        _header(None, "session deleted"),
        [(_pre("\n".join(lines), BODY_FG), GREEN)], _footer())


def render_new(old, fresh):
    lines = [
        f"thread detached from {old}",
        f"new session: {fresh}",
        "the next email in this thread starts a fresh conversation.",
    ]
    return _plain_block("new session", lines), _page(
        _header(None, "new session"),
        [(_pre("\n".join(lines), BODY_FG), GREEN)], _footer())


# ---------- terminal mode ----------

_TERM_INTERCEPT_FLAVOR = {
    True: ("bare (-nc): only /terminal and /stop stay intercepted — every "
           "other line, /commands included, goes to the shell"),
    False: ("non-strict: daemon commands (/status, /help, ...) keep working; "
            "everything else goes to the shell"),
}


def render_terminal_status(on, bare):
    if on:
        lines = ["mode: TERMINAL",
                 f"interception: {_TERM_INTERCEPT_FLAVOR[bool(bare)]}",
                 "",
                 "every other message in this thread is executed directly in",
                 "the shell — no AI in the loop — and the output is replied here.",
                 "",
                 "switch: /terminal (non-strict)  ·  /terminal -nc (bare)",
                 "leave:  /terminal exit"]
    else:
        lines = ["mode: AGENT",
                 "",
                 "messages in this thread go to the AI agent.",
                 "enter terminal mode: /terminal (non-strict) or /terminal -nc (bare)"]
    return _plain_block("terminal mode", lines), _page(
        _header(None, "terminal mode"),
        [(_pre("\n".join(lines), BODY_FG), BORDER)], _footer())


def render_terminal_enter(bare, timeout_s):
    lines = [
        "TERMINAL MODE ON",
        "",
        f"interception: {_TERM_INTERCEPT_FLAVOR[bool(bare)]}",
        "",
        "from now on every message in this thread is executed directly in a",
        "shell — no AI in the loop — and the output + exit code is replied here.",
        "",
        "- fresh /bin/bash shell per message, in the agent workspace",
        "- cd does NOT persist between messages",
        "- output (stdout+stderr merged) capped at 64 KB",
        f"- commands killed after {timeout_s}s (whole process group)",
        "",
        "leave: /terminal exit   ·   mode: /terminal status",
    ]
    return _plain_block("terminal mode on", lines), _page(
        _header(None, "terminal mode on"),
        [(_pre("\n".join(lines), BODY_FG), GREEN)], _footer())


def render_terminal_exit():
    lines = ["TERMINAL MODE OFF", "",
             "back to agent-assisted mode: messages in this thread go to the AI agent.",
             "re-enter: /terminal (non-strict) or /terminal -nc (bare)"]
    return _plain_block("terminal mode off", lines), _page(
        _header(None, "terminal mode off"),
        [(_pre("\n".join(lines), BODY_FG), GREEN)], _footer())


def render_terminal(command, output, exit_code, timed_out, stopped, truncated):
    lines = ["$ " + str(command)]
    if output:
        lines.append("")
        lines.append(str(output).rstrip("\n"))
    lines.append("")
    if timed_out:
        lines.append("killed:  timeout (whole process group)")
    elif stopped:
        lines.append("killed:  stop requested")
    else:
        lines.append(f"exit:    {exit_code}")
    if truncated:
        lines.append("note:    output truncated (head+tail kept)")
    lines += ["", "TERMINAL MODE — /terminal exit returns to agent mode"]
    ok = not timed_out and not stopped and exit_code == 0
    return _plain_block("terminal", lines), _page(
        _header(None, "terminal"),
        [(_pre("\n".join(lines), BODY_FG), GREEN if ok else RED)], _footer())


# ---------- plain-text helpers ----------

def _plain_header(state, status_word):
    backend = getattr(state, "backend", None) or "agent"
    sid = _short_id(getattr(state, "session_id", None))
    return f"== {backend} · {sid} · {status_word} · {_clock()} =="


def _plain_footer(state):
    if state is not None:
        base = (f"-- v{version.CURRENT_VERSION} [{MODE_LABEL}] · "
                f"tokens {state.tokens_in:,} in / {state.tokens_out:,} out · "
                f"steps {state.steps} · cost ${state.cost:.3f}")
        rates = rate_line(state)
        if rates:
            base += " · " + rates
    else:
        base = f"-- email-agent v{version.CURRENT_VERSION} [{MODE_LABEL}]"
    reminder = version.reminder_short()
    if reminder:
        base += " · " + reminder
    return base + " · /status /sessions /tail /stop /help --"


def _plain_block(title, lines):
    return "\n".join([_plain_block_head(title)] + [_to_ascii(l) for l in lines]
                     + [_plain_footer(None)])


def _plain_block_head(title):
    bar = "=" * COLS
    return f"{bar}\n{title}\n{bar}"


_ASCII_MAP = {
    "┌": "+", "┐": "+", "└": "+", "┘": "+", "├": "+", "┤": "+",
    "─": "-", "│": "|", "═": "=", "┃": "|",
    "●": "*", "○": "-", "✔": "ok", "✖": "!!", "❝": ">", "…": "...",
    "·": "-", "—": "-", "–": "-",
}


def _to_ascii(line):
    # plain-text part must degrade gracefully in proportional-font clients:
    # box/unicode art becomes ASCII, content is preserved
    out = []
    for ch in str(line):
        out.append(_ASCII_MAP.get(ch, ch))
    return "".join(out)


def runstate_line(ev):
    return ev.get("line") or f"{ev.get('kind')}: ?"