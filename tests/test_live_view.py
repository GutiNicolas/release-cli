"""LiveView: the chain states against a fake terminal, and real runs on a pseudo-terminal."""

from __future__ import annotations

import json
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from release_cli import live
from release_cli.connectors import Outcome
from release_cli.live_view import LiveView
from release_cli.view import PlainView, choose
from tests.test_live import FakeStream, Screen

SGR = re.compile(r"\x1b\[[0-9;]*m")


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def make(width: int = 100) -> tuple[LiveView, FakeStream, Clock]:
    out, clock = FakeStream(), Clock()
    # a slow ticker: the tests draw by hand, the thread only has to exist and stop cleanly
    return LiveView(out, clock=clock, sleep=lambda _d: time.sleep(0.05), columns=lambda: width), out, clock


def shown(out: FakeStream) -> list[str]:
    """What the terminal shows at the end, colours removed."""
    return Screen(SGR.sub("", out.getvalue())).visible()


def finish(view: LiveView) -> None:
    """End the block without the closing, which has its own tests."""
    view._event(view._commit, lambda: None)


def ok(**result: Any) -> Outcome:
    return Outcome(status="ok", result=result)


def fail(error: str = "FAILURE", **result: Any) -> Outcome:
    return Outcome(status="failed", error=error, result=result)


def failed(view: LiveView, name: str, outcome: Outcome) -> None:
    view.connector_failed(name, outcome, tag="example-app-1.5.0-rc0", resume_command="release connectors run 1.5.0-rc0 --from x", dry_run=False)


# ---------- the chain states ----------


def test_done_row_is_one_quiet_line_without_its_stages() -> None:
    view, out, clock = make()
    view.connector_started("demo-build", None)
    view.connector_progress("demo-build", {"text": "build #23", "stages": [{"name": "Build", "status": "ok"}, {"name": "Deploy", "status": "running"}]})
    clock.t += 122
    view.connector_done("demo-build", ok())
    finish(view)
    assert shown(out) == ["✓ demo-build  2m02s  build #23"]


def test_running_row_shows_its_detail_its_stages_and_its_own_clock() -> None:
    view, out, clock = make()
    view.connector_started("demo-deploy", None)
    view.connector_progress("demo-deploy", {"text": "deploying", "stages": [{"name": "Build", "status": "ok"}, {"name": "Deploy", "status": "running"}, {"name": "Verify", "status": "pending"}]})
    clock.t += 70
    view._block.draw()
    lines = shown(out)
    assert re.fullmatch(r"[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏] demo-deploy  1m10s  deploying", lines[0])
    assert re.fullmatch(r" +✓ Build  [⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏] Deploy  · Verify", lines[1])
    view.close()
    assert Screen(SGR.sub("", out.getvalue())).cursor_visible


def test_detail_is_the_latest_thing_said_a_snapshot_without_text_keeps_it() -> None:
    view, out, _ = make()
    view.connector_started("demo-deploy", None)
    view.connector_line("demo-deploy", "compiling\n")
    view.connector_progress("demo-deploy", {"text": "build #23"})
    view.connector_progress("demo-deploy", {"stages": [{"name": "Build", "status": "running"}]})
    assert view._state.rows["demo-deploy"].detail == "build #23"
    view.connector_line("demo-deploy", "uploading\x1b[31m red\n")  # an ordinary line after a snapshot wins; control codes go
    assert view._state.rows["demo-deploy"].detail == "uploading red"
    view.close()


def test_skipped_connectors_are_grouped_by_reason_after_the_rows() -> None:
    view, out, _ = make()
    view.connector_skipped("go-build", "no go.mod")
    view.connector_skipped("sign", "no go.mod")
    view.connector_skipped("homebrew-tap", "no go.mod")
    view.connector_skipped("sign", "no go.mod")  # a re-ask after a "no" at the review does not repeat it
    view.connector_skipped("slack", None)
    view.connector_started("demo-build", None)
    view.connector_done("demo-build", ok())
    finish(view)
    lines = shown(out)
    assert lines[0].startswith("✓ demo-build")
    assert lines[1:] == ["– skipped  go-build, sign, homebrew-tap (no go.mod)", "– skipped  slack"]


