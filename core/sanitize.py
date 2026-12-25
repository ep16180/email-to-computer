"""Allowlist HTML sanitizer for agent-authored email HTML.

Threat model: the agent's reply is UNTRUSTED input. It is shaped by the
prompt, the files it reads, and anything on the web it fetched — a
prompt-injected reply could carry markup that phishes the recipient,
tracks them, or (in the panel's project preview) runs in their browser.
Nothing the agent writes is ever placed into an email or served by the
panel without passing through here.

Strategy — parse, then rebuild from an allowlist:

* only a conservative tag set survives (email-compatible text/table/media
  tags); everything else is either dropped with its content (script,
  style, svg, math, iframe, form controls, …) or unwrapped (unknown
  layout tags keep their text children)
* every attribute is checked per tag: URLs only http/https/mailto (and
  ``cid:`` for ``<img>``), numbers only, styles only through a property
  allowlist with a conservative value charset
* all text is HTML-escaped on output, so no decoded entity can ever
  re-form markup
* comments, declarations and processing instructions are dropped; the
  output is always tag-balanced
* nesting depth and input/output sizes are capped (anti-bomb)

The rebuild is escape-before-insert: markup is generated from tag names
and validated values only, never copied byte-for-byte from the input.

Also provides the image-attachment helpers used by the CID inline-image
pipeline (extension allowlist + magic-byte verification).
"""
import html as _html
import re
from html.parser import HTMLParser

# ---------------------------------------------------------------------------
# image attachments (CID inline) — shared by dispatch (validation) and the
# email renderer (extension allowlist)
# ---------------------------------------------------------------------------

IMAGE_MIMES = {".png": "image/png", ".jpg": "image/jpeg",
               ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp"}
IMAGE_MAX_BYTES = 3 * 1024 * 1024      # per image
IMAGES_MAX_TOTAL = 12 * 1024 * 1024    # per reply
IMAGES_MAX_COUNT = 8                   # per reply


def magic_image_mime(head):
    """MIME type from the file's magic bytes, or None when it matches no
    supported image format. Guards against a file with a misleading
    extension (an image part must actually be an image)."""
    head = bytes(head or b"")
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"GIF87a") or head.startswith(b"GIF89a"):
        return "image/gif"
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return "image/webp"
    return None


# ---------------------------------------------------------------------------
# URL validation
# ---------------------------------------------------------------------------

_CTRL_RE = re.compile(r"[\x00-\x20\x7f]+")


def safe_url(url, schemes=("http", "https", "mailto", "cid")):
    """Normalized URL when its scheme is allowed, else None.

    Whitespace and control characters are stripped everywhere (browsers
    ignore them inside URLs; attackers use them to split scheme names),
    then the lowercased prefix before the first ':' must be an allowed
    scheme. Relative and scheme-relative URLs, javascript:/vbscript:/
    data: and anything without an allowed scheme are rejected.
    """
    if not isinstance(url, str):
        return None
    s = _CTRL_RE.sub("", url)
    if not s or len(s) > 2000 or "<" in s or ">" in s:
        return None
    head, sep, _rest = s.partition(":")
    if not sep:
        return None  # relative or scheme-relative — meaningless in email
    if head.lower() not in schemes:
        return None
    return s


# ---------------------------------------------------------------------------
# style attribute filtering
# ---------------------------------------------------------------------------

_STYLE_PROPS = frozenset({
    "color", "background", "background-color", "font-family", "font-size",
    "font-style", "font-weight", "font-variant", "text-align",
    "text-decoration", "text-indent", "text-transform", "letter-spacing",
    "word-spacing", "line-height", "white-space", "word-break",
    "overflow-wrap", "vertical-align", "display", "list-style-type",
    "margin", "margin-top", "margin-right", "margin-bottom", "margin-left",
    "padding", "padding-top", "padding-right", "padding-bottom",
    "padding-left", "border", "border-top", "border-right",
    "border-bottom", "border-left", "border-color", "border-width",
    "border-style", "border-radius", "width", "max-width", "min-width",
    "height", "max-height", "min-height", "box-sizing", "table-layout",
    "border-collapse", "caption-side", "empty-cells",
})

# conservative charset: letters, digits, hex colors, units, punctuation that
# cannot start a new declaration, a url(), an @-import or an IE expression
_SAFE_VALUE_RE = re.compile(r"^[A-Za-z0-9#%.,()+\-_/'\" ]+$")
_BAD_VALUE_FRAGMENTS = ("url(", "expression", "javascript", "vbscript", "@", "/*")


