from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from release_cli import commands, connectors, secrets
from release_cli.config import load
from tests.conftest import write_config


@pytest.fixture(autouse=True)
def _no_secret_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """`connector add jira` looks the token up: never in the real keychain or environment."""
    monkeypatch.delenv("RELEASE_SECRET_JIRA_TOKEN", raising=False)
    monkeypatch.setattr(secrets, "_has", lambda _tool: False)


def test_register_asks_order_and_break_on_error_and_never_reorders() -> None:
    g = {"order": ["cursor-review"], "connectors": {"cursor-review": {"builtin": True}}}
    replies = iter(["1", "", "", "9", "2", "n", "y"])
    base = {"source": "https://github.com/example/release-connector", "sha": "a" * 40}
    added = commands.register(g, ["platform-build", "platform-deploy"], base, break_default=True, defaults=False, ask=lambda _p: next(replies))
    assert added == ["platform-build", "platform-deploy"]
    assert g["order"] == ["platform-build", "platform-deploy", "cursor-review"]
    assert g["connectors"]["platform-build"]["break_on_error"] is True
    assert g["connectors"]["platform-deploy"]["break_on_error"] is False
    g["order"] = ["cursor-review", "platform-deploy", "platform-build"]
    again = commands.register(g, ["platform-build", "platform-deploy"], {**base, "sha": "b" * 40}, break_default=True, defaults=True, ask=lambda _p: pytest.fail("asked"))
    assert again == []
    assert g["order"] == ["cursor-review", "platform-deploy", "platform-build"]
    assert g["connectors"]["platform-build"]["sha"] == "b" * 40
    assert g["connectors"]["platform-deploy"]["break_on_error"] is False


def test_register_refuses_same_name_from_another_source() -> None:
    g = {"order": ["x"], "connectors": {"x": {"source": "https://github.com/a/one"}}}
    with pytest.raises(connectors.ConnectorError, match="already installed"):
        commands.register(g, ["x"], {"source": "https://github.com/a/two"}, break_default=True, defaults=True)


@pytest.mark.parametrize(
    ("target", "url", "ref"),
    [
        ("https://github.com/example/release-connector", "https://github.com/example/release-connector", ""),
        ("https://github.com/example/release-connector.git@v0.1.0", "https://github.com/example/release-connector", "v0.1.0"),
    ],
)
def test_split_target(target: str, url: str, ref: str) -> None:
    assert commands.split_target(target) == (url, ref)


def test_split_target_rejects_non_https() -> None:
    with pytest.raises(connectors.ConnectorError):
        commands.split_target("git@github.com:example/x.git")


def test_add_builtin_cursor_review_defaults(capsys: pytest.CaptureFixture[str]) -> None:
    commands.connector_add("cursor-review", defaults=True)
    entry = connectors.load_global()["connectors"]["cursor-review"]
    assert entry["builtin"] is True and entry["break_on_error"] is False
    assert entry["config"] == {"slack_cloud": False, "delay_minutes": 10}
    [conn] = connectors.resolve(connectors.load_global(), {})
    assert conn.command == [sys.executable, "-m", "release_cli.cursor_review"]
    commands.connector_ls()
    assert "cursor-review  enabled=yes (global)  break_on_error=no" in capsys.readouterr().out


def test_add_jira_defaults_to_just_before_the_deploy_connector(capsys: pytest.CaptureFixture[str]) -> None:
    # Enter on the position prompt must not put jira after the deploy: the platform refuses a prd deploy first.
    connectors.save_global({"order": ["platform-build", "platform-deploy", "cursor-review"], "connectors": {}})
    commands.connector_add("jira", defaults=True)
    g = connectors.load_global()
    assert g["order"] == ["platform-build", "jira", "platform-deploy", "cursor-review"]
    assert g["connectors"]["jira"]["break_on_error"] is True
    # --defaults invents no site or email: it says what is missing and where it goes.
    assert "jira" not in connectors.load_release_toml()
    out, err = capsys.readouterr()
    assert f"base_url and email not set; add under [jira] in {connectors.release_toml_path()}" in err
    assert "release secret set jira-token" in out


