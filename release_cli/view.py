"""The one place the release flow talks to the console.

`release -rc`, `release -fv` and `release connectors run` print through a `View`, chosen once per run by `choose`.
`PlainView` prints today's text and delegates to `ui.py`, so `--json` and `--quiet` keep working as they do. A live
view can later implement the same methods without the release logic changing.

`connector_line` is called from the thread that reads a connector's stderr, so a view must make it thread-safe.
"""

from __future__ import annotations

import sys
from collections.abc import Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ContextManager, NoReturn, Protocol, TextIO

from release_cli import live, ui

if TYPE_CHECKING:
    from release_cli.connectors import Outcome


@dataclass(frozen=True)
class ReviewRow:
    """One answer in the final's review. `caution` is True when the connector's question marks this answer risky."""

    id: str
    prompt: str
    shown: str
    caution: bool = False


class View(Protocol):
    # True when the view shows connector progress live: the `run` request then asks for `@@release` snapshots
    live: bool

    # text with no event of its own (--quiet and --json apply as in ui.py)
    def info(self, msg: str) -> None: ...
    def alert(self, msg: str) -> None: ...
    def warn(self, msg: str) -> None: ...
    def result(self, msg: str) -> None: ...
    def stderr_line(self, msg: str) -> None: ...

    # release
    def header(self, *, dry_run: bool, fields: Sequence[tuple[str, str]], hooks: Sequence[tuple[str, str]]) -> None: ...
    def hook_started(self, name: str) -> None: ...
    def hook_finished(self, name: str, ok: bool) -> None: ...
    def pushed(self, version: str, tags: Sequence[str]) -> None: ...
    def released(self, artifact: str, version: str, elapsed: float | None) -> None: ...
    def release_failed(self, message: str, code: int = 1, **extra: Any) -> NoReturn: ...

    # questions
    def questions_for(self, connector: str, resuming_job: str | None) -> None: ...
    def question_label(self, connector: str, prompt: str) -> str: ...
    def stored_answer_invalid(self, connector: str, question_id: str, stored: Any, error: str) -> None: ...
    def review(self, version: str, sections: Mapping[str, Sequence[ReviewRow]]) -> None: ...

    # chain
    def connector_started(self, name: str, resuming_job: str | None) -> None: ...
    def connector_line(self, name: str, line: str) -> None: ...
    def connector_progress(self, name: str, snapshot: Mapping[str, Any]) -> None: ...
    def connector_done(self, name: str, outcome: Outcome) -> None: ...
    def connector_skipped(self, name: str, reason: str | None) -> None: ...
    def connector_failed(self, name: str, outcome: Outcome, *, tag: str, resume_command: str, dry_run: bool) -> None: ...
    def chain_broken(self, name: str, reason: str) -> None: ...
    def interrupted(self, message: str) -> None: ...
    def chain_finished(self, ok: bool) -> None: ...

    # terminal ownership
    def paused(self) -> ContextManager[None]: ...
    def close(self) -> None: ...


