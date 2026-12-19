"""Building blocks for the live console view: the gate, a state model, a renderer and a redrawn block.

Everything here is pure or takes its inputs (stream, width, clock, sleep) as arguments, so it can be tested without a
terminal. Nothing connects to a command: the live view wires these up. Plain ANSI, standard library only.
"""

from __future__ import annotations

import codecs
import re
import threading
import time
import unicodedata
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from types import TracebackType
from typing import TextIO

# --- the gate -----------------------------------------------------------------------------------------------------


def _is_tty(stream: TextIO) -> bool:
    try:
        return bool(stream.isatty())
    except (AttributeError, ValueError):  # no isatty, or a closed stream
        return False


def _is_utf8(stream: TextIO) -> bool:
    try:
        return codecs.lookup(stream.encoding or "").name == "utf-8"
    except (AttributeError, LookupError, TypeError):
        return False


def live_allowed(*, stdout: TextIO, stderr: TextIO, env: Mapping[str, str], as_json: bool, quiet: bool, dry_run: bool) -> bool:
    """True when the live view may be used. The mode flags come first: under --json `sys.stdout` is stderr, so the
    tty checks alone would say yes."""
    if as_json or quiet or dry_run:
        return False
    if "NO_COLOR" in env or "CI" in env:  # any value, even an empty one
        return False
    if env.get("TERM") in (None, "", "dumb"):
        return False
    return _is_tty(stdout) and _is_tty(stderr) and _is_utf8(stdout)


# --- text from connectors -----------------------------------------------------------------------------------------

_ESCAPES = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"  # CSI: colours, cursor moves, clear screen
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?"  # OSC: window title, hyperlinks (up to BEL or ST)
    r"|\x1b[PX^_][^\x1b]*(?:\x1b\\)?"  # DCS, SOS, PM, APC strings
    r"|\x1b[ -/]*[0-~]"  # two-character escapes
)
_LINE_BREAKS = "\r\n\t\v\f\x85  "
_BIDI = "‎‏‪‫‬‭‮⁦⁧⁨⁩"  # reorder what is shown around them
_DROP = {ord(c): None for c in _BIDI}
_DROP.update({o: " " for o in map(ord, _LINE_BREAKS)})


def clean(text: str) -> str:
    """Connector text on one clean line: escape sequences and control characters gone, printable Unicode kept."""
    text = _ESCAPES.sub("", text).translate(_DROP)
    text = "".join(c for c in text if unicodedata.category(c) != "Cc")
    return " ".join(text.split())


def display_width(text: str) -> int:
    """Terminal columns the text takes (no ANSI codes in it): wide characters count 2, combining marks 0."""
    total = 0
    for ch in text:
        if unicodedata.combining(ch) or unicodedata.category(ch) in ("Mn", "Me", "Cf"):
            continue
        total += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return total


# --- state --------------------------------------------------------------------------------------------------------

STATUSES = ("pending", "running", "ok", "failed", "skipped", "interrupted")
MAX_WARNINGS = 5  # kept per connector: the most recent, so the block stays short


@dataclass
class Stage:
    name: str
    status: str = "pending"  # pending|running|ok|failed|skipped (anything else shows as pending)


@dataclass
class Row:
    name: str
    status: str = "pending"
    started: float | None = None
    ended: float | None = None
    detail: str = ""
    stages: list[Stage] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class State:
    """What the block shows. Written from the chain and the stderr pump thread, read by the ticker thread: every
    method takes `lock`, and `render` holds it while it reads."""

    rows: dict[str, Row] = field(default_factory=dict)
    skips: list[tuple[str, str]] = field(default_factory=list)  # (connector, reason) for those that never ran
    lock: threading.RLock = field(default_factory=threading.RLock, repr=False, compare=False)

    def row(self, name: str) -> Row:
        with self.lock:
            return self.rows.setdefault(name, Row(name))

    def is_running(self, name: str) -> bool:
        """Only a running connector's lines belong on a row: stderr while it was only being asked its questions, or
        a pump thread that outlives its connector, must not create or change one."""
        with self.lock:
            row = self.rows.get(name)
            return row is not None and row.status == "running"

    def start(self, name: str, now: float) -> None:
        with self.lock:
            row = self.row(name)
            row.status, row.started, row.ended = "running", now, None

    def set_detail(self, name: str, text: str) -> None:
        with self.lock:
            self.row(name).detail = text

    def set_stages(self, name: str, stages: Iterable[Stage | tuple[str, str]]) -> None:
        with self.lock:
            self.row(name).stages = [s if isinstance(s, Stage) else Stage(*s) for s in stages]

    def warn(self, name: str, line: str) -> None:
        with self.lock:
            warnings = self.row(name).warnings
            warnings.append(line)
            del warnings[:-MAX_WARNINGS]

    def finish(self, name: str, status: str, now: float, detail: str | None = None) -> None:
        if status not in STATUSES or status in ("pending", "running"):
            raise ValueError(f"not a final status: {status!r}")
        with self.lock:
            row = self.row(name)
            row.status, row.ended = status, now
            if detail is not None:
                row.detail = detail

    def skip(self, name: str, reason: str) -> None:
        with self.lock:
            self.skips.append((name, reason))