def test_status_skipped_in_the_result_shows_a_dash_and_joins_the_skips() -> None:
    view, out, _ = make()
    view.connector_started("demo-publish", None)
    view.connector_done("demo-publish", ok(status="SKIPPED", reason="nothing to publish"))
    view.connector_skipped("sign", "nothing to publish")
    finish(view)
    assert shown(out) == ["– skipped  sign, demo-publish (nothing to publish)"]


def test_github_release_done_row_shows_its_url() -> None:
    view, out, _ = make()
    view.connector_started("github-release", None)
    view.connector_line("github-release", "creating release\n")
    view.connector_done("github-release", ok(url="https://example.com/releases/1.5.0"))
    finish(view)
    assert shown(out)[0].endswith("github-release  0s  https://example.com/releases/1.5.0")


def test_failed_row_keeps_stages_marks_the_broken_one_and_prints_the_tail_and_log(capsys: pytest.CaptureFixture[str]) -> None:
    view, out, clock = make()
    view.connector_started("demo-deploy", None)
    view.connector_progress("demo-deploy", {"text": "deploying", "stages": [{"name": "Build", "status": "ok"}, {"name": "Deploy", "status": "pending"}]})
    for i in range(8):
        view.connector_line("demo-deploy", f"step {i}\n")
    clock.t += 5
    failed(view, "demo-deploy", fail("deploy failed", failed_stage="Deploy", log_file="/tmp/demo-deploy.log"))
    lines = shown(out)
    assert lines[0].startswith("✗ demo-deploy  5s")
    assert "✓ Build" in lines[1] and "✗ Deploy" in lines[1]
    assert [ln.strip() for ln in lines[2:7]] == [f"step {i}" for i in range(3, 8)]  # the last five
    assert lines[7].strip() == "log  /tmp/demo-deploy.log"
    raw = out.getvalue()
    assert "\x1b[31m✗ Deploy" in raw or "\x1b[31m Deploy" in raw  # the broken stage is red
    plain = capsys.readouterr().out
    assert plain.count("demo-deploy: failed: deploy failed") == 1  # the explanation text is printed once, below the block
    assert "resume: release connectors run 1.5.0-rc0 --from x" in plain


def test_a_stage_running_when_the_connector_died_is_the_broken_one() -> None:
    view, out, _ = make()
    view.connector_started("demo-deploy", None)
    view.connector_progress("demo-deploy", {"stages": [{"name": "Build", "status": "ok"}, {"name": "Deploy", "status": "running"}]})
    failed(view, "demo-deploy", fail("deploy failed"))
    assert "✗ Deploy" in shown(out)[1]


def test_warning_lines_stay_under_their_row_in_yellow_after_the_connector_ends() -> None:
    view, out, _ = make()
    view.connector_started("demo-build", None)
    view.connector_line("demo-build", "warning: cache is cold\n")
    view.connector_done("demo-build", ok())
    finish(view)
    assert shown(out)[1].strip() == "warning: cache is cold"
    assert "\x1b[33m    warning: cache is cold" in out.getvalue()


def test_no_progress_still_gets_a_running_row_with_its_latest_line_and_a_failed_row_with_its_tail(capsys: pytest.CaptureFixture[str]) -> None:
    view, out, _ = make()
    view.connector_started("demo-build", None)
    view.connector_line("demo-build", "compiling\n")
    view._block.draw()
    assert shown(out)[0].endswith("demo-build  0s  compiling")
    view.connector_line("demo-build", "kaput\n")
    failed(view, "demo-build", fail("run exited 3; stderr tail: kaput"))
    lines = shown(out)
    assert lines[0].startswith("✗ demo-build")
    assert [ln.strip() for ln in lines[1:]] == ["compiling", "kaput"]
    assert "demo-build: failed: run exited 3" in capsys.readouterr().out