def test_add_jira_asks_site_and_email_and_keeps_the_rest(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    connectors.save_release_toml({"config_version": 2, "cursor-review": {"notify": False}})
    replies = iter(["", "", "", "http://example.com", "https://your-site.atlassian.net", "you@example.com"])
    asked: list[str] = []

    def ask(prompt: str) -> str:
        asked.append(prompt)
        return next(replies)

    commands.connector_add("jira", defaults=False, ask=ask)
    assert connectors.load_release_toml() == {
        "config_version": 2,
        "cursor-review": {"notify": False},
        "jira": {"base_url": "https://your-site.atlassian.net", "email": "you@example.com"},
    }
    out = capsys.readouterr().out
    assert "https:// URL" in out and "release secret set jira-token" in out
    assert not any("token" in prompt.lower() for prompt in asked)

    monkeypatch.setenv("RELEASE_SECRET_JIRA_TOKEN", "fake-token-value")
    commands.connector_add("jira", defaults=False, ask=lambda _p: pytest.fail("asked"))
    captured = capsys.readouterr()
    assert "secret set" not in captured.out and "not set" not in captured.err
    assert "fake-token-value" not in captured.out + captured.err


def test_add_jira_closed_stdin_stays_registered_and_asks_only_what_is_missing(capsys: pytest.CaptureFixture[str]) -> None:
    replies = iter(["", "", "", "http://localhost:8080"])

    def ask(_prompt: str) -> str:
        reply = next(replies, None)
        if reply is None:
            raise EOFError
        return reply

    commands.connector_add("jira", defaults=False, ask=ask)
    assert "jira" in connectors.load_global()["connectors"]
    assert connectors.load_release_toml()["jira"] == {"base_url": "http://localhost:8080"}
    assert "jira: email not set" in capsys.readouterr().err

    asked: list[str] = []
    commands.connector_add("jira", defaults=False, ask=lambda p: asked.append(p) or "you@example.com")
    assert len(asked) == 1 and "Email" in asked[0]
    assert connectors.load_release_toml()["jira"]["email"] == "you@example.com"


def test_add_jira_finishes_when_the_secret_store_is_unavailable(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def hangs(cmd: list[str], **_kw: object) -> None:
        raise subprocess.TimeoutExpired(cmd, 30)

    monkeypatch.setattr(secrets, "_has", lambda _tool: True)
    monkeypatch.setattr(secrets.subprocess, "run", hangs)
    commands.connector_add("jira", defaults=True)
    assert "jira" in connectors.load_global()["connectors"]
    assert "release secret set jira-token" in capsys.readouterr().out


def test_list_value_is_read_back_from_project_and_machine(tmp_path: Path) -> None:
    write_config(tmp_path)
    commands.connector_add("jira", defaults=True)
    commands.edit(tmp_path, ["global", "set", "jira", "qa_statuses", '["In Review", "In Test"]'])

    def resolved() -> object:
        cfg = load(tmp_path)
        [conn] = connectors.resolve(connectors.load_global(), cfg.connectors if cfg else {})
        return conn.config["qa_statuses"]

    assert resolved() == ["In Review", "In Test"]
    commands.edit(tmp_path, ["config", "set", "jira", "qa_statuses", '["To Do", "Done"]'])
    assert load(tmp_path).connectors["jira"]["qa_statuses"] == ["To Do", "Done"]
    assert resolved() == ["To Do", "Done"]
    commands.edit(tmp_path, ["config", "share", "jira", "qa_statuses"])
    assert load(tmp_path).connectors["jira"]["qa_statuses"] == ["To Do", "Done"]
    assert 'qa_statuses = ["To Do", "Done"]' in (tmp_path / "release.toml").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("words", "stored"),
    [
        (["A,", "B"], "A, B"),
        (["A", "B"], "A B"),
        (["[A, B]"], "[A, B]"),
        (["[1, 2]"], "[1, 2]"),
        (['["A", 1]'], '["A", 1]'),
        (["true"], True),
        (["False"], False),
    ],
)
def test_config_value_stays_string_or_bool(tmp_path: Path, words: list[str], stored: object) -> None:
    write_config(tmp_path)
    commands.edit(tmp_path, ["config", "set", "jira", "note", *words])
    assert load(tmp_path).connectors["jira"]["note"] == stored


@pytest.mark.parametrize(
    "words",
    [
        ["global", "set", "cursor-review", "timeout_seconds"],
        ["global", "set", "cursor-review", "notify"],
        ["global", "set", "cursor-review", "surface"],
        ["global", "set", "cursor-review", "open_folder"],
        ["global", "set", "cursor-review", "slack_cloud"],
        ["config", "set", "cursor-review", "delay_minutes"],
    ],
)
def test_list_on_scalar_key_is_refused(tmp_path: Path, words: list[str]) -> None:
    write_config(tmp_path)
    commands.connector_add("cursor-review", defaults=True)
    before = (connectors.global_path().read_text(encoding="utf-8"), (tmp_path / ".release").read_text(encoding="utf-8"))
    with pytest.raises(commands.ConfigError, match="not a list"):
        commands.edit(tmp_path, [*words, '["1"]'])
    assert (connectors.global_path().read_text(encoding="utf-8"), (tmp_path / ".release").read_text(encoding="utf-8")) == before
    assert connectors.load_release_toml() == {}


def test_hook_add_and_edit_hooks(tmp_path: Path) -> None:
    write_config(tmp_path)
    commands.hook_add(tmp_path, when="before", cmd="mvn test", url=None, default=True, team=False)
    commands.hook_add(tmp_path, when="after", cmd="mvn deploy", url=None, default=False, team=False)
    cfg = load(tmp_path)
    assert [(h.when, h.cmd, h.default) for h in cfg.hooks] == [("before", "mvn test", True), ("after", "mvn deploy", False)]
    commands.edit(tmp_path, ["hook", "move", "2", "1"])
    commands.edit(tmp_path, ["hook", "set", "2", "enabled", "n"])
    commands.edit(tmp_path, ["hook", "set", "1", "cmd", "mvn -B deploy"])
    cfg = load(tmp_path)
    assert [(h.cmd, h.enabled) for h in cfg.hooks] == [("mvn -B deploy", True), ("mvn test", False)]
    commands.edit(tmp_path, ["hook", "rm", "1"])
    assert [h.cmd for h in load(tmp_path).hooks] == ["mvn test"]


def test_hook_url_cannot_go_to_team_file(tmp_path: Path) -> None:
    write_config(tmp_path)
    with pytest.raises(commands.ConfigError):
        commands.hook_add(tmp_path, when="before", cmd=None, url="https://example.com/x.sh", default=True, team=True)


def test_edit_config_share_and_origins(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    write_config(tmp_path)
    commands.connector_add("cursor-review", defaults=True)
    commands.edit(tmp_path, ["config", "set", "cursor-review", "extra_prompt", "Use", "the", "logs", "MCP"])
    commands.edit(tmp_path, ["config", "share", "cursor-review", "extra_prompt"])
    assert "logs MCP" in (tmp_path / "release.toml").read_text(encoding="utf-8")
    commands.edit(tmp_path, ["global", "set", "cursor-review", "notify", "true"])
    commands.edit(tmp_path, ["show"])
    out = capsys.readouterr().out
    assert 'extra_prompt = "Use the logs MCP" (.release)' in out
    assert "delay_minutes = 10 (connectors.toml)" in out
    assert "notify = true (~/.config/release/release.toml)" in out
    assert "notify" not in connectors.global_path().read_text(encoding="utf-8")


def test_edit_surface_rejects_unknown_and_saves_agents(tmp_path: Path) -> None:
    commands.connector_add("cursor-review", defaults=True)
    with pytest.raises(commands.ConfigError, match="surface must be"):
        commands.edit(tmp_path, ["global", "set", "cursor-review", "surface", "ide"])
    folder = tmp_path / "watch"
    folder.mkdir()
    commands.edit(tmp_path, ["global", "set", "cursor-review", "surface", "agents"])
    commands.edit(tmp_path, ["global", "set", "cursor-review", "open_folder", str(folder)])
    saved = connectors.load_release_toml()["cursor-review"]
    assert saved["surface"] == "agents" and saved["open_folder"] == str(folder)
    with pytest.raises(commands.ConfigError, match="not a directory"):
        commands.edit(tmp_path, ["global", "set", "cursor-review", "open_folder", str(tmp_path / "missing")])


def test_edit_slack_cloud_warns(capsys: pytest.CaptureFixture[str]) -> None:
    commands.connector_add("cursor-review", defaults=True)
    commands.edit(Path.cwd(), ["global", "set", "cursor-review", "slack_cloud", "true"])
    assert "runs in the cloud" in capsys.readouterr().err
    assert connectors.load_global()["connectors"]["cursor-review"]["config"]["slack_cloud"] is True


def test_edit_interactive_loop(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    write_config(tmp_path)
    lines = iter(["hook add before mvn verify", "bogus", "quit"])
    commands.edit(tmp_path, [], ask=lambda _p: next(lines))
    assert [h.cmd for h in load(tmp_path).hooks] == ["mvn verify"]
    assert "unknown edit command" in capsys.readouterr().err


def test_release_version_of_accepts_both_tag_forms() -> None:
    assert commands.release_version_of("example-app-1.5.0-rc0", "example-app") == "1.5.0-rc0"
    assert commands.release_version_of("1.5.0", "example-app") == "1.5.0"
    with pytest.raises(connectors.ConnectorError):
        commands.release_version_of("banana", "example-app")


def test_edit_loop_survives_bad_values_and_quotes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    write_config(tmp_path)
    commands.connector_add("cursor-review", defaults=True)
    lines = iter(["global set cursor-review timeout_seconds soon", 'hook add before "unclosed', "hook add before mvn verify", "quit"])
    commands.edit(tmp_path, [], ask=lambda _p: next(lines))
    assert [h.cmd for h in load(tmp_path).hooks] == ["mvn verify"]
    err = capsys.readouterr().err
    assert "timeout_seconds" in err and "quotation" in err
