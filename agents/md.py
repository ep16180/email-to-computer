"""Conservative Markdown → Gmail-safe HTML for the answer panel.

The agent replies in Markdown (it's how LLMs write); the TUI renderer used to
dump it verbatim into a <pre>, so headings/bold/lists showed as raw syntax.
This converts the common Markdown subset to styled HTML fragments:

  fenced code blocks, ATX headings, horizontal rules, blockquotes,
  -/*/+/1. lists, **bold**, *italic*, `code`, [text](url) links.

Gmail constraints honoured: every style is inline (no <style>, no classes),
only long-supported tags (div/span/pre/b/i/a), and ALL input is HTML-escaped
before any markup is generated — raw HTML in agent output can never inject.
Links are restricted to http/https/mailto (javascript: is dropped).
"""
import html as _html
import re

MONO = "ui-monospace,SFMono-Regular,Menlo,Consolas,'DejaVu Sans Mono',monospace"
BODY_FG = "#1f2328"
MUTED = "#6c7086"
ACCENT = "#0969da"
CODE_BG = "#f0f2f5"
BORDER = "#d0d7de"

_HEAD_SIZES = {1: 16, 2: 15, 3: 14, 4: 13, 5: 13, 6: 13}
_FENCE_RE = re.compile(r"^\s{0,3}(```|~~~)")
_HEAD_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.*)$")
_HR_RE = re.compile(r"^\s{0,3}([-*_])\s*(\1\s*){2,}$")
_UL_RE = re.compile(r"^(\s*)([-*+])\s+(.*)$")
_OL_RE = re.compile(r"^(\s*)(\d{1,3})[.)]\s+(.*)$")
_QUOTE_RE = re.compile(r"^\s{0,3}>\s?(.*)$")

_CODE_SPAN_RE = re.compile(r"`([^`\n]+)`")
_LINK_RE = re.compile(r"\[([^\]\n]*)\]\(\s*(https?://[^)\s]+|mailto:[^)\s]+)\s*\)")
_BOLD_RE = re.compile(r"\*\*(?!\s)(.+?)(?<!\s)\*\*|__(?!\s)(.+?)(?<!\s)__")
_ITAL_RE = re.compile(r"(?<![\*\w])\*(?!\s)(.+?)(?<!\s)\*(?!\*)|"
                      r"(?<![_\w])_(?!\s)(.+?)(?<!\s)_(?![_\w])")


def _e(text):
    return _html.escape(str(text if text is not None else ""), quote=False)


def _inline(escaped):
    """Apply inline Markdown to already-escaped text.

    Code spans and links are extracted to placeholders first so their content
    is never re-formatted and inserted HTML can never be re-matched.
    """
    slots = []

    def stash(html_fragment):
        slots.append(html_fragment)
        return f"\x00{len(slots) - 1}\x00"

    def code_sub(m):
        return stash(f'<span style="font-family:{MONO};font-size:12px;'
                     f'background:{CODE_BG};padding:1px 5px;border-radius:3px;'
                     f'color:{BODY_FG};">{m.group(1)}</span>')

    def link_sub(m):
        text, url = m.group(1), m.group(2)
        # text/url come from already-escaped source: only neutralise quotes
        # for the attribute context, never re-escape (would double-escape &)
        safe_url = url.replace('"', "%22")
        return stash(f'<a href="{safe_url}" style="color:{ACCENT};'
                     f'text-decoration:underline;">{text or url}</a>')

    s = _CODE_SPAN_RE.sub(code_sub, escaped)
    s = _LINK_RE.sub(link_sub, s)

    def bold_sub(m):
        return f"<b>{m.group(1) or m.group(2)}</b>"

    def ital_sub(m):
        return f"<i>{m.group(1) or m.group(2)}</i>"

    s = _BOLD_RE.sub(bold_sub, s)
    s = _ITAL_RE.sub(ital_sub, s)

    # restore placeholders (they may nest: a link text containing a code span)
    for _ in range(len(slots)):
        s = re.sub(r"\x00(\d+)\x00", lambda m: slots[int(m.group(1))], s, count=1)
    return s