def test_an_interrupted_row_has_its_own_glyph_and_the_line_is_left_clean() -> None:
    view, out, _ = make()
    view.connector_started("demo-deploy", None)
    failed(view, "demo-deploy", Outcome(status="interrupted", error="interrupted by Ctrl-C", ctrl_c=True))
    view.interrupted("interrupted. the tag stays.")
    screen = Screen(SGR.sub("", out.getvalue()))
    assert screen.visible()[0].startswith("! demo-deploy")
    assert screen.cursor_visible and screen.col == 0


def test_a_chain_that_ends_mid_row_leaves_no_spinner_and_no_thread() -> None:
    view, out, _ = make()
    view.connector_started("demo-deploy", None)
    view.close()  # an exception elsewhere: close() runs on every exit path
    assert shown(out)[0].startswith("! demo-deploy")
    assert Screen(SGR.sub("", out.getvalue())).cursor_visible
    assert not [t for t in threading.enumerate() if t.name == "release-live"]
    view.close()  # and is safe to call again


def test_text_events_pause_the_block_so_a_line_never_lands_inside_it(capsys: pytest.CaptureFixture[str]) -> None:
    view, out, _ = make()
    view.connector_started("demo-build", None)
    view.alert("something to say")
    assert capsys.readouterr().out == "something to say\n"
    view._block.draw()
    assert shown(out)[0].endswith("demo-build  0s")
    view.close()


# ---------- a render error falls back to plain ----------


def test_fallback_a_render_error_switches_the_rest_of_the_run_to_plain_with_one_notice(capsys: pytest.CaptureFixture[str]) -> None:
    calls = {"n": 0}

    def columns() -> int:
        calls["n"] += 1
        if calls["n"] > 3:
            raise OSError("terminal went away")
        return 100

    out, clock = FakeStream(), Clock()
    view = LiveView(out, clock=clock, sleep=lambda _d: time.sleep(0.05), columns=columns)
    view.connector_started("demo-build", None)
    view.connector_progress("demo-build", {"text": "x"})
    view.connector_done("demo-build", ok())  # the draw in here raises
    view.connector_started("demo-deploy", None)
    view.connector_line("demo-deploy", "uploading\n")
    view.connector_done("demo-deploy", ok())
    finish(view)
    view.close()
    printed = capsys.readouterr()
    assert printed.out.splitlines() == ["running demo-deploy", "demo-deploy: ok"]  # demo-build was drawn, then the view went off
    assert "[demo-deploy] uploading" in printed.err
    assert SGR.sub("", out.getvalue()).count("live view off") == 1
    assert Screen(SGR.sub("", out.getvalue())).cursor_visible
    assert not [t for t in threading.enumerate() if t.name == "release-live"]


def test_fallback_the_ticker_thread_failing_also_ends_in_plain_text(capsys: pytest.CaptureFixture[str]) -> None:
    calls = {"n": 0}

    def columns() -> int:
        calls["n"] += 1
        if calls["n"] > 2:
            raise ValueError("boom")
        return 100

    view = LiveView(FakeStream(), clock=Clock(), sleep=lambda _d: time.sleep(0.01), columns=columns)
    view.connector_started("demo-build", None)
    deadline = time.monotonic() + 3
    while view._block is not None and view._block.error is None and time.monotonic() < deadline:
        time.sleep(0.01)
    view.connector_done("demo-build", ok())
    finish(view)
    view.close()
    assert "demo-build: ok" in capsys.readouterr().out


# ---------- the view is chosen once ----------


def test_choose_returns_a_live_view_only_for_a_terminal_that_allows_it() -> None:
    tty = FakeStream()
    env = {"TERM": "xterm-256color"}
    assert isinstance(choose(stdout=tty, stderr=tty, env=env), LiveView)
    assert isinstance(choose(stdout=tty, stderr=tty, env={**env, "NO_COLOR": "1"}), PlainView)
    assert isinstance(choose(stdout=tty, stderr=tty, env=env, dry_run=True), PlainView)
    assert isinstance(choose(stdout=FakeStream(tty=False), stderr=tty, env=env), PlainView)
    assert isinstance(choose(), PlainView)


# ---------- pty: real runs ----------

pty_run = pytest.importorskip("tests.pty_run")
from tests.test_plain_golden import RC, Step, _hard_timeout, execute, install, run_env, work  # noqa: E402,F401  (fixtures and helpers)


