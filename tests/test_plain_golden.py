"""Golden snapshots of the plain console output of `release -rc`, `release -fv` and `release connectors run`.

Each scenario runs the real CLI in a subprocess against a real git repo with a bare origin and fake connectors,
and compares what it printed with a file in tests/golden/plain/, byte for byte after a small normalisation (shas,
temp and home paths, durations). Pipe runs keep stdout and stderr apart (`<name>.stdout`, `<name>.stderr`); a
pseudo-terminal run keeps the one merged stream (`<name>.tty`).

The point is that nothing else moves: a later change to how the console prints must leave these files untouched.
Regenerate only on purpose: `UPDATE_GOLDEN=1 pytest tests/test_plain_golden.py`.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from release_cli import connectors
from tests.conftest import write_config
from tests.pty_run import kill_group, run_pty

GOLDEN = Path(__file__).parent / "golden" / "plain"
FAKE = str(Path(__file__).parent / "fixtures" / "fake_connector.py")
POM = Path(__file__).parent / "fixtures" / "example-app.pom.xml"
ROOT = Path(__file__).resolve().parent.parent
UPDATE = bool(os.environ.get("UPDATE_GOLDEN"))

# what a run must not inherit from the machine that runs the tests
_STRIP = ("CI", "NO_COLOR", "TERM", "COLORTERM", "COLUMNS", "LINES", "FORCE_COLOR", "LANG", "LC_ALL", "FAKE_LOG")


@dataclass
class Step:
    """One `release` run. `golden` names the file(s) it is compared with; None for a setup run that is not checked."""

    args: list[str]
    golden: str | None = None
    pty: bool = False
    stdin: str = ""
    env: dict[str, str] = field(default_factory=dict)
    code: int = 0
    swap: tuple[str, str] | None = None  # (connector, behavior) installed before this run


@dataclass
class Scenario:
    name: str
    chain: list[tuple[str, str]]  # (connector name, fake behavior), in order
    steps: list[Step]
    flags: dict[str, dict[str, object]] = field(default_factory=dict)  # connector name -> extra config keys


RC = ["-rc", "--defaults"]
TWO_OK = [("demo-build", "chatty"), ("demo-deploy", "echo")]

SCENARIOS = [
    Scenario("rc", [("demo-build", "chatty"), ("demo-deploy", "echo"), ("demo-notify", "chatty")], [Step(RC, "rc")]),
    Scenario(
        "final-review",
        [("demo-build", "ok"), ("demo-deploy", "echo")],
        [Step(RC + ["--skip-connectors"]), Step(["-fv"], "final-review", stdin="y\ny\n")],
    ),
    Scenario(
        "skip",
        [("demo-build", "echo"), ("demo-sign", "not-applies"), ("demo-publish", "no-manifest"), ("demo-deploy", "echo")],
        [Step(RC, "skip")],
    ),
    Scenario(
        "failure",
        [("demo-build", "echo"), ("demo-deploy", "exit-nonzero"), ("demo-notify", "echo")],
        [Step(RC, "failure", code=1)],
    ),
    Scenario("interrupt", [("demo-build", "echo"), ("demo-deploy", "interrupt"), ("demo-notify", "echo")], [Step(RC, "interrupt", code=1)]),
    Scenario("dry-run", [("demo-build", "safe"), ("demo-deploy", "echo")], [Step(RC + ["--dry-run"], "dry-run"), Step(RC + ["--dry-run"], "dry-run", pty=True)]),
    Scenario("quiet", TWO_OK, [Step(RC + ["--quiet"], "quiet")]),
    Scenario("json", TWO_OK, [Step(RC + ["--json"], "json")]),
    Scenario(
        "connectors-run",
        [("demo-build", "echo"), ("demo-deploy", "exit-nonzero")],
        [
            Step(RC, code=1),
            Step(["connectors", "run", "1.5.0-rc0", "--only", "demo-build", "--defaults"], "connectors-run"),
            Step(["connectors", "run", "1.5.0-rc0", "--from", "demo-deploy", "--defaults"], "connectors-run-resume", swap=("demo-deploy", "chatty")),
        ],
    ),
    Scenario("nocolor-tty", TWO_OK, [Step(RC, "nocolor-tty", pty=True, env={"NO_COLOR": "1"})]),
    Scenario("ci-tty", TWO_OK, [Step(RC, "ci-tty", pty=True, env={"CI": "1"})]),
    Scenario("dumb-tty", TWO_OK, [Step(RC, "dumb-tty", pty=True, env={"TERM": "dumb"})]),
]


@pytest.fixture(autouse=True)
def _hard_timeout() -> object:
    """Whatever blocks (a child, a terminal, git), the scenario fails with a traceback instead of hanging the job."""

    def boom(_sig: int, _frame: object) -> None:
        raise TimeoutError("a golden scenario did not finish in 100 s")

    previous = signal.signal(signal.SIGALRM, boom)
    signal.alarm(100)
    yield
    signal.alarm(0)
    signal.signal(signal.SIGALRM, previous)


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture()
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    gitconfig = tmp_path / "gitconfig"
    gitconfig.write_text("[user]\n\tname = Test\n\temail = test@example.com\n[init]\n\tdefaultBranch = main\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gitconfig))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    remote = tmp_path / "example-app.git"
    repo = tmp_path / "work"
    git(tmp_path, "init", "--bare", str(remote))
    git(tmp_path, "init", str(repo))
    (repo / "pom.xml").write_text(POM.read_text(encoding="utf-8"), encoding="utf-8")
    (repo / ".gitignore").write_text(".release\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "init")
    git(repo, "remote", "add", "origin", str(remote))
    git(repo, "push", "-u", "origin", "main")
    write_config(repo)
    monkeypatch.chdir(repo)
    return repo


def install(chain: list[tuple[str, str]], flags: dict[str, dict[str, object]]) -> None:
    connectors.save_global(
        {
            "order": [name for name, _ in chain],
            "connectors": {
                name: {"command": [sys.executable, FAKE, behavior], "enabled": True, "break_on_error": True, **flags.get(name, {})}
                for name, behavior in chain
            },
        }
    )


def swap(name: str, behavior: str) -> None:
    g = connectors.load_global()
    g["connectors"][name]["command"] = [sys.executable, FAKE, behavior]
    connectors.save_global(g)


def run_env(work: Path, extra: dict[str, str]) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _STRIP}
    env.update({"LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "PYTHONPATH": str(ROOT), "PYTHONIOENCODING": "utf-8", "FAKE_LOG": str(work.parent / "calls.jsonl")})
    env.update(extra)
    return env


def execute(step: Step, work: Path) -> tuple[bytes, bytes, int]:
    """Run one step. Returns (stdout, stderr, code); a pty run has everything in the first."""
    argv = [sys.executable, "-m", "release_cli.cli", *step.args]
    env = run_env(work, step.env)
    if step.pty:
        out, code = run_pty(argv, cwd=work, env=env, stdin=step.stdin.encode())
        return out, b"", code
    # own session, so a timeout kills the connectors too (they hold the pipes open, and communicate() would wait for them)
    proc = subprocess.Popen(argv, cwd=work, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    try:
        out, err = proc.communicate(step.stdin.encode(), timeout=30)
    except subprocess.TimeoutExpired as exc:
        kill_group(proc)
        raise TimeoutError(f"{' '.join(step.args)} did not finish in 30 s") from exc
    return out, err, proc.returncode


def normaliser(work: Path, home: Path) -> Callable[[str], str]:
    """Only these change: commit shas, temp and home paths, durations and timestamps."""
    paths = sorted({(str(work.parent), "<tmp>"), (str(work.parent.resolve()), "<tmp>"), (str(home), "<home>"), (str(home.resolve()), "<home>")}, key=lambda p: -len(p[0]))
    sha = re.compile(r"\b[0-9a-f]{40}\b")

    def norm(text: str) -> str:
        for real, token in paths:
            text = text.replace(real, token)
        return sha.sub("<sha>", text)

    return norm


def check(path: Path, got: str) -> None:
    if UPDATE:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(got, encoding="utf-8", newline="")
        return
    assert path.is_file(), f"{path.name} is missing: record it with UPDATE_GOLDEN=1 pytest tests/test_plain_golden.py"
    want = path.read_bytes().decode("utf-8")
    assert got == want, f"{path.name} differs from the golden"


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s.name)
def test_plain_output_is_unchanged(scenario: Scenario, work: Path, _isolated_home: Path) -> None:
    install(scenario.chain, scenario.flags)
    norm = normaliser(work, _isolated_home)
    for step in scenario.steps:
        if step.swap:
            swap(*step.swap)
        out, err, code = execute(step, work)
        assert code == step.code, f"exit {code} for {step.args}: {err.decode(errors='replace')[-300:]}"
        if step.golden is None:
            continue
        if step.pty:
            check(GOLDEN / f"{step.golden}.tty", norm(out.decode("utf-8")))
        else:
            check(GOLDEN / f"{step.golden}.stdout", norm(out.decode("utf-8")))
            check(GOLDEN / f"{step.golden}.stderr", norm(err.decode("utf-8")))
    if scenario.name == "json":
        json.loads((GOLDEN / "json.stdout").read_text(encoding="utf-8"))
