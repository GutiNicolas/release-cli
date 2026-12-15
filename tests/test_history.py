"""`release history` on real git: version tags newest first, joined with the saved connector runs."""

from __future__ import annotations

import json

import pytest

from release_cli import connectors
from release_cli.cli import main
from tests.test_connectors_contract import install_fakes
from tests.test_tag_boundary import _swap, git, repo  # noqa: F401  (repo is a fixture)


@pytest.fixture()
def released(repo) -> None:  # noqa: F811
    """1.5.0-rc0 (build failed), 1.5.0-rc1 and 1.5.0 (all ok); rc1's saved runs are then deleted."""
    install_fakes(("platform-build", "fail"))
    with pytest.raises(SystemExit):
        main(["-rc", "--defaults"])
    _swap("platform-build", "echo")
    main(["-rc", "--defaults"])
    main(["-fv", "--defaults"])
    connectors.state_path("example-app", "1.5.0-rc1").unlink()


def test_lists_newest_first_with_connector_runs_and_resume_hint(released: None, capsys: pytest.CaptureFixture[str]) -> None:
    capsys.readouterr()
    main(["history"])
    out = capsys.readouterr().out
    assert out.index("1.5.0  ") < out.index("1.5.0-rc1") < out.index("1.5.0-rc0")
    assert "platform-build: ok" in out
    assert "no connector runs on this machine" in out  # rc1: state deleted
    failed = out[out.index("1.5.0-rc0") :]
    assert "platform-build: failed" in failed
    assert "release connectors run 1.5.0-rc0 --from platform-build" in failed
    assert "resume" not in out[: out.index("1.5.0-rc0")]


def test_finals_and_limit(released: None, capsys: pytest.CaptureFixture[str]) -> None:
    capsys.readouterr()
    main(["history", "--finals", "--json"])
    assert [r["version"] for r in json.loads(capsys.readouterr().out)["releases"]] == ["1.5.0"]
    main(["history", "--limit", "2", "--json"])
    data = json.loads(capsys.readouterr().out)
    assert [r["version"] for r in data["releases"]] == ["1.5.0", "1.5.0-rc1"]


def test_json_carries_commit_and_connector_detail(released: None, repo, capsys: pytest.CaptureFixture[str]) -> None:  # noqa: F811
    capsys.readouterr()
    main(["history", "--json"])
    data = json.loads(capsys.readouterr().out)
    assert data["repo"] == "example-app"
    rc1, rc0 = data["releases"][1], data["releases"][2]
    assert rc1["connectors"] is None
    assert rc0["commit"] == git(repo, "rev-parse", "1.5.0-rc0^{commit}")
    build = rc0["connectors"]["platform-build"]
    assert build["status"] == "failed" and build["updated_at"] and build["resume"].endswith("--from platform-build")
    assert "resume" not in data["releases"][0]["connectors"]["platform-build"]


def status_json(capsys: pytest.CaptureFixture[str], tag: str) -> dict:
    capsys.readouterr()
    main(["connectors", "status", tag, "--json"])
    return json.loads(capsys.readouterr().out)  # the whole of stdout: nothing else may be printed there


def test_status_json_carries_the_full_result_and_resume_only_when_not_ok(repo, capsys: pytest.CaptureFixture[str]) -> None:  # noqa: F811
    install_fakes(("build", "echo"), ("deploy", "fail"))
    with pytest.raises(SystemExit):
        main(["-rc", "--defaults"])
    data = status_json(capsys, "example-app-1.5.0-rc0")  # any tag form; the run is saved under the primary one
    saved = connectors.load_state("example-app", "1.5.0-rc0")["connectors"]
    assert data == {
        "repo": "example-app",
        "tag": "1.5.0-rc0",
        "state_file": str(connectors.state_path("example-app", "1.5.0-rc0")),
        "connectors": {"build": saved["build"], "deploy": saved["deploy"] | {"resume": "release connectors run 1.5.0-rc0 --from deploy"}},
    }
    assert data["connectors"]["deploy"]["result"] == {"status": "FAILURE"}


def test_status_json_empty_without_a_saved_run(repo, capsys: pytest.CaptureFixture[str]) -> None:  # noqa: F811
    assert status_json(capsys, "1.5.0-rc0") == {"repo": "example-app", "tag": "1.5.0-rc0", "state_file": None, "connectors": {}}


def test_status_text_is_unchanged(released: None, capsys: pytest.CaptureFixture[str]) -> None:
    capsys.readouterr()
    main(["connectors", "status", "1.5.0-rc0"])
    saved = connectors.load_state("example-app", "1.5.0-rc0")["connectors"]["platform-build"]
    assert capsys.readouterr().out.splitlines() == [
        f"example-app 1.5.0-rc0 ({connectors.state_path('example-app', '1.5.0-rc0')})",
        f"  platform-build: failed at {saved['updated_at']} - FAILURE",
        "    resume: release connectors run 1.5.0-rc0 --from platform-build",
    ]


def test_undo_run_dir_and_state_of_that_tag_only(repo) -> None:  # noqa: F811
    install_fakes(("build", "echo"))
    main(["-rc", "--defaults"])
    main(["-rc", "--defaults"])
    undone, kept = (connectors.run_dir_path("example-app", f"1.5.0-rc{n}") for n in (0, 1))
    for folder in (undone, kept):
        (folder / "build.log").write_text("log", encoding="utf-8")
    main(["undo", "1.5.0-rc0", "--force"])
    assert not undone.exists() and not connectors.state_path("example-app", "1.5.0-rc0").exists()
    assert (kept / "build.log").is_file() and connectors.state_path("example-app", "1.5.0-rc1").is_file()


def test_undo_never_deletes_outside_the_runs_folder_when_the_remote_ends_in_dotdot(repo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:  # noqa: F811
    install_fakes(("build", "echo"))
    main(["-rc", "--defaults"])
    outside = connectors.data_dir() / "1.5.0-rc0"
    outside.mkdir(parents=True)
    (outside / "keep.txt").write_text("mine", encoding="utf-8")
    monkeypatch.setattr(connectors, "repo_name", lambda remote, root: "..")  # what a remote ending in /.. gives
    main(["undo", "1.5.0-rc0", "--force"])
    assert (outside / "keep.txt").is_file()
    assert "Traceback" not in capsys.readouterr().err