def prepare(work: Path, chain: list[tuple[str, str]], flags: dict[str, dict[str, object]] | None = None) -> None:  # noqa: F811
    install(chain, flags or {})
    _, err, code = execute(Step(RC + ["--skip-connectors"]), work)  # the tag the connectors will run for
    assert code == 0, err[-300:]


def run_requests(work: Path) -> list[dict[str, Any]]:  # noqa: F811
    log = work.parent / "calls.jsonl"
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


def test_pty_smoke_live_block_progress_asked_clean_end_exit_0(work: Path) -> None:  # noqa: F811
    prepare(work, [("demo-build", "progress"), ("demo-deploy", "echo")])
    out, code = pty_run.run_pty(
        [sys.executable, "-m", "release_cli.cli", "connectors", "run", "1.5.0-rc0", "--defaults"], cwd=work, env=_env(work), timeout=60
    )
    raw = out.decode("utf-8")
    assert code == 0, raw[-400:]
    screen = Screen(SGR.sub("", raw))
    rows = screen.visible()
    assert any(ln.startswith("✓ demo-build") and "deploying" in ln for ln in rows), rows
    assert any(ln.startswith("✓ demo-deploy") for ln in rows)
    asked = {r["connector"]: r.get("progress") for r in (c["request"] for c in run_requests(work) if c["action"] == "run")}
    assert asked == {"demo-build": True, "demo-deploy": True}
    assert raw.rfind("\x1b[?25h") > raw.rfind("\x1b[?25l")  # the cursor is shown again once the block ends
    assert screen.cursor_visible
    assert any(ln.startswith("✓ connectors finished in ") for ln in rows)
    assert "  next  promote or cancel the deploy:" in rows and rows[-1].strip() == "release connectors run 1.5.0-rc0 --only demo-deploy"


def test_pty_interrupt_ctrl_c_leaves_a_clean_line_and_the_plain_exit_code(work: Path) -> None:  # noqa: F811
    prepare(work, [("demo-build", "echo"), ("demo-deploy", "slow-run")], {"demo-deploy": {"timeout_seconds": 60}})
    argv = [sys.executable, "-m", "release_cli.cli", "connectors", "run", "1.5.0-rc0", "--defaults"]
    out, code = pty_run.run_pty(argv, cwd=work, env=_env(work), timeout=60, sigint_after=(b"demo-deploy", 1.0))
    raw = out.decode("utf-8")
    plain, plain_code = pty_run.run_pty(argv, cwd=work, env={**_env(work), "NO_COLOR": "1"}, timeout=60, sigint_after=(b"running demo-deploy", 1.0))
    assert code == plain_code == 130, (raw[-300:], plain.decode()[-300:])
    screen = Screen(SGR.sub("", raw))
    assert screen.cursor_visible and raw.rfind("\x1b[?25h") > raw.rfind("\x1b[?25l")
    assert any(ln.startswith("! demo-deploy") for ln in screen.visible())
    assert "interrupted" in screen.visible()[-1]


def _env(root: Path) -> dict[str, str]:
    return run_env(root, {})


# ---------- header, pushed, hooks, questions, review, closing ----------

FIELDS = [
    ("TOOL", "maven"),
    ("CURRENT VERSION", "1.5.0-rc2"),
    ("PROJECT ARTIFACT", "example-service"),
    ("RELEASE VERSION", "1.5.0"),
    ("NEXT SNAPSHOT", "1.5.1-rc0"),
    ("TAGS", "example-service-1.5.0"),
]


def test_header_is_one_line_with_the_details_dim_under_it_and_cut_to_the_width() -> None:
    view, out, _ = make()
    view.header(dry_run=False, fields=FIELDS, hooks=[("before", "mvn test")])
    assert shown(out) == [
        "example-service  1.5.0-rc2 → 1.5.0   maven",
        "  next 1.5.1-rc0 · tags example-service-1.5.0 · hook before: mvn test",
    ]
    narrow, nout, _ = make(width=30)
    narrow.header(dry_run=False, fields=FIELDS, hooks=[])
    assert all(live.display_width(ln) <= 30 for ln in shown(nout)) and shown(nout)[1].endswith("…")


