"""Protocol 1 against real subprocesses: tests/fixtures/fake_connector.py run with sys.executable."""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path
from typing import Any

import pytest

from release_cli import commands, connectors
from release_cli.cli import main
from release_cli.config import load
from release_cli.view import PlainView
from tests.conftest import write_config

FAKE = str(Path(__file__).parent / "fixtures" / "fake_connector.py")
POM = Path(__file__).parent / "fixtures" / "example-app.pom.xml"


def install_fakes(*specs: tuple[str, str], **flags: dict[str, Any]) -> None:
    """specs: (name, behavior). flags: name -> extra entry keys (break_on_error, enabled, ...)."""
    connectors.save_global(
        {
            "order": [name for name, _ in specs],
            "connectors": {
                name: {"command": [sys.executable, FAKE, behavior], "enabled": True, "break_on_error": True, **flags.get(name.replace("-", "_"), {})}
                for name, behavior in specs
            },
        }
    )


@pytest.fixture()
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "pom.xml").write_text(POM.read_text(encoding="utf-8"), encoding="utf-8")
    write_config(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "calls.jsonl"))
    return tmp_path


def calls(project: Path) -> list[dict[str, Any]]:
    path = project / "calls.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.is_file() else []


def run(
    project: Path,
    answers: list[str] | None = None,
    *,
    defaults: bool = False,
    dry_run: bool = False,
    version: str = "1.5.0-rc0",
    start: str | None = None,
) -> tuple[bool, dict[str, Any]]:
    cfg = load(project)
    assert cfg is not None
    replies = iter(answers or [])
    ok = commands.post_push(project, cfg, version, "abc123", defaults=defaults, dry_run=dry_run, start=start, ask=lambda _p: next(replies))
    state = connectors.load_state(project.name, version) or {}
    return ok, state.get("connectors", {})


def run_requests(project: Path, name: str | None = None) -> list[dict[str, Any]]:
    return [c["request"] for c in calls(project) if c["action"] == "run" and (name is None or c["request"]["connector"] == name)]


def test_bool_choice_text_answers_and_text_persisted(project: Path) -> None:
    install_fakes(("a", "types"))
    ok, state = run(project, ["y", "dev", "DEMO"])
    assert ok and state["a"]["status"] == "ok"
    assert state["a"]["result"]["answers"] == {"go": True, "env": "dev", "key": "DEMO"}
    assert load(project).connectors["a"] == {"key": "DEMO"}
    ok, state = run(project, ["", ""])
    assert state["a"]["result"]["answers"] == {"go": False, "env": "qa", "key": "DEMO"}
    assert run_requests(project)[-1]["config"] == {"key": "DEMO"}


