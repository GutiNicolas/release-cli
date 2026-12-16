"""The live console view: `LiveView` implements the `View` events with the blocks in `live.py`.

One block shows the connector chain: what runs now (bold, spinner, its own clock, detail and stages), what finished
(one quiet line each), what was skipped (grouped by reason). A failure commits the block (the rows stay on screen),
then prints the failed connector's last stderr lines and its log path, then the usual plain text below.

Text that has no live layout goes through the `PlainView` this view owns, with the block paused around it. Any error
while drawing switches the rest of the run to that `PlainView` (one dim notice); it never reaches the chain and never
changes an exit code.
"""

from __future__ import annotations

import os
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, TextIO

from release_cli import live
from release_cli.view import PlainView, ReviewRow

if TYPE_CHECKING:
    from release_cli.connectors import Outcome

TAIL_SHOWN = 5  # last stderr lines kept under a failed row
LOG_LINE = "    log  "
RC_VERSION = re.compile(r"-rc\d+$")


def _columns(stream: TextIO) -> int:
    try:
        return max(20, os.get_terminal_size(stream.fileno()).columns)
    except (OSError, ValueError, AttributeError):
        return 80


class LiveView:
    """`View` for a terminal. See the module docstring. `connector_line` and `connector_progress` run on the stderr
    pump thread and only touch the locked state; the block's own ticker thread does the drawing."""

    live = True

    def __init__(
        self,
        stdout: TextIO,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        columns: Callable[[], int] | None = None,
        plain: PlainView | None = None,
    ) -> None:
        self._out = stdout
        self._clock, self._sleep = clock, sleep
        self._columns = columns or (lambda: _columns(stdout))
        self._plain = plain or PlainView()
        self._state = live.State()
        self._block: live.Block | None = None
        self._tails: dict[str, deque[str]] = {}
        self._released: str | None = None  # the version `released()` announced; the closing is printed after the chain
        self._started: float | None = None  # when the push (or the first connector) began: the closing's clock
        self._closed = False
        self._next: list[dict[str, str]] = []  # `next` items of the connectors that finished, for the closing
        self._off = False  # True once a drawing error switched the rest of the run to plain text
        self._guard = threading.RLock()

    # --- plumbing -----------------------------------------------------------------------------------------------

    def _frame(self, now: float) -> list[str]:
        return live.render(self._state, width=self._columns(), now=now, color=True)

    def _begin(self) -> None:
        if self._block is None:
            self._block = live.Block(self._out, self._frame, clock=self._clock, sleep=self._sleep).start()

    def _fallback(self, exc: BaseException) -> None:
        """A drawing error: stop the block, tell the user once, and print the rest as plain text."""
        with self._guard:
            if self._off:
                return
            self._off = True
            block, self._block = self._block, None
            if block is not None:
                try:
                    block.stop()
                except BaseException:  # the ticker's own error, or a dead stream: nothing more to do for it
                    pass
            try:
                note = live._paint([(f"live view off ({type(exc).__name__}); continuing as plain text", "dim")], True)
                self._out.write(note + "\n")
                self._out.flush()
            except Exception:
                pass

    def _event(self, live_fn: Callable[[], None], plain_fn: Callable[[], Any]) -> Any:
        """Run `live_fn` unless the view is off; an error in it switches to plain and runs `plain_fn` instead."""
        if not self._off:
            try:
                live_fn()
                if self._block is not None:
                    self._block.check()
                return None
            except Exception as exc:
                self._fallback(exc)
        return plain_fn()

    def _commit(self) -> None:
        """Leave what is on screen as it is, end the block, and start the next block from an empty state."""
        with self._guard:
            now = self._clock()
            for row in list(self._state.rows.values()):
                if row.status == "running":
                    self._state.finish(row.name, "interrupted", now)
            block, self._block = self._block, None
            try:
                if block is not None:
                    block.stop(keep=True)  # the last frame reads the state, so it is replaced only afterwards
                elif self._state.rows or self._state.skips:
                    self._write_lines_raw(live.render(self._state, width=self._columns(), now=now, color=True))
            finally:
                self._state = live.State()

    def _write_lines_raw(self, lines: list[str]) -> None:
        for line in lines:
            self._out.write(line + "\n")
        self._out.flush()

    def _write_lines(self, lines: list[list[live.Seg]]) -> None:
        width = self._columns()
        for segs in lines:
            self._out.write(live._paint(live._fit(segs, width), True) + "\n")
        self._out.flush()

    # --- text with no live layout ---------------------------------------------------------------------------------

    def _text(self, fn: Callable[..., Any], *args: Any, **kw: Any) -> Any:
        """Plain text with the block paused around it, so a line never lands inside the block."""
        block = self._block
        if block is None or self._off:
            return fn(*args, **kw)
        try:
            block.pause()
        except Exception as exc:
            self._fallback(exc)
            return fn(*args, **kw)
        try:
            return fn(*args, **kw)
        finally:
            try:
                block.resume()
            except Exception as exc:
                self._fallback(exc)

    def info(self, msg: str) -> None:
        self._text(self._plain.info, msg)

    def alert(self, msg: str) -> None:
        self._text(self._plain.alert, msg)

    def warn(self, msg: str) -> None:
        self._text(self._plain.warn, msg)

    def result(self, msg: str) -> None:
        self._text(self._plain.result, msg)

    def stderr_line(self, msg: str) -> None:
        self._text(self._plain.stderr_line, msg)

    # --- release ----------------------------------------------------------------------------------------------------

    def _say(self, lines: list[list[live.Seg]]) -> None:
        """Static lines, fitted to the width, with the block paused around them."""

        def write() -> None:
            try:
                self._write_lines(lines)
            except Exception as exc:  # a dead terminal: the rest of the run is plain text
                self._fallback(exc)

        self._text(write)

    def header(self, *, dry_run: bool, fields: Sequence[tuple[str, str]], hooks: Sequence[tuple[str, str]]) -> None:
        if self._off:
            return self._plain.header(dry_run=dry_run, fields=fields, hooks=hooks)
        by = dict(fields)
        title: list[live.Seg] = [
            (by.get("PROJECT ARTIFACT", ""), "bold"),
            (f"  {by.get('CURRENT VERSION', '')} → {by.get('RELEASE VERSION', '')}", ""),
            (f"   {by.get('TOOL', '')}", "dim"),
        ]
        known = {"PROJECT ARTIFACT", "CURRENT VERSION", "RELEASE VERSION", "TOOL", "NEXT SNAPSHOT", "TAGS"}
        more = [f"next {by['NEXT SNAPSHOT']}"] if "NEXT SNAPSHOT" in by else []
        more += [f"tags {by['TAGS']}"] if "TAGS" in by else []
        more += [f"{label.lower()} {value}" for label, value in fields if label not in known]
        more += [f"hook {when}: {cmd}" for when, cmd in hooks]
        lines = [title, [("  " + " · ".join(live.clean(m) for m in more), "dim")]]
        self._say(lines)

    def hook_started(self, name: str) -> None:
        self._say([[(f"  running {live.clean(name)}", "dim")]])

    def hook_finished(self, name: str, ok: bool) -> None:
        pass  # a failing hook ends with the rollback text and exit code the release flow already gives

    def pushed(self, version: str, tags: Sequence[str]) -> None:
        self._started = self._clock()
        self._say([[("✓", "green"), (f" pushed  {live.clean(version)}", "")], []])

    def released(self, artifact: str, version: str, elapsed: float | None) -> None:
        self._released = version  # printed as the closing when the chain ends: the release is not over before that

    def release_failed(self, message: str, code: int = 1, **extra: Any) -> Any:
        self._commit_quietly()
        return self._plain.release_failed(message, code, **extra)

    # --- questions ----------------------------------------------------------------------------------------------------

    def questions_for(self, connector: str, resuming_job: str | None) -> None:
        resume = [(f"  (resuming job {live.clean(resuming_job)})", "dim")] if resuming_job else []
        self._say([[(live.clean(connector), "bold"), *resume]])

    def question_label(self, connector: str, prompt: str) -> str:
        return "  " + prompt if not self._off else self._plain.question_label(connector, prompt)

    def stored_answer_invalid(self, connector: str, question_id: str, stored: Any, error: str) -> None:
        text = f"  stored {question_id} = {stored!r} is invalid ({error}); asking again"
        self._say([[(live.clean(text), "dim")]])

    def review(self, version: str, sections: Mapping[str, Sequence[ReviewRow]]) -> None:
        lines: list[list[live.Seg]] = [[(f"REVIEW final {live.clean(version)}", "bold"), (": nothing has run yet", "dim")]]
        for name, rows in sections.items():
            lines.append([("  " + live.clean(name), "bold")])
            ordered = [r for r in rows if r.caution] + [r for r in rows if not r.caution]  # risky answers first
            for row in ordered:
                label = live.clean(row.id.replace("_", " "))
                style = "bold+yellow" if row.caution else "dim"
                lines.append([(f"    {label}  {live.clean(row.shown)}", style)])
            if not rows:
                lines.append([("    (no questions)", "dim")])
        self._say(lines)

    # --- chain ----------------------------------------------------------------------------------------------------

    def connector_started(self, name: str, resuming_job: str | None) -> None:
        def go() -> None:
            self._tails[name] = deque(maxlen=TAIL_SHOWN)
            if self._started is None:
                self._started = self._clock()
            self._state.start(name, self._clock())
            if resuming_job:
                self._state.set_detail(name, live.clean(f"resuming job {resuming_job}"))
            self._begin()
            self._block.draw()  # type: ignore[union-attr]

        self._event(go, lambda: self._plain.connector_started(name, resuming_job))

    def connector_line(self, name: str, line: str) -> None:
        def go() -> None:
            text = live.clean(line)
            if not text or not self._state.is_running(name):
                return
            if text.startswith("warning:"):
                self._state.warn(name, text)
                return
            self._state.set_detail(name, text)
            self._tails.setdefault(name, deque(maxlen=TAIL_SHOWN)).append(text)

        self._event(go, lambda: self._plain.connector_line(name, line))

    def connector_progress(self, name: str, snapshot: Mapping[str, Any]) -> None:
        def go() -> None:
            if not self._state.is_running(name):
                return
            text = snapshot.get("text")
            if isinstance(text, str) and live.clean(text):
                self._state.set_detail(name, live.clean(text))  # the snapshot is the detail: latest thing said wins
            stages = snapshot.get("stages")
            if isinstance(stages, list):
                self._state.set_stages(name, [(live.clean(str(s["name"])), s["status"]) for s in stages])

        self._event(go, lambda: None)  # plain never asks for progress, so there is nothing to print instead

    def connector_done(self, name: str, outcome: Outcome) -> None:
        def go() -> None:
            now = self._clock()
            result = outcome.result if isinstance(outcome.result, dict) else {}
            if self._started is None:
                self._started = now
            if result.get("status") == "SKIPPED":
                reason = result.get("reason")
                self._state.finish(name, "skipped", now, live.clean(reason) if isinstance(reason, str) else "")
                return
            detail = None
            url = result.get("url")
            if name == "github-release" and isinstance(url, str) and url.strip():
                detail = live.clean(url)
            self._state.finish(name, "ok", now, detail)
            self._next += [item for item in outcome.next if isinstance(item, dict)]
            if self._block is not None:
                self._block.draw()

        self._event(go, lambda: self._plain.connector_done(name, outcome))

    def connector_skipped(self, name: str, reason: str | None) -> None:
        def go() -> None:
            skips = self._state.skips
            with self._state.lock:
                entry = (name, live.clean(reason or ""))
                for i, (known, _old) in enumerate(skips):  # a re-ask (REVIEW said no) must not repeat the skip
                    if known == name:
                        skips[i] = entry
                        break
                else:
                    skips.append(entry)

        self._event(go, lambda: self._plain.connector_skipped(name, reason))

    def connector_failed(self, name: str, outcome: Outcome, *, tag: str, resume_command: str, dry_run: bool) -> None:
        def go() -> None:
            now = self._clock()
            result = outcome.result if isinstance(outcome.result, dict) else {}
            self._mark_failed_stage(name, result.get("failed_stage"))
            self._state.finish(name, "interrupted" if outcome.status == "interrupted" else "failed", now)
            tail = list(self._tails.get(name, ()))
            self._commit()
            extra: list[list[live.Seg]] = [[("    " + line, "dim")] for line in tail]
            log_file = result.get("log_file")
            if isinstance(log_file, str) and log_file.strip():
                extra.append([(LOG_LINE + live.clean(log_file), "dim")])
            self._write_lines(extra)

        self._event(go, lambda: None)
        self._plain.connector_failed(name, outcome, tag=tag, resume_command=resume_command, dry_run=dry_run)

    def _mark_failed_stage(self, name: str, failed_stage: Any) -> None:
        """The broken stage is red: the one the snapshot already says failed, else the one `failed_stage` names, else
        the one that was running when the connector ended."""
        with self._state.lock:
            stages = self._state.row(name).stages
            if any(s.status == "failed" for s in stages):
                return
            if isinstance(failed_stage, str) and failed_stage.strip():
                wanted = live.clean(failed_stage)
                for stage in stages:
                    if stage.name == wanted:
                        stage.status = "failed"
                        return
                if not stages:
                    stages.append(live.Stage(wanted, "failed"))
                    return
            for stage in reversed(stages):
                if stage.status == "running":
                    stage.status = "failed"
                    return

    def chain_broken(self, name: str, reason: str) -> None:
        self._text(self._plain.chain_broken, name, reason)

    def interrupted(self, message: str) -> None:
        self._commit_quietly()
        self._plain.interrupted(message)

    def chain_finished(self, ok: bool) -> None:
        self._event(self._commit, lambda: None)
        self._plain.chain_finished(ok)
        if ok:
            self._close_ok()

    def _close_ok(self) -> None:
        """The success closing, once: what was done and how long it took, then what to do next."""
        if self._closed or self._off:
            return
        self._closed = True
        took = live.format_elapsed(self._clock() - self._started) if self._started is not None else ""
        done = f"{live.clean(self._released)} released" if self._released else "connectors finished"
        lines: list[list[live.Seg]] = [[], [("✓", "green"), (f" {done}" + (f" in {took}" if took else ""), "bold")]]
        steps = self._next or ([{"text": "release -fv"}] if self._released and RC_VERSION.search(self._released) else [])
        for i, step in enumerate(steps):
            lead = "  next  " if i == 0 else "        "
            lines.append([(lead, "dim"), (live.clean(step.get("text", "")), "")])
            if step.get("command"):
                lines.append([("        " + live.clean(step["command"]), "")])
        self._say(lines)

    # --- terminal ownership -----------------------------------------------------------------------------------------

    @contextmanager
    def paused(self) -> Iterator[None]:
        block = self._block
        paused = False
        if block is not None and not self._off:
            try:
                block.pause()
                paused = True
            except Exception as exc:
                self._fallback(exc)
        try:
            yield
        finally:
            if paused and block is not None:
                try:
                    block.resume()
                except Exception as exc:
                    self._fallback(exc)

    def _commit_quietly(self) -> None:
        try:
            self._commit()
        except BaseException as exc:  # the line must end up clean whatever happened to the block
            self._fallback(exc)

    def close(self) -> None:
        self._commit_quietly()
        try:
            self._out.write("")
            self._out.flush()
        except Exception:
            pass