def test_pushed_line_appears_only_when_the_push_is_reported() -> None:
    view, out, _ = make()
    view.header(dry_run=False, fields=FIELDS, hooks=[])
    assert not any("pushed" in ln for ln in shown(out))
    view.pushed("1.5.0", ["example-service-1.5.0"])
    assert "✓ pushed  1.5.0" in shown(out)


def test_questions_have_the_connector_name_once_as_a_heading_with_prompts_indented() -> None:
    view, out, _ = make()
    view.questions_for("demo-deploy", None)
    assert shown(out) == ["demo-deploy"]
    assert view.question_label("demo-deploy", "Where to deploy") == "  Where to deploy"
    view.questions_for("demo-build", "job-9")
    assert shown(out)[1] == "demo-build  (resuming job job-9)"


def test_review_lists_caution_answers_first_in_bold_yellow_and_labels_by_question_id() -> None:
    from release_cli.view import ReviewRow

    view, out, _ = make()
    rows = [ReviewRow("skip_checks", "Skip the checks?", "no"), ReviewRow("target", "Where to deploy", "live", True), ReviewRow("mode", "Mode", "careful")]
    view.review("1.5.0", {"demo-deploy": rows, "demo-notify": []})
    assert shown(out) == [
        "REVIEW final 1.5.0: nothing has run yet",
        "  demo-deploy",
        "    target  live",
        "    skip checks  no",
        "    mode  careful",
        "  demo-notify",
        "    (no questions)",
    ]
    raw = out.getvalue()
    assert "\x1b[1;33m    target  live" in raw and "\x1b[2m    skip checks  no" in raw


def test_review_without_caution_keeps_the_plain_order_and_the_rc_closing_names_the_next_step() -> None:
    from release_cli.view import ReviewRow

    view, out, clock = make()
    view.review("1.5.0", {"demo-deploy": [ReviewRow("b", "B", "1"), ReviewRow("a", "A", "2")]})
    assert shown(out)[2:] == ["    b  1", "    a  2"]
    view2, out2, clock2 = make()
    view2.pushed("1.5.0-rc0", [])
    view2.released("example-service", "1.5.0-rc0", None)
    view2.connector_started("demo-build", None)
    clock2.t += 401
    view2.connector_done("demo-build", ok())
    view2.chain_finished(True)
    assert shown(out2)[-2:] == ["✓ 1.5.0-rc0 released in 6m41s", "  next  release -fv"]


def test_closing_shows_each_connectors_next_and_a_final_with_none_has_no_next_line() -> None:
    view, out, clock = make()
    view.pushed("1.5.0", [])
    view.released("example-service", "1.5.0", None)
    view.connector_started("demo-deploy", None)
    view.connector_done("demo-deploy", Outcome(status="ok", next=[{"text": "promote or cancel:", "command": "release connectors run 1.5.0 --only demo-deploy"}]))
    view.chain_finished(True)
    assert shown(out)[-3:] == ["✓ 1.5.0 released in 0s", "  next  promote or cancel:", "        release connectors run 1.5.0 --only demo-deploy"]
    plain_final, pout, _ = make()
    plain_final.released("example-service", "1.5.0", None)
    plain_final.chain_finished(True)
    assert not any("next" in ln for ln in shown(pout))


def test_closing_failure_says_what_failed_once_with_the_resume_command(capsys: pytest.CaptureFixture[str]) -> None:
    view, out, _ = make()
    view.released("example-service", "1.5.0", None)
    view.connector_started("demo-deploy", None)
    failed(view, "demo-deploy", fail("deploy failed"))
    view.chain_finished(False)
    assert not any("released" in ln for ln in shown(out))  # no success closing after a failure
    text = capsys.readouterr().out
    assert text.count("deploy failed") == 1 and text.count("resume: release connectors run 1.5.0-rc0 --from x") == 1


