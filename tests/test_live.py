"""The live console building blocks: gate, text cleaning, rendering, and the redrawn block."""

import io
import re
import threading
import time

import pytest

from release_cli import live
from release_cli.live import Block, State, clean, display_width, live_allowed, render

ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def strip(line: str) -> str:
    return ANSI.sub("", line)


class FakeStream(io.StringIO):
    encoding = "utf-8"

    def __init__(self, tty: bool = True, encoding: str = "utf-8") -> None:
        super().__init__()
        self._tty = tty
        self.encoding = encoding

    def isatty(self) -> bool:
        return self._tty


# --- gate ---------------------------------------------------------------------------------------------------------

GOOD_ENV = {"TERM": "xterm-256color"}


def allowed(**over) -> bool:
    args = {
        "stdout": FakeStream(),
        "stderr": FakeStream(),
        "env": dict(GOOD_ENV),
        "as_json": False,
        "quiet": False,
        "dry_run": False,
    }
    args.update(over)
    return live_allowed(**args)


def test_gate_open_when_everything_is_a_terminal():
    assert allowed() is True


@pytest.mark.parametrize(
    "over",
    [
        {"as_json": True},
        {"quiet": True},
        {"dry_run": True},
        {"env": {"TERM": "xterm", "NO_COLOR": "1"}},
        {"env": {"TERM": "xterm", "NO_COLOR": ""}},
        {"env": {"TERM": "xterm", "CI": "true"}},
        {"env": {"TERM": "dumb"}},
        {"env": {}},
        {"stdout": FakeStream(tty=False)},
        {"stderr": FakeStream(tty=False)},
        {"stdout": FakeStream(encoding="latin-1")},
    ],
    ids=["json", "quiet", "dry_run", "no_color", "no_color_empty", "ci", "term_dumb", "term_unset", "stdout_pipe", "stderr_pipe", "latin1"],
)
def test_gate_each_condition_alone_closes_it(over):
    assert allowed(**over) is False


def test_gate_json_wins_even_when_both_streams_are_terminals():
    # --json swaps sys.stdout for stderr, so both look like terminals: the mode flag has to decide
    assert allowed(as_json=True, stdout=FakeStream(), stderr=FakeStream()) is False


def test_gate_accepts_utf8_spelling_variants():
    assert allowed(stdout=FakeStream(encoding="UTF8")) is True
    assert allowed(stdout=FakeStream(encoding="utf_8")) is True


def test_gate_stream_without_isatty_or_encoding_is_closed():
    class Bare:
        pass

    assert allowed(stdout=Bare()) is False


# --- clean --------------------------------------------------------------------------------------------------------


def test_clean_connector_text_becomes_one_clean_line():
    assert clean("build \x1b[2J\x1b[Hok\rdone\x07\nnext") == "build ok done next"


@pytest.mark.parametrize(
    "dirty, expected",
    [
        ("\x1b]0;owned\x07title", "title"),  # OSC window title
        ("\x1b]8;;https://example.com\x1b\\link\x1b]8;;\x1b\\", "link"),  # hyperlink
        ("\x1b[31mred\x1b[0m", "red"),
        ("cut\x1b", "cut"),  # an escape cut off at the end
        ("a‮b", "ab"),  # bidi override would reorder what is shown
        ("  spaced \t out  ", "spaced out"),
        ("déjà vu ✓ 日本", "déjà vu ✓ 日本"),  # printable Unicode stays
    ],
)
def test_clean_strips_escapes_and_keeps_printable_unicode(dirty, expected):
    assert clean(dirty) == expected


# --- render -------------------------------------------------------------------------------------------------------

T0 = 1000.0


def chain_state() -> State:
    """Mid-run: one done, one running with stages, one failed, skips, and a kept warning."""
    s = State()
    s.start("demo-build", T0)
    s.finish("demo-build", "ok", T0 + 122, "build #23")
    s.start("demo-deploy", T0 + 122)
    s.set_detail("demo-deploy", "running")
    s.set_stages("demo-deploy", [("Checkout", "ok"), ("Validate", "ok"), ("Deploy", "running"), ("Verify", "pending")])
    s.warn("demo-deploy", "warning: slow registry")
    s.start("demo-sign", T0)
    s.finish("demo-sign", "failed", T0 + 9, "exit 2")
    s.set_stages("demo-sign", [("Prepare", "ok"), ("Sign", "failed")])
    s.skip("go-build", "no go.mod")
    s.skip("homebrew-tap", "no go.mod")
    s.skip("notify", "disabled")
    return s


