"""Conservative Markdown → Gmail-safe HTML for the answer panel.

The agent replies in Markdown (it's how LLMs write); the TUI renderer used to
dump it verbatim into a <pre>, so headings/bold/lists showed as raw syntax.
This converts the common Markdown subset to styled HTML fragments:

  fenced code blocks, ATX headings, horizontal rules, blockquotes,
  -/*/+/1. lists, **bold**, *italic*, `code`, [text](url) links.

Two special fences enrich the reply (agent-authored rich output):

  ```email-html    raw HTML, rebuilt through core.sanitize (allowlist only —
                   scripts, event handlers, javascript: URLs, <style> and
                   friends can never survive)
  ```email-image   one workspace-relative image path per line; dispatch
                   validates each path and attaches it to the reply as an
                   inline CID image (png/jpeg/gif/webp only), referenced
                   here as <img src="cid:...">

Gmail constraints honoured: every style is inline (no <style>, no classes),
only long-supported tags (div/span/pre/b/i/a), and ALL input is HTML-escaped
before any markup is generated — raw HTML in agent output can never inject.
Links are restricted to http/https/mailto (javascript: is dropped).
"""
import html as _html
import re

from core import sanitize

MONO = "ui-monospace,SFMono-Regular,Menlo,Consolas,'DejaVu Sans Mono',monospace"
BODY_FG = "#1f2328"
MUTED = "#6c7086"
ACCENT = "#0969da"
CODE_BG = "#f0f2f5"
BORDER = "#d0d7de"

_HEAD_SIZES = {1: 16, 2: 15, 3: 14, 4: 13, 5: 13, 6: 13}
# group(1) = the fence's info string (`` ` ``language tag after the marker)
_FENCE_RE = re.compile(r"^\s{0,3}(?:```|~~~)[ \t]*([A-Za-z0-9_+-]*)")
_MAX_IMAGES_PER_FENCE = 8

_CID_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]")


def normalize_image_ref(line):
    """Canonical form of one ```email-image fence line (shared with
    dispatch so both sides agree on what a reference is)."""
    ref = str(line or "").strip()
    while ref.startswith("./"):
        ref = ref[2:]
    return ref[:300]


def extract_images(text, limit=32):
    """Ordered, de-duplicated image refs from ```email-image fences."""
    refs, seen = [], set()
    in_fence, info, buf = False, "", []

    def take(lines):
        for ln in lines:
            # checked BEFORE appending: the limit is global across fences,
            # so a later fence must not slip one extra ref past it
            if len(refs) >= limit:
                return
            ref = normalize_image_ref(ln)
            if not ref or ref.startswith("#") or ref in seen:
                continue
            seen.add(ref)
            refs.append(ref)

    for line in str(text or "").splitlines():
        m = _FENCE_RE.match(line)
        if in_fence:
            if m:
                if info == "email-image":
                    take(buf)
                in_fence, info, buf = False, "", []
            else:
                buf.append(line)
            continue
        if m:
            in_fence, info, buf = True, (m.group(1) or "").lower(), []
    if in_fence and info == "email-image":
        take(buf)
    return refs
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


def render_markdown(text, image_infos=None, image_notes=None):
    """Return a Gmail-safe HTML fragment for Markdown source text.

    image_infos:    {ref: cid} — refs dispatch validated and will attach as
                    inline CID images; rendered as <img src="cid:...">
    image_notes:    {ref: reason} — refs dispatch rejected; rendered as a
                    muted note explaining why the image is not attached
    """
    # NUL is the placeholder sentinel for _inline: strip literal NULs from the
    # input so they can never collide with (or index past) the slot table
    text = str(text or "").replace("\t", "    ").replace("\x00", "")
    lines = text.splitlines()
    out = []
    para = []       # pending paragraph lines
    fence = []      # pending fenced-code lines
    fence_info = ""  # info string of the fence being collected
    in_fence = False
    list_open = False

    def render_image_fence(image_lines):
        shown = 0
        for ln in image_lines:
            ref = normalize_image_ref(ln)
            if not ref or ref.startswith("#"):
                continue
            shown += 1
            if shown > _MAX_IMAGES_PER_FENCE:
                out.append(f'<div style="margin:6px 0;color:{MUTED};'
                           f'font-size:12px;">… more images omitted</div>')
                break
            cid = (image_infos or {}).get(ref)
            # the ref is agent-controlled: the caption is TEXT context
            # (quote=False escaping suffices) while the alt attribute needs
            # quote=True or a filename containing " could break out of the
            # attribute and inject event handlers
            raw_base = ref.rsplit("/", 1)[-1] or ref
            base_text = _e(raw_base)
            base_attr = _html.escape(raw_base, quote=True)
            if cid:
                cid = _CID_SAFE_RE.sub("_", str(cid))[:80]
                out.append(
                    '<div style="margin:8px 0;">'
                    f'<img src="cid:{cid}" alt="{base_attr}" '
                    f'style="max-width:100%;height:auto;border:1px solid '
                    f'{BORDER};border-radius:6px;">'
                    f'<div style="color:{MUTED};font-size:11px;'
                    f'margin-top:2px;">{base_text}</div>'
                    '</div>')
            else:
                reason = (image_notes or {}).get(ref) or "not attached"
                out.append(f'<div style="margin:6px 0;color:{MUTED};'
                           f'font-size:12px;">[image not attached: '
                           f'{base_text} — {_e(reason)}]</div>')

    def render_special_fence(info, fence_lines):
        if info == "email-html":
            frag = sanitize.sanitize_html("\n".join(fence_lines))
            if frag.strip():
                out.append(f'<div style="margin:0 0 8px 0;">{frag}</div>')
            else:
                out.append(f'<div style="margin:6px 0;color:{MUTED};'
                           f'font-size:12px;">(html section omitted — '
                           f'empty or unsafe)</div>')
        elif info == "email-image":
            render_image_fence(fence_lines)
        else:
            render_code_fence(fence_lines)

    def render_code_fence(code_lines):
        out.append('<pre style="font-family:' + MONO + ';font-size:12px;'
                   f'line-height:1.5;margin:0 0 8px 0;padding:8px 10px;'
                   f'background:{CODE_BG};border-left:3px solid {BORDER};'
                   f'border-radius:3px;color:{BODY_FG};'
                   'white-space:pre-wrap;word-break:break-word;">'
                   + _e("\n".join(code_lines)) + "</pre>")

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
        m = _FENCE_RE.match(line)
        if in_fence:
            if m:
                render_special_fence(fence_info, fence)
                fence, fence_info, in_fence = [], "", False
            else:
                fence.append(line)
            continue
        if m:
            flush_para()
            in_fence, fence_info = True, (m.group(1) or "").lower()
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
        render_special_fence(fence_info, fence)
    flush_para()
    return "".join(out) or f'<div style="color:{MUTED};">(empty)</div>'