# --- rendering ----------------------------------------------------------------------------------------------------

SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
SPINNER_HZ = 8  # frames per second, the same rate the block ticks at

_RESET = "\033[0m"
_SGR = {"bold": "1", "dim": "2", "red": "31", "green": "32", "yellow": "33"}
_GLYPH = {"pending": "·", "ok": "✓", "failed": "✗", "skipped": "–", "interrupted": "!"}
_GLYPH_STYLE = {"pending": "dim", "ok": "green", "failed": "red", "skipped": "dim", "interrupted": "yellow"}

Seg = tuple[str, str]  # (text, style): a style is SGR names joined with "+", or ""


def format_elapsed(seconds: float) -> str:
    s = max(0, int(seconds))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m{s % 60:02d}s"
    return f"{s // 3600}h{s % 3600 // 60:02d}m{s % 60:02d}s"


def _spinner(now: float) -> str:
    return SPINNER[int(now * SPINNER_HZ) % len(SPINNER)]


def _glyph(status: str, now: float) -> Seg:
    if status == "running":
        return _spinner(now), "bold"
    status = status if status in _GLYPH else "pending"
    return _GLYPH[status], _GLYPH_STYLE[status]


def _fit(segs: list[Seg], width: int) -> list[Seg]:
    """Cut to `width` columns, with a `…` when something was cut. Works on text, so no ANSI code is ever split."""
    width = max(1, width)
    if sum(display_width(t) for t, _ in segs) <= width:
        return segs
    budget, out = width - 1, []  # one column for the ellipsis
    for text, style in segs:
        kept = []
        for ch in text:
            w = display_width(ch)
            if w > budget:
                out.append(("".join(kept) + "…", style))
                return out
            budget -= w
            kept.append(ch)
        out.append((text, style))
    return out  # unreachable: the total was over the width


def _paint(segs: list[Seg], color: bool) -> str:
    if not color:
        return "".join(t for t, _ in segs)
    out = []
    for text, style in segs:
        codes = ";".join(_SGR[s] for s in style.split("+") if s)
        out.append(f"\033[{codes}m{text}{_RESET}" if codes and text else text)
    return "".join(out)


def _pad(text: str, width: int) -> str:
    return text + " " * max(0, width - display_width(text))


def _trim(segs: list[Seg]) -> list[Seg]:
    while segs and not segs[-1][0].strip():
        segs.pop()
    if segs:
        segs[-1] = (segs[-1][0].rstrip(), segs[-1][1])
    return segs


def _elapsed(row: Row, now: float) -> str:
    if row.started is None:
        return ""
    end = now if row.status == "running" or row.ended is None else row.ended
    return format_elapsed(end - row.started)


def _stage_line(stages: list[Stage], now: float) -> list[Seg]:
    segs: list[Seg] = [("    ", "")]
    for i, stage in enumerate(stages):
        glyph, style = _glyph(stage.status, now)
        if i:
            segs.append(("  ", ""))
        done = stage.status in ("ok", "skipped")
        segs += [(glyph, style), (" " + clean(stage.name), "dim" if done else "red" if style == "red" else "")]
    return segs


def render(state: State, *, width: int, now: float, color: bool) -> list[str]:
    """The block for `state` at `width` columns and clock `now`: one line per row, stages under a running or failed
    row, kept warnings under their row, then the skips grouped by reason. No line is wider than `width`."""
    with state.lock:
        shown = [r for r in state.rows.values() if r.status != "skipped"]
        name_w = max((display_width(clean(r.name)) for r in shown), default=0)
        elapsed = {r.name: _elapsed(r, now) for r in shown}
        elapsed_w = max((len(e) for e in elapsed.values()), default=0)
        lines: list[list[Seg]] = []
        for r in shown:
            glyph, glyph_style = _glyph(r.status, now)
            name_style = {"running": "bold", "failed": "red", "interrupted": "yellow", "pending": "dim"}.get(r.status, "")
            segs: list[Seg] = [(glyph, glyph_style), (" " + _pad(clean(r.name), name_w), name_style)]
            if elapsed_w:
                segs.append(("  " + _pad(elapsed[r.name], elapsed_w), "dim"))
            detail = clean(r.detail)
            if detail:
                segs.append(("  " + detail, "dim" if r.status == "ok" else ""))
            lines.append(_trim(segs))
            if r.stages and r.status in ("running", "failed"):
                lines.append(_stage_line(r.stages, now))
            lines += [[("    " + clean(w), "yellow")] for w in r.warnings]
        lines += _skip_lines(state)
        return [_paint(_fit(segs, width), color) for segs in lines]


def _skip_lines(state: State) -> list[list[Seg]]:
    by_reason: dict[str, list[str]] = {}
    pairs = list(state.skips) + [(r.name, r.detail) for r in state.rows.values() if r.status == "skipped"]
    for name, reason in pairs:
        by_reason.setdefault(clean(reason), []).append(clean(name))
    return [[("– skipped  " + ", ".join(names) + (f" ({reason})" if reason else ""), "dim")] for reason, names in by_reason.items()]