def sanitize_style(value):
    """Filter a style attribute value to allowed properties + safe values.

    Declarations split on ';'; each must name an allowed property and carry
    a value from the conservative charset with no url()/expression/@-import
    fragments. Returns the filtered attribute value (possibly '').
    """
    if not isinstance(value, str) or len(value) > 2000:
        return ""
    kept = []
    for decl in value.split(";"):
        if ":" not in decl:
            continue
        prop, val = decl.split(":", 1)
        prop = prop.strip().lower()
        val = val.strip()
        if prop not in _STYLE_PROPS or not val or len(val) > 300:
            continue
        if not _SAFE_VALUE_RE.match(val):
            continue
        low = val.lower()
        if any(bad in low for bad in _BAD_VALUE_FRAGMENTS):
            continue
        kept.append(f"{prop}:{val}")
    return ";".join(kept)


# ---------------------------------------------------------------------------
# tag / attribute allowlists
# ---------------------------------------------------------------------------

_VOID_TAGS = frozenset({"br", "hr", "img"})

# dropped together with everything inside them
_DROP_CONTENT = frozenset({
    "script", "style", "svg", "math", "iframe", "object", "embed",
    "noscript", "template", "frame", "frameset", "applet", "xmp",
    "listing", "plaintext", "head", "title", "meta", "link", "base",
    "param", "source", "track", "audio", "video", "canvas", "map",
    "area", "portal",
})

_ALLOWED_TAGS = frozenset({
    "a", "b", "i", "u", "s", "strike", "del", "ins", "sub", "sup",
    "small", "strong", "em", "code", "pre", "kbd", "samp", "var",
    "p", "div", "span", "blockquote", "h1", "h2", "h3", "h4", "h5", "h6",
    "ul", "ol", "li", "dl", "dt", "dd", "table", "thead", "tbody",
    "tfoot", "tr", "td", "th", "caption", "colgroup", "col", "hr", "br",
    "img",
})

_TAG_ATTRS = {
    "a": ("href", "title"),
    "img": ("src", "alt", "title", "width", "height"),
    "td": ("colspan", "rowspan", "title"),
    "th": ("colspan", "rowspan", "title", "scope"),
    "ol": ("start", "title"),
    "table": ("title",),
    "tr": ("title",),
}
_GLOBAL_ATTRS = ("title", "style")
_SCOPE_VALUES = frozenset({"row", "col", "rowgroup", "colgroup"})


def _num(value, lo, hi):
    if not re.fullmatch(r"\d{1,5}", str(value or "")):
        return None
    n = int(value)
    return str(n) if lo <= n <= hi else None


def _attr_html(tag, attrs):
    """Render one tag's allowed attributes, all values validated + escaped."""
    allowed = set(_TAG_ATTRS.get(tag, ())) | set(_GLOBAL_ATTRS)
    out = []
    seen = set()
    for name, value in attrs:
        name = (name or "").lower()
        if name not in allowed or name in seen or value is None:
            continue
        seen.add(name)
        value = str(value)
        if len(value) > 1000:
            continue
        if tag == "a" and name == "href":
            value = safe_url(value, ("http", "https", "mailto")) or ""
        elif tag == "img" and name == "src":
            value = safe_url(value, ("cid", "http", "https")) or ""
        elif name in ("width", "height"):
            value = _num(value, 1, 10000) or ""
        elif name in ("colspan", "rowspan"):
            value = _num(value, 1, 1000) or ""
        elif name == "start":
            value = _num(value, 1, 999) or ""
        elif name == "scope":
            value = value.strip().lower()
            if value not in _SCOPE_VALUES:
                value = ""
        elif name == "style":
            value = sanitize_style(value)
        if not value:
            continue
        out.append(f' {name}="{_html.escape(value, quote=True)}"')
    return "".join(out)


# ---------------------------------------------------------------------------
# the rebuilder
# ---------------------------------------------------------------------------

MAX_DEPTH = 60
MAX_OUTPUT = 256 * 1024
MAX_INPUT = 512 * 1024
# output budget reservations: NOTE_RESERVE keeps room for the truncation
# note, and _CLOSE_RESERVE bytes per open tag keep room for every closing
# tag — so capped output is still byte-bounded, note-bearing, and balanced
NOTE_RESERVE = 1024
_CLOSE_RESERVE = 16