class PlainView:
    """Prints exactly what the CLI printed before the seam existed."""

    live = False

    def info(self, msg: str) -> None:
        ui.info(msg)

    def alert(self, msg: str) -> None:
        ui.alert(msg)

    def warn(self, msg: str) -> None:
        ui.warn(msg)

    def result(self, msg: str) -> None:
        ui.result(msg)

    def stderr_line(self, msg: str) -> None:
        print(msg, file=sys.stderr)

    # release

    def header(self, *, dry_run: bool, fields: Sequence[tuple[str, str]], hooks: Sequence[tuple[str, str]]) -> None:
        ui.info(ui._paint(ui.GREEN, "DRY-RUN STARTING RELEASE" if dry_run else "STARTING RELEASE"))
        for label, value in fields:
            ui.info(f"{label}: {value}")
        if hooks:
            for when, cmd in hooks:
                ui.info(f"HOOK {when}: {cmd}")
        else:
            ui.info("HOOKS: none")

    def hook_started(self, name: str) -> None:
        ui.info(f"running [{name}]")

    def hook_finished(self, name: str, ok: bool) -> None:
        pass

    def pushed(self, version: str, tags: Sequence[str]) -> None:
        pass

    def released(self, artifact: str, version: str, elapsed: float | None) -> None:
        ui.result(ui._paint(ui.GREEN, "RELEASE") + f" {artifact}-{version} " + ui._paint(ui.GREEN, "FINISHED!"))

    def release_failed(self, message: str, code: int = 1, **extra: Any) -> NoReturn:
        ui.fail(message, code, **extra)

    # questions

    def questions_for(self, connector: str, resuming_job: str | None) -> None:
        ui.info(f"CONNECTOR {connector}" + (f" (resuming job {resuming_job})" if resuming_job else ""))

    def question_label(self, connector: str, prompt: str) -> str:
        return f"[{connector}] {prompt}"

    def stored_answer_invalid(self, connector: str, question_id: str, stored: Any, error: str) -> None:
        print(f"  stored {connector}.{question_id} = {stored!r} is invalid ({error}); asking again")

    def review(self, version: str, sections: Mapping[str, Sequence[ReviewRow]]) -> None:
        ui.info(f"REVIEW final {version}: nothing has run yet")
        for name, rows in sections.items():
            ui.info(f"  {name}")
            for row in rows:
                ui.info(f"    {row.prompt}: {row.shown}")
            if not rows:
                ui.info("    (no questions)")

    # chain

    def connector_started(self, name: str, resuming_job: str | None) -> None:
        ui.info(f"running {name}" + (f" (resuming job {resuming_job})" if resuming_job else ""))

    def connector_line(self, name: str, line: str) -> None:
        sys.stderr.write(f"[{name}] {line}" if line.endswith("\n") else f"[{name}] {line}\n")
        sys.stderr.flush()

    def connector_progress(self, name: str, snapshot: Mapping[str, Any]) -> None:
        pass  # only asked for by a live view, so plain output never sees one

    def connector_done(self, name: str, outcome: Outcome) -> None:
        ui.info(f"{name}: ok")

    def connector_skipped(self, name: str, reason: str | None) -> None:
        why = f": {reason}" if reason else " (the connector gave no reason)"
        ui.info(f"skipping {name}: does not apply to this project{why}")

    def connector_failed(self, name: str, outcome: Outcome, *, tag: str, resume_command: str, dry_run: bool) -> None:
        ui.alert(f"{name}: {outcome.status}: {outcome.error or 'no reason given'}")
        if outcome.job_id:
            ui.alert(f"  job_id: {outcome.job_id}")
        if dry_run:
            ui.alert("  dry-run: nothing was tagged, pushed or published")
        else:
            ui.alert(f"  the tag {tag} stays pushed. resume: {resume_command}")
            ui.alert(f"  details: release connectors status {tag} --json")

    def chain_broken(self, name: str, reason: str) -> None:
        ui.info(f"  {reason}: chain stopped after {name}")

    def interrupted(self, message: str) -> None:
        ui.info(message)

    def chain_finished(self, ok: bool) -> None:
        pass

    # terminal ownership

    def paused(self) -> ContextManager[None]:
        return nullcontext()

    def close(self) -> None:
        pass


def choose(
    *,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    env: Mapping[str, str] | None = None,
    as_json: bool = False,
    quiet: bool = False,
    dry_run: bool = False,
) -> View:
    """The view for this run, called once: `LiveView` when `live.live_allowed` says so, else `PlainView`."""
    if stdout is not None and stderr is not None and live.live_allowed(
        stdout=stdout, stderr=stderr, env=env if env is not None else {}, as_json=as_json, quiet=quiet, dry_run=dry_run
    ):
        from release_cli.live_view import LiveView  # imported here: live_view imports PlainView from this module

        return LiveView(stdout)
    return PlainView()