# At this clock the deploy has run 1m10s and the spinner is on its third frame (⠹): int(now * 8) % 10 == 2
SNAP_NOW = T0 + 192.75


def test_render_width_100_snapshot():
    lines = render(chain_state(), width=100, now=SNAP_NOW, color=False)
    assert lines == [
        "✓ demo-build   2m02s  build #23",
        "⠹ demo-deploy  1m10s  running",
        "    ✓ Checkout  ✓ Validate  ⠹ Deploy  · Verify",
        "    warning: slow registry",
        "✗ demo-sign    9s     exit 2",
        "    ✓ Prepare  ✗ Sign",
        "– skipped  go-build, homebrew-tap (no go.mod)",
        "– skipped  notify (disabled)",
    ]


def test_render_done_row_is_one_line_and_pending_row_has_its_glyph():
    s = State()
    s.start("demo-build", T0)
    s.set_stages("demo-build", [("Build", "ok")])
    s.finish("demo-build", "ok", T0 + 5)
    s.row("demo-deploy")  # not started
    assert render(s, width=100, now=T0 + 6, color=False) == ["✓ demo-build   5s", "· demo-deploy"]


@pytest.mark.parametrize("width", [100, 40, 20, 8])
def test_render_no_line_is_wider_than_the_width(width):
    s = chain_state()
    s.set_detail("demo-build", "a very long detail " * 10 + "日本語" * 20)
    s.warn("demo-build", "warning: " + "x" * 200)
    for color in (False, True):
        lines = render(s, width=width, now=T0 + 192, color=color)
        assert lines
        assert all(display_width(strip(line)) <= width for line in lines), (width, color)


def test_render_width_cut_marks_the_cut_and_keeps_the_start():
    lines = render(chain_state(), width=40, now=T0 + 192, color=False)
    assert lines[0] == "✓ demo-build   2m02s  build #23"
    assert lines[-2] == "– skipped  go-build, homebrew-tap (no g…"


def test_render_wide_characters_count_two_columns():
    s = State()
    s.start("demo-build", T0)
    s.set_detail("demo-build", "日本語日本語日本語")
    (line,) = render(s, width=20, now=T0, color=False)
    assert display_width(line) <= 20 and line.endswith("…")


def test_render_cleans_connector_text_in_every_field():
    s = State()
    s.start("demo-build", T0)
    s.set_detail("demo-build", "\x1b[2Jwiped\r\nscreen\x07")
    s.warn("demo-build", "warning: \x1b[31mred\x1b[0m")
    s.set_stages("demo-build", [("Bu\x1b[2Jild", "running")])
    s.skip("a\nb", "why\x1b[H")
    out = render(s, width=100, now=T0, color=False)
    assert all("\x1b" not in line and "\r" not in line and "\x07" not in line for line in out)
    assert out[0].endswith("wiped screen")


def test_render_spinner_moves_with_the_clock_only():
    s = State()
    s.start("demo-build", T0)
    frames = {render(s, width=50, now=T0 + i / 8, color=False)[0][0] for i in range(10)}
    assert len(frames) == 10
    assert render(s, width=50, now=T0, color=False) == render(s, width=50, now=T0, color=False)


def test_render_color_has_codes_and_removing_them_gives_the_plain_text():
    s = chain_state()
    colored = render(s, width=100, now=T0 + 192, color=True)
    plain = render(s, width=100, now=T0 + 192, color=False)
    assert any("\x1b[" in line for line in colored)
    assert [strip(line) for line in colored] == plain
    assert "\x1b[32m✓" in colored[0] and "\x1b[31m✗" in "".join(colored)  # done green, failed red
    assert "\x1b[33m    warning" in "".join(colored)  # warning yellow


def test_render_skipped_row_joins_the_grouped_skips():
    s = State()
    s.skip("a", "no go.mod")
    s.start("b", T0)
    s.finish("b", "skipped", T0 + 1, "no go.mod")
    assert render(s, width=100, now=T0 + 2, color=False) == ["– skipped  a, b (no go.mod)"]


def test_render_interrupted_row_has_a_glyph_and_no_stages():
    s = State()
    s.start("demo-deploy", T0)
    s.set_stages("demo-deploy", [("Deploy", "running")])
    s.finish("demo-deploy", "interrupted", T0 + 3)
    assert render(s, width=100, now=T0 + 9, color=False) == ["! demo-deploy  3s"]