class _Rebuilder(HTMLParser):
    def __init__(self, max_depth=MAX_DEPTH, max_output=MAX_OUTPUT):
        super().__init__(convert_charrefs=True)
        self.max_depth = max_depth
        self.max_output = max_output
        self.parts = []
        self.size = 0       # emitted output BYTES
        self.stack = []
        self.dropping = 0   # > 0 inside a _DROP_CONTENT subtree
        self.truncated = False

    def _budget(self):
        return self.max_output - NOTE_RESERVE - len(self.stack) * _CLOSE_RESERVE

    def _emit(self, text):
        blen = len(text.encode("utf-8"))
        if self.size + blen > self._budget():
            self.truncated = True
            return False
        self.parts.append(text)
        self.size += blen
        return True

    def handle_starttag(self, tag, attrs):
        if self.dropping:
            if tag in _DROP_CONTENT:
                self.dropping += 1
            return
        if tag in _DROP_CONTENT:
            self.dropping += 1
            return
        if tag not in _ALLOWED_TAGS or len(self.stack) >= self.max_depth:
            return  # unwrap: the tag is gone, its children are still processed
        rendered = f"<{tag}{_attr_html(tag, attrs)}>"
        if tag in _VOID_TAGS:
            self._emit(rendered)
            return
        # push first: the budget then includes this tag's closing reservation;
        # a failed emit pops it back so no unclosed tag is ever tracked
        self.stack.append(tag)
        if not self._emit(rendered):
            self.stack.pop()

    def handle_startendtag(self, tag, attrs):
        if self.dropping or tag in _DROP_CONTENT or tag not in _ALLOWED_TAGS:
            return
        tail = "" if tag in _VOID_TAGS else f"</{tag}>"
        # self-contained fragment (its close is inside it): no stack change
        self._emit(f"<{tag}{_attr_html(tag, attrs)}>{tail}")

    def handle_endtag(self, tag):
        if self.dropping:
            if tag in _DROP_CONTENT:
                self.dropping = max(0, self.dropping - 1)
            return
        if (tag in _VOID_TAGS or tag not in _ALLOWED_TAGS
                or tag not in self.stack):
            return
        while self.stack:
            opened = self.stack.pop()
            # popping first frees this tag's closing reservation, so the
            # closing tag always fits (<= 16 bytes by construction)
            self._emit(f"</{opened}>")
            if opened == tag:
                break

    def handle_data(self, data):
        if self.dropping or not data:
            return
        self._emit(_html.escape(data, quote=False))

    # comments, declarations and processing instructions are never emitted
    def handle_comment(self, data):
        pass

    def handle_decl(self, decl):
        pass

    def unknown_decl(self, data):
        pass

    def handle_pi(self, data):
        pass

    def close_all(self):
        """Balance the output: close every tag left open (each closing tag
        fits inside the reservation its open tag made)."""
        while self.stack:
            opened = self.stack.pop()
            self._emit(f"</{opened}>")


def sanitize_html(source, max_depth=MAX_DEPTH, max_output=MAX_OUTPUT):
    """Sanitize an agent-authored HTML fragment; returns safe HTML text.

    Input is capped at MAX_INPUT BYTES, output at max_output BYTES (a small
    note is appended when either cap bites; NOTE_RESERVE keeps room for it
    and for every closing tag, so capped output stays balanced). Never
    raises: malformed markup degrades to escaped text or is dropped.
    """
    text = str(source or "")
    capped = False
    if len(text) > MAX_INPUT // 4:  # chars <= bytes: cheap gate before encoding
        encoded = text.encode("utf-8")
        if len(encoded) > MAX_INPUT:
            # cut on a byte boundary and drop a partial trailing sequence
            text = encoded[:MAX_INPUT].decode("utf-8", "ignore")
            capped = True
    rb = _Rebuilder(max_depth=max_depth, max_output=max_output)
    try:
        rb.feed(text)
        rb.close()
    except Exception:
        # HTMLParser is deliberately lenient; if it ever chokes, keep the
        # fragments already rebuilt and drop the rest
        pass
    rb.close_all()
    out = "".join(rb.parts)
    notes = []
    if capped:
        notes.append("input truncated")
    if rb.truncated:
        notes.append("output truncated")
    if notes:
        # the note is appended only as a COMPLETE balanced fragment: full
        # note if it fits the room left under the requested cap, else the
        # minimal balanced note, else omitted — a byte-clamped note could
        # cut mid-markup and leave an unbalanced <div> behind
        room = max_output - len(out.encode("utf-8"))
        full = (f'<div style="color:#6c7086;font-size:12px;">'
                f'({" — ".join(notes)})</div>').encode("utf-8")
        if len(full) <= room:
            out += full.decode("utf-8")
        else:
            minimal = ('<div style="color:#6c7086;font-size:12px;">'
                       '(truncated)</div>').encode("utf-8")
            if len(minimal) <= room:
                out += minimal.decode("utf-8")
    return out