# --- the block ----------------------------------------------------------------------------------------------------

_HIDE, _SHOW = "\033[?25l", "\033[?25h"
_CLEAR_BELOW = "\033[J"


def _up(n: int) -> str:
    return f"\033[{n}A" if n else ""


class Block:
    """A block of lines redrawn in place on `stream`, ticking from its own thread.

    `frame(now)` returns the lines to show (each no wider than the terminal: the renderer reads the width). The
    cursor is hidden while the block is drawn. `clear()`, `stop()` and leaving a `with` block (also by an exception)
    always end with the cursor shown, at column 0 of a clean line. A frame that raises is never swallowed: from
    `start()`/`draw()` it propagates; in the ticker thread it clears the block, stops ticking and is re-raised by
    `stop()` (or `check()`), and kept on `error`. The caller decides the fallback.
    """

    def __init__(
        self,
        stream: TextIO,
        frame: Callable[[float], list[str]],
        *,
        hz: float = SPINNER_HZ,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._stream, self._frame, self._period = stream, frame, 1.0 / hz
        self._clock, self._sleep = clock, sleep
        self._lock = threading.RLock()
        self._drawn = 0  # lines on screen, the cursor sits under the last one
        self._hidden = False
        self._paused = False
        self._stopped = False
        self._halt: threading.Event | None = None
        self._thread: threading.Thread | None = None
        self.error: BaseException | None = None
        self._raised = False

    # drawing

    def draw(self, now: float | None = None) -> None:
        """One frame, now. A no-op while paused or after the block was stopped."""
        with self._lock:
            if self._paused or self._stopped:
                return
            lines = self._frame(self._clock() if now is None else now)  # may raise: nothing has been written yet
            out = "" if self._hidden else _HIDE
            self._hidden = True
            out += "\r" + _up(self._drawn) + _CLEAR_BELOW + "".join(line + "\n" for line in lines)
            self._write(out)
            self._drawn = len(lines)

    def clear(self) -> None:
        """Erase the block and leave the cursor shown at column 0 of a clean line."""
        with self._lock:
            if not (self._drawn or self._hidden):
                return
            self._write("\r" + _up(self._drawn) + _CLEAR_BELOW + _SHOW)
            self._drawn, self._hidden = 0, False

    def _write(self, text: str) -> None:
        self._stream.write(text)
        self._stream.flush()

    # ticking

    def start(self) -> Block:
        """Draw the first frame (errors raise here) and start ticking."""
        with self._lock:
            self._stopped = self._paused = False
            self.error, self._raised = None, False
            self.draw()
            self._start_thread()
        return self

    def _start_thread(self) -> None:
        halt = threading.Event()
        thread = threading.Thread(target=self._tick, args=(halt,), name="release-live", daemon=True)
        self._halt, self._thread = halt, thread
        thread.start()

    def _tick(self, halt: threading.Event) -> None:
        deadline = self._clock()
        while not halt.is_set():
            deadline += self._period
            self._sleep(max(0.0, deadline - self._clock()))
            deadline = max(deadline, self._clock() - self._period)  # a slow frame doesn't cause a burst to catch up
            try:
                with self._lock:
                    if halt.is_set():
                        return
                    self.draw()
            except BaseException as exc:  # handed to the caller by stop()/check(), never swallowed
                with self._lock:
                    self.error = exc
                    self._paused = True
                    self._finish_clear()
                return

    def _finish_clear(self) -> None:
        try:
            self.clear()
        except Exception:  # the stream is gone: nothing more can be done for it
            pass

    def _join_ticker(self) -> None:
        halt, thread = self._halt, self._thread
        if halt is not None:
            halt.set()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.0)
        self._halt = self._thread = None

    def pause(self) -> None:
        """Clear the block and stop ticking until `resume()` (around an `input()` or a hook)."""
        with self._lock:
            self._paused = True
            self.clear()
            halt = self._halt
            if halt is not None:
                halt.set()
        self._join_ticker()

    def resume(self) -> None:
        with self._lock:
            if self._stopped or not self._paused or self.error is not None:
                return
            self._paused = False
            self.draw()
            self._start_thread()

    def check(self) -> None:
        """Raise the error the ticker thread stopped on, once."""
        if self.error is not None and not self._raised:
            self._raised = True
            raise self.error

    def stop(self, *, keep: bool = False) -> None:
        """Stop ticking and leave the terminal clean. `keep=True` leaves the last frame on screen instead of erasing
        it, with the cursor shown on the line under it."""
        try:
            with self._lock:
                if not self._stopped and keep and self.error is None and not self._paused:
                    try:
                        self.draw()
                    finally:
                        self._stopped = True
                        self._drawn = 0
                        if self._hidden:
                            self._hidden = False
                            self._write("\r" + _SHOW)
                else:
                    self._stopped = True
                    self._finish_clear()
        finally:
            self._join_ticker()
        self.check()

    def __enter__(self) -> Block:
        return self.start()

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None) -> None:
        if exc_type is None:
            self.stop()
        else:
            try:
                self.stop()
            except BaseException:  # the exception already in flight wins; ours stays on `error`
                pass