def test_defaults_takes_each_default_and_never_invents_text(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    install_fakes(("a", "types"))
    ok, state = run(project, defaults=True)
    assert not ok
    assert state["a"]["status"] == "failed"
    assert "release edit config set a key <value>" in state["a"]["error"]
    assert run_requests(project) == []
    commands.edit(project, ["config", "set", "a", "key", "DEMO"])
    ok, state = run(project, defaults=True)
    assert ok and state["a"]["result"]["answers"] == {"go": False, "env": "qa", "key": "DEMO"}


@pytest.mark.parametrize(
    ("behavior", "reason"),
    [
        ("broken-json", "not valid JSON"),
        ("bad-protocol", "protocol must be 1, got 2"),
        ("missing-fields", "result must be an object"),
        ("exit-nonzero", "run exited 3; stderr tail: kaput"),
        ("questions-exit", "questions exited 4"),
    ],
)
def test_invalid_responses_fail_with_reason(project: Path, behavior: str, reason: str, capsys: pytest.CaptureFixture[str]) -> None:
    install_fakes(("a", behavior))
    ok, state = run(project)
    assert not ok
    assert state["a"]["status"] == "failed"
    assert reason in state["a"]["error"]
    if behavior in ("exit-nonzero", "questions-exit"):
        assert "[a] " in capsys.readouterr().err


def test_questions_timeout(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(connectors, "QUESTIONS_TIMEOUT", 0.5)
    install_fakes(("a", "slow-questions"))
    ok, state = run(project)
    assert not ok and "questions timed out" in state["a"]["error"]


def test_run_timeout_is_interrupted_with_job_id(project: Path) -> None:
    install_fakes(("a", "slow-run"))
    ok, state = run(project)
    assert not ok
    assert state["a"]["status"] == "interrupted"
    assert state["a"]["job_id"] == "job-slow"


def test_global_order_with_project_override(project: Path) -> None:
    install_fakes(("a", "echo"), ("b", "echo"), ("c", "echo"))
    run(project)
    assert [r["connector"] for r in run_requests(project)] == ["a", "b", "c"]
    commands.edit(project, ["connector", "move", "c", "1", "--project"])
    commands.edit(project, ["connector", "set", "b", "enabled", "n", "--project"])
    (project / "calls.jsonl").unlink()
    run(project)
    assert [r["connector"] for r in run_requests(project)] == ["c", "a"]
    assert load(project).connectors["order"] == ["c", "a", "b"]
    g = connectors.load_global()
    assert g["order"] == ["a", "b", "c"] and g["connectors"]["b"]["enabled"] is True


def test_every_connector_is_asked_before_any_run(project: Path) -> None:
    install_fakes(("build", "types"), ("deploy", "ok"), ("review", "echo"))
    ok, state = run(project, ["y", "dev", "DEMO", "y"])
    assert ok
    actions = [(c["request"]["connector"], c["action"]) for c in calls(project)]
    assert actions == [
        ("build", "questions"),
        ("deploy", "questions"),
        ("review", "questions"),
        ("build", "run"),
        ("deploy", "run"),
        ("review", "run"),
    ]
    asked = calls(project)
    deploy_questions = next(c for c in asked if c["action"] == "questions" and c["request"]["connector"] == "deploy")
    assert deploy_questions["request"]["prior"] == {}
    assert run_requests(project, "deploy")[0]["prior"]["build"]["status"] == "ok"
    assert state["review"]["status"] == "ok"
    assert state["deploy"]["result"]["answers"] == {"go": True}


def test_run_failure_does_not_run_the_rest_after_they_were_asked(project: Path) -> None:
    install_fakes(("build", "fail"), ("deploy", "echo"))
    ok, state = run(project)
    assert not ok and "deploy" not in state
    actions = [(c["request"]["connector"], c["action"]) for c in calls(project)]
    assert actions == [("build", "questions"), ("deploy", "questions"), ("build", "run")]


def test_break_on_error_true_stops_chain(project: Path) -> None:
    install_fakes(("build", "fail"), ("deploy", "echo"))
    ok, state = run(project)
    assert not ok
    assert "deploy" not in state
    assert [r["connector"] for r in run_requests(project)] == ["build"]


def test_break_on_error_false_continues_and_prior_carries_failure(project: Path) -> None:
    install_fakes(("build", "fail"), ("deploy", "echo"), build={"break_on_error": False})
    ok, state = run(project)
    assert not ok
    assert state["deploy"]["status"] == "ok"
    prior = run_requests(project, "deploy")[0]["prior"]
    assert prior["build"]["status"] == "failed"
    assert prior["build"]["result"] == {"status": "FAILURE"}


def test_prior_passes_result_from_one_to_the_next(project: Path) -> None:
    install_fakes(("a", "echo"), ("b", "echo"))
    run(project)
    b = run_requests(project, "b")[0]
    assert b["prior"]["a"]["status"] == "ok"
    assert b["prior"]["a"]["result"]["by"] == "a"
    for key in ("repo", "artifact", "release_version", "tags", "sha", "mode", "dry_run", "answers"):
        assert key in b
    assert b["tags"] == ["1.5.0-rc0", "example-app-1.5.0-rc0"] and b["mode"] == "rc"


def test_not_applies_skips_run(project: Path) -> None:
    install_fakes(("a", "not-applies"), ("b", "echo"))
    ok, state = run(project)
    assert ok and "a" not in state
    assert [r["connector"] for r in run_requests(project)] == ["b"]


def test_not_for_this_repo_prints_the_connector_reason(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    install_fakes(("a", "not-for-repo"), ("b", "not-applies"))
    ok, state = run(project)
    assert ok and state == {}
    out = capsys.readouterr().out
    assert "skipping a: does not apply to this project: no Dockerfile; not a Platform service" in out
    assert "skipping b: does not apply to this project (the connector gave no reason)" in out


def test_blocked_prerequisite_fails_with_the_connector_reason(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    install_fakes(("platform-deploy", "blocked"), ("cursor-review", "echo"))
    ok, state = run(project)
    assert not ok
    entry = state["platform-deploy"]
    assert entry["status"] == "failed"
    assert entry["error"] == "blocked: platform-build did not reach SUCCESS (FAILURE: tests failed); deploy needs a SUCCESS build"
    assert "cursor-review" not in state
    assert "does not apply" not in capsys.readouterr().out


@pytest.mark.parametrize(
    ("resp", "reason"),
    [
        ({"protocol": 1, "applies": True, "blocked": True, "questions": []}, "blocked needs applies false"),
        ({"protocol": 1, "applies": False, "blocked": "yes", "questions": []}, "blocked must be"),
        ({"protocol": 1, "applies": False, "reason": 3, "questions": []}, "reason must be"),
    ],
)
def test_blocked_and_reason_are_validated(resp: dict[str, Any], reason: str) -> None:
    with pytest.raises(connectors.ProtocolError, match=reason):
        connectors.parse_questions(resp)


def test_dry_run_shows_questions_and_never_calls_run(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    install_fakes(("a", "types"), ("b", "echo"))
    ok, state = run(project, dry_run=True)
    assert ok and state == {}
    assert all(c["action"] == "questions" and c["request"]["dry_run"] for c in calls(project))
    out = capsys.readouterr().out
    assert "? Project key" in out and "run not called" in out
    assert "a" not in load(project).connectors


def test_release_dry_run_lists_connector_questions(project: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.test_cli import _clean_repo

    _clean_repo(monkeypatch)
    install_fakes(("a", "ok"))
    main(["-rc", "--dry-run"])
    assert "? Go? (y/n) [y]" in capsys.readouterr().out
    assert run_requests(project) == []
    main(["-rc", "--dry-run", "--skip-connectors"])
    assert "CONNECTOR a" not in capsys.readouterr().out


def test_dry_run_never_saves_connector_state(project: Path) -> None:
    install_fakes(("a", "questions-exit"))
    ok, state = run(project, dry_run=True)
    assert not ok
    assert state == {}


def test_dry_run_runs_safe_connectors_into_out_dir_and_chains_prior(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    install_fakes(("build", "safe"), ("sign", "safe"), ("publish", "types"))
    report: dict[str, Any] = {}
    cfg = load(project)
    assert cfg is not None
    ok = commands.post_push(project, cfg, "1.5.0-rc0", "abc123", defaults=True, dry_run=True, report=report)
    assert ok and connectors.load_state(project.name, "1.5.0-rc0") is None
    out_dir = Path(report["dir"])
    assert out_dir == connectors.dry_run_dir({"repo": project.name, "release_version": "1.5.0-rc0"})
    runs = run_requests(project)
    assert [r["connector"] for r in runs] == ["build", "sign"], "the unsafe connector only asks"
    assert all(r["dry_run"] and r["out_dir"] == str(out_dir) for r in runs)
    assert (out_dir / "build.txt").read_text(encoding="utf-8") == ""
    assert (out_dir / "sign.txt").read_text(encoding="utf-8") == "build"
    assert report["connectors"]["sign"]["result"]["prior"] == ["build"]
    assert "publish" not in report["connectors"]
    assert "run not called" in capsys.readouterr().out


def test_dry_run_starts_from_an_empty_folder(project: Path) -> None:
    install_fakes(("build", "safe"))
    cfg = load(project)
    assert cfg is not None
    out_dir = connectors.dry_run_dir({"repo": project.name, "release_version": "1.5.0-rc0"})
    out_dir.mkdir(parents=True)
    (out_dir / "stale.tgz").write_text("old", encoding="utf-8")
    commands.post_push(project, cfg, "1.5.0-rc0", "abc123", defaults=True, dry_run=True, report={})
    assert sorted(p.name for p in out_dir.iterdir()) == ["build.txt"]


def test_dry_run_safe_failure_is_reported_and_stops_the_chain(project: Path) -> None:
    install_fakes(("build", "safe-fail"), ("sign", "safe"))
    cfg = load(project)
    assert cfg is not None
    report: dict[str, Any] = {}
    ok = commands.post_push(project, cfg, "1.5.0-rc0", "abc123", defaults=True, dry_run=True, report=report)
    assert not ok
    assert report["connectors"]["build"]["status"] == "failed"
    assert [r["connector"] for r in run_requests(project)] == ["build"]


def test_dry_run_does_not_persist_answers_to_project_config(project: Path) -> None:
    install_fakes(("build", "safe-int"))
    cfg = load(project)
    assert cfg is not None
    assert commands.post_push(project, cfg, "1.5.0-rc0", "abc123", defaults=True, dry_run=True, report={})
    assert run_requests(project)[0]["answers"] == {"retries": 3}
    assert "build" not in load(project).connectors


def test_dry_run_flag_must_be_safe() -> None:
    with pytest.raises(connectors.ProtocolError, match="dry_run must be"):
        connectors.parse_questions({"protocol": 1, "dry_run": "yes", "questions": []})
    assert connectors.parse_questions({"protocol": 1, "dry_run": "safe", "questions": []}).dry_run_safe
    assert not connectors.parse_questions({"protocol": 1, "questions": []}).dry_run_safe


def test_int_answer_set_with_edit_is_accepted_under_defaults(project: Path) -> None:
    install_fakes(("a", "int"))
    commands.edit(project, ["config", "set", "a", "retries", "3"])
    ok, state = run(project, defaults=True)
    assert ok, state
    assert state["a"]["result"]["answers"] == {"retries": 3}


def test_connector_that_cannot_start_is_recorded_failed(project: Path) -> None:
    connectors.save_global({"order": ["a"], "connectors": {"a": {"command": [str(project / "missing-python")], "enabled": True}}})
    ok, state = run(project)
    assert not ok
    assert state["a"]["status"] == "failed" and "missing-python" in state["a"]["error"]


def test_closed_stdin_after_the_push_records_a_resumable_failure(project: Path) -> None:
    install_fakes(("a", "ok"))
    cfg = load(project)

    def closed(_prompt: str) -> str:
        raise EOFError

    ok = commands.post_push(project, cfg, "1.5.0-rc0", "abc123", defaults=False, dry_run=False, ask=closed)
    state = connectors.load_state(project.name, "1.5.0-rc0")["connectors"]
    assert not ok
    assert state["a"]["status"] == "failed" and "stdin closed" in state["a"]["error"]


def test_builtin_github_release_runs_in_the_chain_and_skips_non_github(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    commands.connector_add("github-release", defaults=True)
    ok, state = run(project)
    assert ok and state == {}
    assert "skipping github-release: does not apply to this project: the remote is not on github.com" in capsys.readouterr().out


def test_multi_answer_reaches_run_as_a_list_and_dry_run_lists_options(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    install_fakes(("a", "multi"))
    run(project, dry_run=True)
    out = capsys.readouterr().out
    assert "ABC-1 (ABC-1 Fix login)" in out and "ABC-3" in out and "[default: ABC-1, ABC-2]" in out
    ok, _ = run(project, ["+XYZ-7 -ABC-2", ""])
    assert ok
    assert run_requests(project, "a")[0]["answers"] == {"issues": ["ABC-1", "XYZ-7"]}


def test_multi_defaults_and_closed_stdin(project: Path) -> None:
    install_fakes(("a", "multi"))
    ok, _ = run(project, defaults=True)
    assert ok and run_requests(project, "a")[0]["answers"] == {"issues": ["ABC-1", "ABC-2"]}

    def closed(_prompt: str) -> str:
        raise EOFError

    cfg = load(project)
    assert not commands.post_push(project, cfg, "1.5.0-rc0", "abc123", defaults=False, dry_run=False, ask=closed)
    state = connectors.load_state(project.name, "1.5.0-rc0")["connectors"]
    assert state["a"]["status"] == "failed" and "stdin closed" in state["a"]["error"]


def test_final_refuses_a_chain_where_jira_comes_after_the_deploy(project: Path) -> None:
    # A project `order` that leaves jira out puts it after the deploy; the platform would get a prd deploy first.
    install_fakes(("platform-deploy", "echo"), ("jira", "echo"))
    cfg = load(project)
    assert cfg is not None
    ok = commands.post_push(project, cfg, "1.5.0", "abc123", defaults=True, dry_run=False, ask=lambda _p: "")
    assert not ok and calls(project) == []
    rc = commands.post_push(project, cfg, "1.5.0-rc0", "abc123", defaults=True, dry_run=False, ask=lambda _p: "")
    assert rc and [c["request"]["connector"] for c in calls(project) if c["action"] == "run"] == ["platform-deploy", "jira"]


def test_final_runs_only_after_an_explicit_yes_and_enter_asks_again(project: Path) -> None:
    # A final's connectors offer production defaults (prd); Enter out of an RC habit must not take them.
    install_fakes(("a", "types"))
    cfg = load(project)
    assert cfg is not None
    prompts: list[str] = []
    replies = iter(["y", "", "DEMO", "", "y", "dev", "y"])

    def ask(prompt: str) -> str:
        prompts.append(prompt)
        return next(replies)

    assert commands.post_push(project, cfg, "1.5.0", "abc123", defaults=False, dry_run=False, ask=ask)
    assert [r["answers"] for r in run_requests(project)] == [{"go": True, "env": "dev", "key": "DEMO"}]
    assert sum("Run these connectors for final 1.5.0?" in p for p in prompts) == 2


def test_final_with_closed_stdin_at_the_review_runs_nothing(project: Path) -> None:
    install_fakes(("a", "echo"))
    cfg = load(project)
    assert cfg is not None

    def closed(_prompt: str) -> str:
        raise EOFError

    with pytest.raises(connectors.MissingAnswer, match="release connectors run 1.5.0"):
        commands.post_push(project, cfg, "1.5.0", "abc123", defaults=False, dry_run=False, ask=closed)
    assert run_requests(project) == []


def test_interrupt_hint_points_to_run_when_nothing_ran(project: Path) -> None:
    # Ctrl-C during the questions saves no run; `connectors status` would only say "no connector runs saved".
    assert commands.interrupted_hint(project, "1.5.0") == "no connector ran yet; run them: release connectors run 1.5.0"
    install_fakes(("a", "echo"))
    run(project)
    assert commands.interrupted_hint(project, "1.5.0-rc0") == "see: release connectors status 1.5.0-rc0"


def mode_of(path: str) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


def test_run_dir_is_a_private_folder_given_only_to_a_real_run(project: Path) -> None:
    install_fakes(("a", "safe"))
    folder = connectors.run_dir_path(project.name, "1.5.0-rc0")
    run(project, dry_run=True)
    assert not folder.exists()
    assert [c["request"]["run_dir"] for c in calls(project)] == [None, None]
    folder.mkdir(parents=True)
    folder.chmod(0o755)
    run(project)
    assert [c["request"]["run_dir"] for c in calls(project)[2:]] == [None, str(folder)]
    assert folder.is_absolute() and mode_of(str(folder)) == 0o700


@pytest.mark.parametrize("repo", ["..", ".", "", "a/b", "a\\b"])
def test_run_dir_refuses_a_repo_name_that_leaves_the_runs_folder(repo: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(ValueError):
        connectors.run_dir_path(repo, "1.5.0-rc0")
    assert connectors._make_run_dir(repo, "1.5.0-rc0", print) is None
    assert "cannot create" in capsys.readouterr().out


def test_run_dir_unwritable_warns_and_the_connector_still_runs(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    install_fakes(("a", "echo"))
    folder = connectors.run_dir_path(project.name, "1.5.0-rc0")
    folder.parent.mkdir(parents=True)
    folder.write_text("a file where the folder goes", encoding="utf-8")
    ok, state = run(project)
    assert ok and state["a"]["status"] == "ok"
    assert run_requests(project)[0]["run_dir"] is None
    assert f"cannot create {folder}" in capsys.readouterr().out


@pytest.mark.parametrize("behavior", ["fail", "interrupt"])
def test_details_line_follows_the_resume_hint_except_on_a_dry_run(project: Path, capsys: pytest.CaptureFixture[str], behavior: str) -> None:
    install_fakes(("a", behavior))
    run(project)
    lines = capsys.readouterr().out.splitlines()
    resume = next(i for i, line in enumerate(lines) if "resume: release connectors run" in line)
    assert lines[resume + 1].strip() == "details: release connectors status 1.5.0-rc0 --json"
    install_fakes(("a", "safe-fail"))
    run(project, dry_run=True)
    out = capsys.readouterr().out
    assert "a: failed" in out and "details:" not in out


RC_JIRA = {"config": {"rc_status": "In Test"}}


def ran(project: Path) -> list[str]:
    return [r["connector"] for r in run_requests(project)]


@pytest.mark.parametrize("deploy, extra", [("platform-deploy", {}), ("ship", {"deploy_connector": "ship"})])
def test_rc_order_runs_jira_after_its_deploy(project: Path, capsys: pytest.CaptureFixture[str], deploy: str, extra: dict[str, str]) -> None:
    jira = {"config": {**RC_JIRA["config"], **extra}}
    install_fakes(("jira", "echo"), ("build", "echo"), (deploy, "echo"), ("notify", "echo"), jira=jira)
    ok, _ = run(project)
    order = ["build", deploy, "jira", "notify"]
    assert ok and ran(project) == order
    assert run_requests(project, "jira")[0]["prior"][deploy]["result"]["by"] == deploy
    assert capsys.readouterr().out.count(f"jira runs after {deploy}") == 1

    (project / "calls.jsonl").unlink()
    run(project, dry_run=True)
    assert [c["request"]["connector"] for c in calls(project)] == order


def test_rc_resume_from_jira_has_the_saved_deploy_and_from_the_deploy_runs_jira(project: Path) -> None:
    install_fakes(("jira", "echo"), ("platform-deploy", "echo"), jira=RC_JIRA)
    run(project)
    (project / "calls.jsonl").unlink()
    run(project, start="jira")
    assert ran(project) == ["jira"]
    assert run_requests(project)[0]["prior"]["platform-deploy"]["result"]["by"] == "platform-deploy"
    (project / "calls.jsonl").unlink()
    run(project, start="platform-deploy")
    assert ran(project) == ["platform-deploy", "jira"]


@pytest.mark.parametrize(
    "names, flags",
    [
        (["jira", "platform-deploy"], {"jira": {"config": {}}}),
        (["jira", "platform-deploy"], {"jira": RC_JIRA, "platform_deploy": {"enabled": False}}),
        (["jira", "notify"], {"jira": RC_JIRA}),
        (["jira", "platform-deploy"], {"jira": {"config": {**RC_JIRA["config"], "deploy_connector": ""}}}),
        (["platform-deploy", "notify", "jira"], {"jira": RC_JIRA}),
    ],
    ids=["no-rc_status", "deploy-disabled", "deploy-absent", "no-deploy_connector", "jira-already-after"],
)
def test_rc_unchanged_order(project: Path, capsys: pytest.CaptureFixture[str], names: list[str], flags: dict[str, Any]) -> None:
    install_fakes(*((name, "echo") for name in names), **flags)
    ok, _ = run(project)
    enabled = [n for n in names if flags.get(n.replace("-", "_"), {}).get("enabled", True)]
    assert ok and ran(project) == enabled
    assert "jira runs after" not in capsys.readouterr().out


def test_rc_deploy_failed_stops_the_chain_before_jira(project: Path) -> None:
    install_fakes(("jira", "echo"), ("platform-deploy", "fail"), jira=RC_JIRA)
    ok, state = run(project)
    assert not ok and "jira" not in state
    assert ran(project) == ["platform-deploy"]


def test_final_with_rc_status_keeps_jira_before_the_deploy(project: Path) -> None:
    install_fakes(("jira", "echo"), ("platform-deploy", "echo"), jira=RC_JIRA)
    ok, _ = run(project, defaults=True, version="1.5.0")
    assert ok and ran(project) == ["jira", "platform-deploy"]


# ---------- optional protocol additions: progress, caution, next ----------


class LiveStub(PlainView):
    """A view that says it is live and records what the chain tells it, without drawing anything."""

    live = True

    def __init__(self) -> None:
        self.events: list[tuple[str, str, Any]] = []

    def connector_line(self, name: str, line: str) -> None:
        self.events.append(("line", name, line.rstrip("\n")))

    def connector_progress(self, name: str, snapshot: Any) -> None:
        self.events.append(("progress", name, dict(snapshot)))

    def connector_done(self, name: str, outcome: connectors.Outcome) -> None:
        self.events.append(("done", name, outcome))


def run_with(project: Path, view: Any, **kw: Any) -> bool:
    cfg = load(project)
    assert cfg is not None
    return commands.post_push(project, cfg, "1.5.0-rc0", "abc123", defaults=True, dry_run=False, start=None, ask=lambda _p: "", view=view, **kw)


def run_one(behavior: str, request: dict[str, Any], view: Any) -> connectors.Outcome:
    conn = connectors.Connector(name="demo-deploy", command=[sys.executable, FAKE, behavior])
    return connectors.run_connector(conn, {"connector": "demo-deploy", "prior": {}, "tags": ["v1"], "action": "run", **request}, 30, view)


def test_run_request_has_no_progress_key_under_plain_view(project: Path) -> None:
    install_fakes(("demo-build", "progress"))
    ok, _ = run(project, defaults=True)
    assert ok
    assert all("progress" not in req for req in run_requests(project))


def test_progress_is_asked_for_on_run_under_a_live_view_and_never_on_questions(project: Path) -> None:
    install_fakes(("demo-build", "progress"))
    assert run_with(project, LiveStub())
    assert [c["request"].get("progress") for c in calls(project) if c["action"] == "run"] == [True]
    assert all("progress" not in c["request"] for c in calls(project) if c["action"] == "questions")


def test_release_line_becomes_one_progress_event_and_is_not_printed_as_a_line() -> None:
    view = LiveStub()
    run_one("progress", {"progress": True}, view)
    snaps = [e for e in view.events if e[0] == "progress"]
    assert [s[2]["text"] for s in snaps] == ["build #23", "deploying"]
    assert snaps[0][2]["stages"] == [{"name": "Build", "status": "running"}, {"name": "Deploy", "status": "pending"}]
    lines = [e[2] for e in view.events if e[0] == "line"]
    assert lines == ["warning: cache is cold"]  # the snapshots are not log lines


def test_release_line_is_an_ordinary_line_when_progress_was_not_asked_for() -> None:
    view = LiveStub()
    run_one("raw-release", {}, view)
    assert [e[2] for e in view.events if e[0] == "line"] == ['@@release {"text": "build #23"}']
    assert not [e for e in view.events if e[0] == "progress"]


def test_malformed_release_lines_are_ordinary_lines_even_when_asked() -> None:
    view = LiveStub()
    out = run_one("garbage", {"progress": True}, view)
    assert out.status == "ok"
    assert [e[2] for e in view.events if e[0] == "line"] == ["@@release {not json", '@@release ["a list"]', '@@release {"text": 5, "stages": "no"}']
    assert not [e for e in view.events if e[0] == "progress"]


def test_a_snapshot_keeps_good_stages_and_drops_bad_ones_and_unknown_keys() -> None:
    line = '@@release {"text": "x", "colour": 1, "stages": [{"name": "A", "status": "ok"}, {"name": "B", "status": "weird"}, {"status": "ok"}, 3]}'
    assert connectors.parse_progress(line) == {"text": "x", "stages": [{"name": "A", "status": "ok"}]}
    assert connectors.parse_progress("@@release {}") == {}
    assert connectors.parse_progress("build #23") is None


def test_next_reaches_the_view_and_is_not_saved_or_sent_on(project: Path) -> None:
    install_fakes(("demo-build", "progress"), ("demo-deploy", "ok"))
    view = LiveStub()
    assert run_with(project, view)
    done = {e[1]: e[2] for e in view.events if e[0] == "done"}
    assert done["demo-build"].next == [{"text": "promote or cancel the deploy:", "command": "release connectors run 1.5.0-rc0 --only demo-deploy"}]
    saved = (connectors.state_path(project.name, "1.5.0-rc0")).read_text(encoding="utf-8")
    assert '"next"' not in saved and "promote or cancel" not in saved
    assert "next" not in run_requests(project, "demo-deploy")[0]["prior"]["demo-build"]


def test_malformed_additions_never_fail_a_connector_or_change_the_exit_code(project: Path) -> None:
    install_fakes(("demo-build", "garbage"))
    view = LiveStub()
    assert run_with(project, view)
    done = [e[2] for e in view.events if e[0] == "done"]
    assert done[0].next == [{"text": "ok one"}]  # the one well-formed item; the bad command is dropped, not the item
    assert connectors.load_state(project.name, "1.5.0-rc0")["connectors"]["demo-build"]["status"] == "ok"
