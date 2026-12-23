"""Batched progress digests.

The Gmail API allows ~60 sends/min per user (messages.send = 100 of 6000
quota units), and one email per tool call is both quota-risky and noisy.
ProgressDigest buffers agent events and flushes a TUI-style "redrawn screen"
digest email when either threshold trips:

  - the buffer reaches `batch_events` events, or
  - `flush_seconds` elapsed since the last flush (checked by a ticker thread,
    so a long silent tool call still produces an update), or
  - the run ends (dispatch calls close()).

Progress mail is best-effort: send failures are logged, never raised into
the agent run.
"""
import logging
import threading
import time

from agents import tui
from core import gmail

log = logging.getLogger("email-agent")

TICK_SECONDS = 1.0


class ProgressDigest:
    def __init__(self, svc, to_addr, subject, thread_id, in_reply_to, references,
                 run_state, mode="tools", batch_events=5, flush_seconds=25):
        self.svc = svc
        self.to_addr = to_addr
        self.subject = subject
        self.thread_id = thread_id
        self.in_reply_to = in_reply_to
        self.references = references
        self.state = run_state
        self.mode = mode
        self.batch_events = max(1, int(batch_events))
        self.flush_seconds = max(2, int(flush_seconds))
        self._buf = []
        self._last_flush = time.time()
        self._lock = threading.Lock()
        # serialises sends: the ticker thread and the event path share one
        # (not thread-safe) googleapiclient service object
        self._flush_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None

    # ---- lifecycle ----

    def start(self):
        self._thread = threading.Thread(target=self._tick, daemon=True)
        self._thread.start()

    def stop(self, join_timeout=5):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=join_timeout)

    def close(self):
        """Final flush at run end (dispatch calls this before stop())."""
        self.flush()

    # ---- event intake ----

    def _wants(self, kind):
        if self.mode == "all":
            return kind in ("tool", "tool_result", "text", "error")
        return kind in ("tool", "tool_result")  # "tools" mode

    def on_event(self, kind, payload):
        if not self._wants(kind):
            return
        with self._lock:
            self._buf.append((kind, payload))
            due = (len(self._buf) >= self.batch_events
                   or time.time() - self._last_flush >= self.flush_seconds)
        if due:
            self.flush()

    # ---- flushing ----

    def _tick(self):
        while not self._stop.wait(TICK_SECONDS):
            with self._lock:
                due = bool(self._buf) and \
                    time.time() - self._last_flush >= self.flush_seconds
            if due:
                self.flush()

    def flush(self):
        with self._lock:
            if not self._buf:
                return
            batch = self._buf[:]
            self._buf.clear()
            self._last_flush = time.time()
        with self._flush_lock:
            try:
                plain, html = tui.render_digest(self.state, batch, self.mode)
                gmail.send_reply(self.svc, self.to_addr, self.subject, plain,
                                 self.thread_id, self.in_reply_to, self.references,
                                 html=html)
                log.info("progress digest sent (%d buffered events)", len(batch))
            except Exception:
                log.exception("progress digest send failed (run continues)")