def render_markdown(text):
    """Return a Gmail-safe HTML fragment for Markdown source text."""
    # NUL is the placeholder sentinel for _inline: strip literal NULs from the
    # input so they can never collide with (or index past) the slot table
    text = str(text or "").replace("\t", "    ").replace("\x00", "")
    lines = text.splitlines()
    out = []
    para = []       # pending paragraph lines
    fence = []      # pending fenced-code lines
    in_fence = False
    list_open = False

    def flush_para():
        nonlocal para
        if para:
            out.append('<div style="margin:0 0 8px 0;">'
                       + "<br>".join(_inline(_e(ln)) for ln in para)
                       + "</div>")
            para = []

    def flush_list():
        nonlocal list_open
        list_open = False

    for line in lines:
        if in_fence:
            if _FENCE_RE.match(line):
                out.append('<pre style="font-family:' + MONO + ';font-size:12px;'
                           f'line-height:1.5;margin:0 0 8px 0;padding:8px 10px;'
                           f'background:{CODE_BG};border-left:3px solid {BORDER};'
                           f'border-radius:3px;color:{BODY_FG};'
                           'white-space:pre-wrap;word-break:break-word;">'
                           + _e("\n".join(fence)) + "</pre>")
                fence, in_fence = [], False
            else:
                fence.append(line)
            continue
        if _FENCE_RE.match(line):
            flush_para()
            in_fence = True
            continue
        m = _HEAD_RE.match(line)
        if m:
            flush_para()
            level = len(m.group(1))
            size = _HEAD_SIZES[level]
            out.append(f'<div style="font-family:{MONO};font-size:{size}px;'
                       f'font-weight:bold;color:{ACCENT};margin:10px 0 6px 0;'
                       f'line-height:1.3;">{_inline(_e(m.group(2).strip()))}</div>')
            continue
        if _HR_RE.match(line):
            flush_para()
            out.append(f'<div style="border-top:1px solid {BORDER};'
                       f'margin:10px 0;"></div>')
            continue
        m = _QUOTE_RE.match(line)
        if m:
            flush_para()
            out.append(f'<div style="margin:0 0 8px 0;padding:2px 10px;'
                       f'border-left:3px solid {BORDER};color:{MUTED};">'
                       + _inline(_e(m.group(1))) + "</div>")
            continue
        m = _UL_RE.match(line)
        if m:
            flush_para()
            indent = min(len(m.group(1)), 8)
            out.append(f'<div style="margin:0 0 3px 0;padding-left:{indent * 12}px;">'
                       f'<span style="color:{ACCENT};font-weight:bold;">•</span> '
                       + _inline(_e(m.group(3))) + "</div>")
            list_open = True
            continue
        m = _OL_RE.match(line)
        if m:
            flush_para()
            indent = min(len(m.group(1)), 8)
            out.append(f'<div style="margin:0 0 3px 0;padding-left:{indent * 12}px;">'
                       f'<span style="color:{ACCENT};font-weight:bold;">'
                       f'{m.group(2)}.</span> ' + _inline(_e(m.group(3))) + "</div>")
            list_open = True
            continue
        if not line.strip():
            flush_para()
            flush_list()
            continue
        flush_list()
        para.append(line)

    if in_fence and fence:  # unterminated fence: render what we have
        out.append('<pre style="font-family:' + MONO + ';font-size:12px;'
                   f'line-height:1.5;margin:0 0 8px 0;padding:8px 10px;'
                   f'background:{CODE_BG};border-left:3px solid {BORDER};'
                   f'border-radius:3px;color:{BODY_FG};'
                   'white-space:pre-wrap;word-break:break-word;">'
                   + _e("\n".join(fence)) + "</pre>")
    flush_para()
    return "".join(out) or f'<div style="color:{MUTED};">(empty)</div>'