def test_render_keeps_only_the_most_recent_warnings():
    s = State()
    for i in range(live.MAX_WARNINGS + 3):
        s.warn("demo-build", f"warning: {i}")
    assert s.rows["demo-build"].warnings[0] == "warning: 3"


@pytest.mark.parametrize("seconds, text", [(0, "0s"), (59.9, "59s"), (60, "1m00s"), (122, "2m02s"), (3725, "1h02m05s"), (-4, "0s")])
def test_render_elapsed_format(seconds, text):
    assert live.format_elapsed(seconds) == text


def test_state_rejects_a_status_that_is_not_final():
    with pytest.raises(ValueError):
        State().finish("a", "running", T0)


# --- no_color -----------------------------------------------------------------------------------------------------


def test_no_color_output_has_no_escape_and_every_row_starts_with_its_glyph():
    s = chain_state()
    s.start("demo-late", T0 + 150)
    s.finish("demo-late", "interrupted", T0 + 160)
    s.row("demo-next")
    lines = render(s, width=100, now=T0 + 192, color=False)
    assert not any("\x1b" in line for line in lines)
    rows = [line for line in lines if not line.startswith(" ")]
    glyphs = {line[0] for line in rows}
    assert glyphs <= set("✓✗–·!") | set(live.SPINNER)
    assert {"✓", "✗", "–", "·", "!"} <= glyphs and glyphs & set(live.SPINNER)  # one row per state, all marked


# --- cleanup ------------------------------------------------------------------------------------------------------


class Screen:
    """Replays the escape codes the block writes, to see what a terminal would show."""

    def __init__(self, out: str) -> None:
        self.lines, self.row, self.col, self.cursor_visible = [""], 0, 0, True
        i = 0
        while i < len(out):
            ch = out[i]
            if ch == "\x1b":
                m = re.match(r"\x1b\[([?0-9;]*)([A-Za-z])", out[i:])
                assert m, repr(out[i : i + 8])
                self.csi(m.group(1), m.group(2))
                i += m.end()
                continue
            if ch == "\n":
                self.row += 1
                self.col = 0
                while len(self.lines) <= self.row:
                    self.lines.append("")
            elif ch == "\r":
                self.col = 0
            else:
                line = self.lines[self.row].ljust(self.col)
                self.lines[self.row] = line[: self.col] + ch + line[self.col + 1 :]
                self.col += 1
            i += 1

    def csi(self, args: str, final: str) -> None:
        if final == "A":
            self.row = max(0, self.row - int(args or 1))
        elif final == "J":
            self.lines[self.row] = self.lines[self.row][: self.col]
            del self.lines[self.row + 1 :]
        elif args == "?25" and final in "lh":
            self.cursor_visible = final == "h"
        else:
            raise AssertionError(f"unexpected escape {args}{final}")

    def visible(self) -> list[str]:
        return [line for line in self.lines if line]


def block_on(stream, frames, **kw):
    it = iter(frames)
    last: list[list[str]] = [[]]

    def frame(now):
        try:
            last[0] = next(it)
        except StopIteration:
            pass
        return last[0]

    return Block(stream, frame, **kw)


def test_cleanup_stop_erases_the_block_and_shows_the_cursor():
    out = FakeStream()
    b = block_on(out, [["one", "two", "three"], ["one", "two"]], sleep=lambda d: time.sleep(0.5))
    b.start()
    assert Screen(out.getvalue()).cursor_visible is False
    b.draw()
    mid = Screen(out.getvalue())
    assert mid.visible() == ["one", "two"]  # the shorter frame left nothing of the third line
    b.stop()
    end = Screen(out.getvalue())
    assert end.visible() == [] and end.col == 0 and end.cursor_visible is True
    assert out.getvalue().endswith("\x1b[?25h")


def test_cleanup_after_an_exception_inside_with():
    out = FakeStream()
    with pytest.raises(RuntimeError, match="boom"):
        with block_on(out, [["one", "two"]], sleep=lambda d: time.sleep(0.5)):
            raise RuntimeError("boom")
    end = Screen(out.getvalue())
    assert end.visible() == [] and end.col == 0 and end.cursor_visible is True


def test_cleanup_stop_is_idempotent_and_clear_before_any_draw_writes_nothing():
    out = FakeStream()
    b = block_on(out, [["x"]])
    b.clear()
    b.stop()
    assert out.getvalue() == ""
    b.stop()
    assert out.getvalue() == ""