def test_hook_pauses_the_block_keeps_its_output_and_the_block_comes_back() -> None:
    view, out, _ = make()
    view.connector_started("demo-build", None)
    view.hook_started("echo hi")
    with view.paused():
        assert Screen(SGR.sub("", out.getvalue())).visible()[-1].strip() == "running echo hi"  # the block is gone
        out.write("hook output\n")
    view._block.draw()
    lines = shown(out)
    assert lines[0] == "  running echo hi" and lines[1] == "hook output" and lines[2].endswith("demo-build  0s")
    view.close()


def test_pty_hook_runs_with_its_own_output_and_a_failing_hook_keeps_the_rollback_text_and_exit_code(work: Path) -> None:  # noqa: F811
    from tests.conftest import write_config

    write_config(work, hooks='[[hooks]]\nwhen = "before"\ncmd = "echo hook-says-hi; exit 3"\n')
    install([("demo-build", "echo")], {})
    argv = [sys.executable, "-m", "release_cli.cli", "-rc", "--defaults"]
    out, code = pty_run.run_pty(argv, cwd=work, env=_env(work), timeout=60)
    plain, plain_code = pty_run.run_pty(argv, cwd=work, env={**_env(work), "NO_COLOR": "1"}, timeout=60)
    text, plain_text = SGR.sub("", out.decode()), plain.decode()
    assert code == plain_code and code != 0
    for got in (text, plain_text):
        assert "hook-says-hi" in got
        assert "command failed (3): echo hook-says-hi; exit 3 (rolled back; nothing was pushed to git)" in got
    assert "example-app  1.5.0-rc0" not in plain_text  # the plain header is untouched


def test_pty_final_with_caution_and_next_reviews_risky_first_confirms_with_y_and_prints_next(work: Path) -> None:  # noqa: F811
    prepare(work, [("demo-deploy", "caution")])
    out, code = pty_run.run_pty([sys.executable, "-m", "release_cli.cli", "-fv"], cwd=work, env=_env(work), stdin=b"\n\ny\n", timeout=60)
    raw = out.decode("utf-8")
    assert code == 0, raw[-500:]
    lines = Screen(SGR.sub("", raw)).visible()
    # the answers were typed ahead, so the prompts' lines have no echoed newline: the review follows the last prompt
    review = next(i for i, ln in enumerate(lines) if ln.endswith("REVIEW final 1.5.0: nothing has run yet"))
    assert [ln.strip() for ln in lines[review + 1 : review + 4]] == ["demo-deploy", "target  live", "mode  careful"]
    assert any(ln.startswith("✓ 1.5.0 released in ") for ln in lines)
    assert any(ln.startswith("  next  promote or cancel the deploy:") for ln in lines)
    assert lines[-1].strip().endswith("--only demo-deploy")


# ---------- review findings ----------


def test_a_release_with_no_connectors_still_ends_with_the_released_closing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from release_cli import commands
    from release_cli.config import load
    from tests.conftest import write_config

    (tmp_path / "pom.xml").write_text((Path(__file__).parent / "fixtures" / "example-app.pom.xml").read_text(encoding="utf-8"), encoding="utf-8")
    write_config(tmp_path)
    monkeypatch.chdir(tmp_path)
    cfg = load(tmp_path)
    assert cfg is not None
    view, out, _ = make()
    view.released("example-service", "1.5.0-rc0", None)
    assert commands.post_push(tmp_path, cfg, "1.5.0-rc0", "abc123", defaults=True, dry_run=False, view=view)
    assert any(ln.startswith("✓ 1.5.0-rc0 released") for ln in shown(out))



def test_a_connector_that_only_spoke_during_questions_leaves_no_ghost_row() -> None:
    view, out, _ = make()
    view.connector_line("example-service", "checking auth\n")  # stderr while asking questions, before it ran
    view.connector_skipped("example-service", "not applicable")
    view.connector_started("demo-build", None)
    view.connector_done("demo-build", ok())
    finish(view)
    lines = shown(out)
    assert not any("checking auth" in ln or ln.startswith("·") for ln in lines)
    assert lines[0].startswith("✓ demo-build")
    assert lines[1:] == ["– skipped  example-service (not applicable)"]
