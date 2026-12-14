"""The `cargo` tool: init on a Cargo project, the version in `Cargo.toml` and `Cargo.lock` by text edits, `v` tags."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from release_cli import adapters
from release_cli.adapters.base import AdapterError
from release_cli.cli import main
from release_cli.config import load
from release_cli.detect import detect
from tests.test_tag_boundary import git, local_tags, remote_tags

FIXTURE = Path(__file__).parent / "fixtures" / "cargo-app"
SINGLE_CRATE = '[package]\nname = "acme-tool"\nversion = "0.2.0-SNAPSHOT" # keep me\nedition = "2021"\n\n[dependencies]\n'


def _repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: Path | None) -> Path:
    gitconfig = tmp_path / "gitconfig"
    gitconfig.write_text("[user]\n\tname = Test\n\temail = test@example.com\n[init]\n\tdefaultBranch = main\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gitconfig))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    remote, work = tmp_path / "acme.git", tmp_path / "work"
    git(tmp_path, "init", "--bare", str(remote))
    if source is not None:
        shutil.copytree(source, work)
    else:
        work.mkdir()
    git(work, "init")
    return work


def _commit_and_push(work: Path, remote: Path) -> None:
    git(work, "add", ".")
    git(work, "commit", "-m", "init")
    git(work, "remote", "add", "origin", str(remote))
    git(work, "push", "-u", "origin", "main")


@pytest.fixture()
def cargo_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    work = _repo(tmp_path, monkeypatch, FIXTURE)
    _commit_and_push(work, tmp_path / "acme.git")
    monkeypatch.chdir(work)
    return work


def _init(work: Path, *, commit: bool = True) -> None:
    main(["--init", "--defaults"])
    if commit:
        git(work, "add", ".")
        git(work, "commit", "-m", "Add release config")
        git(work, "push", "origin", "main")


def test_init_on_a_cargo_workspace_writes_the_cargo_config_and_names_the_only_binary(cargo_repo: Path) -> None:
    assert detect(cargo_repo) == ["cargo"]
    main(["--init", "--defaults"])
    cfg = load(cargo_repo)
    assert cfg is not None
    assert (cfg.tool, cfg.artifact, cfg.version_file, cfg.tag_format) == ("cargo", "hello", "Cargo.toml", ("v{version}",))


def test_rc_bumps_toml_and_lock_changes_only_those_lines_and_tags_with_v(cargo_repo: Path) -> None:
    _init(cargo_repo)
    cfg = load(cargo_repo)
    assert cfg is not None
    adapters.get("cargo").write(cargo_repo, cfg, "0.0.0-SNAPSHOT")
    git(cargo_repo, "commit", "-am", "Start from a snapshot")
    git(cargo_repo, "push", "origin", "main")

    main(["-rc", "--defaults", "--skip-connectors"])

    assert remote_tags(cargo_repo) == {"v0.1.0-rc0"} == local_tags(cargo_repo)
    diff = git(cargo_repo, "diff", "--unified=0", "v0.1.0-rc0~1", "v0.1.0-rc0")
    changed = [line for line in diff.splitlines() if line[:1] in "+-" and line[:3] not in ("+++", "---")]
    assert changed == [
        '-version = "0.0.0-SNAPSHOT"',  # Cargo.lock: greet, hello
        '+version = "0.1.0-rc0"',
        '-version = "0.0.0-SNAPSHOT"',
        '+version = "0.1.0-rc0"',
        '-version = "0.0.0-SNAPSHOT" # one version for the whole repository',  # Cargo.toml, comment kept
        '+version = "0.1.0-rc0" # one version for the whole repository',
    ]
    assert "Cargo.lock" in git(cargo_repo, "show", "--stat", "--format=", "v0.1.0-rc0")
    assert 'version = "0.1.0-rc0-SNAPSHOT"' in (cargo_repo / "Cargo.lock").read_text(encoding="utf-8")
    assert git(cargo_repo, "status", "--porcelain") == ""


@pytest.mark.skipif(shutil.which("cargo") is None, reason="needs the rust toolchain")
def test_the_lock_stays_consistent_after_a_write(cargo_repo: Path) -> None:
    _init(cargo_repo, commit=False)
    cfg = load(cargo_repo)
    assert cfg is not None
    adapters.get("cargo").write(cargo_repo, cfg, "0.3.0-rc1")
    done = subprocess.run(["cargo", "metadata", "--locked", "--offline", "--format-version", "1"], cwd=cargo_repo, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


def test_a_single_crate_without_a_lock_reads_and_writes_keeping_comments_and_crlf(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    work = _repo(tmp_path, monkeypatch, None)
    (work / "Cargo.toml").write_bytes(SINGLE_CRATE.replace("\n", "\r\n").encode())
    _commit_and_push(work, tmp_path / "acme.git")
    monkeypatch.chdir(work)
    main(["--init", "--defaults"])
    cfg = load(work)
    assert cfg is not None and (cfg.artifact, cfg.tag_format) == ("acme-tool", ("v{version}",))
    adapter = adapters.get("cargo")
    assert adapter.read(work, cfg).version == "0.2.0-SNAPSHOT"
    assert adapter.paths(work, cfg) == [work / "Cargo.toml"]
    assert adapter.write(work, cfg, "0.2.0-rc0") == [work / "Cargo.toml"]
    assert (work / "Cargo.toml").read_bytes() == SINGLE_CRATE.replace("0.2.0-SNAPSHOT", "0.2.0-rc0").replace("\n", "\r\n").encode()


def test_a_lock_that_git_does_not_track_is_left_alone(cargo_repo: Path) -> None:
    (cargo_repo / ".gitignore").write_text("target/\nCargo.lock\n", encoding="utf-8")
    git(cargo_repo, "rm", "--cached", "-q", "Cargo.lock")
    cfg = _config(cargo_repo)
    before = (cargo_repo / "Cargo.lock").read_bytes()
    assert adapters.get("cargo").paths(cargo_repo, cfg) == [cargo_repo / "Cargo.toml"]
    assert adapters.get("cargo").write(cargo_repo, cfg, "0.1.0-rc1") == [cargo_repo / "Cargo.toml"]
    assert (cargo_repo / "Cargo.lock").read_bytes() == before


def _config(work: Path):
    main(["--init", "--defaults"])
    cfg = load(work)
    assert cfg is not None
    return cfg


def test_a_member_with_its_own_version_is_refused_naming_its_manifest(cargo_repo: Path) -> None:
    cfg = _config(cargo_repo)
    member = cargo_repo / "crates" / "greet" / "Cargo.toml"
    member.write_text(member.read_text(encoding="utf-8").replace("version.workspace = true", 'version = "0.9.0"'), encoding="utf-8")
    adapter = adapters.get("cargo")
    with pytest.raises(AdapterError, match=r"crates/greet/Cargo\.toml"):
        adapter.read(cargo_repo, cfg)
    with pytest.raises(AdapterError, match=r"crates/greet/Cargo\.toml"):
        adapter.write(cargo_repo, cfg, "0.2.0-rc0")
    assert (cargo_repo / "Cargo.toml").read_text(encoding="utf-8").count("0.1.0-rc0") == 1


@pytest.mark.parametrize("bad", ["v0.1.0", "0.1", "0.1.0-beta1", "1.0.0-rc"])
def test_a_version_that_is_not_x_y_z_with_optional_rc_is_refused(cargo_repo: Path, bad: str) -> None:
    cfg = _config(cargo_repo)
    toml = cargo_repo / "Cargo.toml"
    toml.write_text(toml.read_text(encoding="utf-8").replace("0.1.0-rc0", bad), encoding="utf-8")
    with pytest.raises(AdapterError, match=f"Cargo.toml.*{bad}"):
        adapters.get("cargo").read(cargo_repo, cfg)


def _tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files: dict[str, str], late: dict[str, str] | None = None):
    """A committed repo holding `files` (path -> text) and its config; `late` files are written after `--init`, which refuses them."""
    work = _repo(tmp_path, monkeypatch, None)
    for name, text in files.items():
        (work / name).parent.mkdir(parents=True, exist_ok=True)
        (work / name).write_text(text, encoding="utf-8")
    _commit_and_push(work, tmp_path / "acme.git")
    monkeypatch.chdir(work)
    cfg = _config(work)
    for name, text in (late or {}).items():
        (work / name).parent.mkdir(parents=True, exist_ok=True)
        (work / name).write_text(text, encoding="utf-8")
    return work, cfg


def _crate(name: str, deps: str = "") -> str:
    return f'[package]\nname = "{name}"\nversion.workspace = true\nedition = "2021"\n{deps}'


def _lock(*blocks: str) -> str:
    return "version = 3\n\n" + "\n".join(f'[[package]]\nname = "{n}"\nversion = "0.1.0"\n{extra}' for n, extra in blocks)


WS = '[workspace]\nmembers = ["crates/app", "crates/core"]\n\n[workspace.package]\nversion = "0.1.0"\n{extra}'
PINNED = {
    "[dependencies]": ("crates/app/Cargo.toml", _crate("app", '\n[dependencies]\ncore-lib = { path = "../core", version = "0.1.0" }\n')),
    "[dev-dependencies]": ("crates/app/Cargo.toml", _crate("app", '\n[dev-dependencies]\ncore-lib = { path = "../core", version = "0.1.0" }\n')),
    "[build-dependencies]": ("crates/app/Cargo.toml", _crate("app", '\n[build-dependencies]\ncore-lib = { path = "../core", version = "0.1.0" }\n')),
    "target dependencies": ("crates/app/Cargo.toml", _crate("app", '\n[target.\'cfg(unix)\'.dev-dependencies]\ncore-lib = { path = "../core", version = "0.1.0" }\n')),
}


@pytest.mark.parametrize("where", [*PINNED, "workspace.dependencies"])
def test_a_path_dependency_on_a_workspace_crate_that_pins_a_version_is_refused_before_anything_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    if where == "workspace.dependencies":
        app = ("crates/app/Cargo.toml", _crate("app"))
        root = WS.format(extra='\n[workspace.dependencies]\ncore-lib = { path = "crates/core", version = "0.1.0" }\n')
    else:
        app, root = PINNED[where], WS.format(extra="")
    base = {"Cargo.toml": WS.format(extra=""), "crates/app/Cargo.toml": _crate("app"), "crates/core/Cargo.toml": _crate("core-lib")}
    work, cfg = _tree(tmp_path, monkeypatch, base, late={"Cargo.toml": root, app[0]: app[1]})
    adapter = adapters.get("cargo")
    shown = "Cargo.toml" if where == "workspace.dependencies" else "crates/app/Cargo.toml"
    for call in (lambda: adapter.read(work, cfg), lambda: adapter.write(work, cfg, "0.2.0-rc0")):
        with pytest.raises(AdapterError, match=rf"{shown}.*core-lib.*remove `version`"):
            call()
    assert (work / "Cargo.toml").read_text(encoding="utf-8") == root


@pytest.mark.parametrize("via", ["member", "workspace"])
def test_path_dependencies_inside_the_workspace_are_members_too(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, via: str) -> None:
    extra = '\n[workspace.dependencies]\nhelper = { path = "helper" }\n' if via == "workspace" else ""
    dep = "helper = { workspace = true }" if via == "workspace" else 'helper = { path = "../../helper" }'
    # Not members: an excluded crate and one outside the root (both may pin a version); only `helper` follows, through a cycle.
    others = 'skipped = { path = "../../skipped", version = "5.0.0" }\nfar = { path = "../../../far", version = "1.0.0" }\n'
    work, cfg = _tree(
        tmp_path,
        monkeypatch,
        {
            "Cargo.toml": WS.format(extra=extra).replace('"crates/core"]', '"crates/core"]\nexclude = ["skipped"]'),
            "crates/app/Cargo.toml": _crate("app", f"\n[dependencies]\n{dep}\n{others}"),
            "crates/core/Cargo.toml": _crate("core-lib"),
            "helper/Cargo.toml": _crate("helper", '\n[dependencies]\napp = { path = "../crates/app" }\n'),
            "skipped/Cargo.toml": '[package]\nname = "skipped"\nversion = "5.0.0"\n',
            "Cargo.lock": _lock(("app", ""), ("core-lib", ""), ("helper", ""), ("skipped", "")),
        },
    )
    adapters.get("cargo").write(work, cfg, "0.2.0-rc0")
    lock = (work / "Cargo.lock").read_text(encoding="utf-8")
    assert lock.count('version = "0.2.0-rc0"') == 3 and lock.count('version = "0.1.0"') == 1


def test_an_implicit_member_with_its_own_version_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = {"Cargo.toml": WS.format(extra=""), "crates/app/Cargo.toml": _crate("app"), "crates/core/Cargo.toml": _crate("core-lib")}
    late = {
        "crates/app/Cargo.toml": _crate("app", '\n[dependencies]\nhelper = { path = "../../helper" }\n'),
        "helper/Cargo.toml": '[package]\nname = "helper"\nversion = "0.5.0"\n',
    }
    work, cfg = _tree(tmp_path, monkeypatch, base, late)
    with pytest.raises(AdapterError, match=r"helper/Cargo\.toml"):
        adapters.get("cargo").read(work, cfg)


def test_lock_dependency_strings_with_a_name_and_version_follow_the_bump_only_for_workspace_crates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock = (
        "version = 3\n\n"
        '[[package]]\nname = "app"\nversion = "0.1.0"\ndependencies = [\n "core-lib 0.1.0",\n "core-lib 0.1.0 (registry+https://example.test/index)",\n "other 0.1.0",\n]\n\n'
        '[[package]]\nname = "core-lib"\nversion = "0.1.0"\n\n'
        '[[package]]\nname = "core-lib"\nversion = "0.1.0"\nsource = "registry+https://example.test/index"\n'
    )
    work, cfg = _tree(
        tmp_path,
        monkeypatch,
        {"Cargo.toml": WS.format(extra=""), "crates/app/Cargo.toml": _crate("app"), "crates/core/Cargo.toml": _crate("core-lib"), "Cargo.lock": lock},
    )
    adapters.get("cargo").write(work, cfg, "0.2.0-rc0")
    text = (work / "Cargo.lock").read_text(encoding="utf-8")
    assert ' "core-lib 0.2.0-rc0",\n "core-lib 0.1.0 (registry+https://example.test/index)",\n "other 0.1.0",\n' in text
    assert text.count('version = "0.1.0"\nsource') == 1


@pytest.mark.skipif(shutil.which("cargo") is None, reason="needs the rust toolchain")
def test_cargo_still_resolves_the_lock_when_a_helper_outside_the_members_list_follows_the_bump(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    work, cfg = _tree(
        tmp_path,
        monkeypatch,
        {
            "Cargo.toml": WS.format(extra=""),
            "crates/app/Cargo.toml": _crate("app", '\n[dependencies]\nhelper = { path = "../../helper" }\n'),
            "crates/app/src/lib.rs": "",
            "crates/core/Cargo.toml": _crate("core-lib"),
            "crates/core/src/lib.rs": "",
            "helper/Cargo.toml": _crate("helper"),
            "helper/src/lib.rs": "",
        },
    )
    subprocess.run(["cargo", "generate-lockfile", "--offline"], cwd=work, check=True, capture_output=True)
    git(work, "add", "Cargo.lock")
    adapters.get("cargo").write(work, cfg, "0.3.0-rc1")
    done = subprocess.run(["cargo", "metadata", "--locked", "--offline", "--format-version", "1"], cwd=work, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


def test_a_root_crate_that_lists_itself_as_a_member_follows_the_bump_with_the_others(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = '[workspace]\nmembers = [".", "./crates/core/"]\n\n[workspace.package]\nversion = "0.1.0"\n\n' + _crate("app")
    files = {"Cargo.toml": root, "crates/core/Cargo.toml": _crate("core-lib"), "Cargo.lock": _lock(("app", ""), ("core-lib", ""))}
    work, cfg = _tree(tmp_path, monkeypatch, files)
    adapters.get("cargo").write(work, cfg, "0.2.0-rc0")
    assert (work / "Cargo.lock").read_text(encoding="utf-8").count('version = "0.2.0-rc0"') == 2