def test_cleanup_stop_keep_leaves_the_last_frame_and_a_clean_line_below():
    out = FakeStream()
    b = block_on(out, [["one", "two"]], sleep=lambda d: time.sleep(0.5))
    b.start()
    b.stop(keep=True)
    end = Screen(out.getvalue())
    assert end.visible() == ["one", "two"] and end.col == 0 and end.cursor_visible is True
    assert end.lines[end.row] == ""


def test_cleanup_a_frame_that_raises_at_start_propagates_and_leaves_the_stream_untouched():
    def frame(now):
        raise ValueError("bad frame")

    out = FakeStream()
    with pytest.raises(ValueError, match="bad frame"):
        Block(out, frame).start()
    assert out.getvalue() == ""


def test_cleanup_a_frame_that_raises_in_the_ticker_clears_the_block_and_stop_reraises():
    calls = []
    done = threading.Event()

    def frame(now):
        calls.append(now)
        if len(calls) == 3:
            done.set()
            raise ValueError("bad frame")
        return ["one"]

    out = FakeStream()
    b = Block(out, frame, sleep=lambda d: time.sleep(0.001)).start()
    assert done.wait(2)
    for _ in range(200):  # the thread finishes clearing right after the raise
        if b.error is not None and Screen(out.getvalue()).cursor_visible:
            break
        time.sleep(0.005)
    end = Screen(out.getvalue())
    assert end.visible() == [] and end.cursor_visible is True
    with pytest.raises(ValueError, match="bad frame"):
        b.stop()
    b.stop()  # raised once only
    assert len(calls) == 3  # ticking stopped


def test_cleanup_an_exception_in_flight_is_not_replaced_by_the_ticker_error():
    done = threading.Event()
    n = []

    def frame(now):
        n.append(now)
        if len(n) == 2:
            done.set()
            raise ValueError("render")
        return ["x"]

    out = FakeStream()
    with pytest.raises(KeyError):
        with Block(out, frame, sleep=lambda d: time.sleep(0.001)):
            assert done.wait(2)
            raise KeyError("original")
    assert Screen(out.getvalue()).cursor_visible is True


# --- ticker -------------------------------------------------------------------------------------------------------


class FakeTime:
    """A clock that only moves when the ticker sleeps; slows the thread so a test can stop it."""

    def __init__(self, ticks: int) -> None:
        self.t = 50.0
        self.sleeps: list[float] = []
        self.reached = threading.Event()
        self.ticks = ticks

    def clock(self) -> float:
        return self.t

    def sleep(self, d: float) -> None:
        self.sleeps.append(d)
        self.t += d
        if len(self.sleeps) >= self.ticks:
            self.reached.set()
        time.sleep(0.002)


def test_ticker_redraws_about_eight_times_a_second_with_the_injected_clock():
    ft = FakeTime(ticks=4)
    seen: list[float] = []

    def frame(now):
        seen.append(now)
        return [f"t={now}"]

    out = FakeStream()
    b = Block(out, frame, clock=ft.clock, sleep=ft.sleep).start()
    assert ft.reached.wait(2)
    b.stop()
    assert seen[0] == 50.0
    assert seen[1:4] == pytest.approx([50.125, 50.25, 50.375])
    assert ft.sleeps[:3] == pytest.approx([0.125] * 3)
    end = Screen(out.getvalue())
    assert end.visible() == [] and end.cursor_visible is True


def test_ticker_pause_clears_and_stops_ticking_until_resume():
    ft = FakeTime(ticks=2)
    seen: list[float] = []
    out = FakeStream()
    b = Block(out, lambda now: (seen.append(now), ["live"])[1], clock=ft.clock, sleep=ft.sleep).start()
    assert ft.reached.wait(2)
    b.pause()
    drawn = len(seen)
    screen = Screen(out.getvalue())
    assert screen.visible() == [] and screen.col == 0 and screen.cursor_visible is True
    time.sleep(0.05)
    assert len(seen) == drawn  # nothing drawn while paused, not even by a straggling tick
    b.draw()
    assert len(seen) == drawn
    b.resume()
    assert Screen(out.getvalue()).visible() == ["live"]
    b.stop()
    assert Screen(out.getvalue()).visible() == []


def test_ticker_stop_from_another_thread_leaves_no_thread_behind():
    b = Block(FakeStream(), lambda now: ["x"], sleep=lambda d: time.sleep(0.001)).start()
    b.stop()
    assert not [t for t in threading.enumerate() if t.name == "release-live"]
