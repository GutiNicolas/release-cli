"""Subcommands: connector add|ls|update|remove, connectors run|status, hook add, edit."""

from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from release_cli import adapters, cursor_review, doctor, github_release, gitops, hotfix, jira_connector, prompts, update
from release_cli import connectors as cx
from release_cli import secrets as secret_store
from release_cli.adapters.base import AdapterError
from release_cli.config import (
    LOCAL_NAME,
    TEAM_NAME,
    Config,
    ConfigError,
    load,
    load_layers,
    set_connector_value,
    update_file,
)
from release_cli.tagformat import DEFAULT, TagScheme
from release_cli.ui import fail, info, warn
from release_cli.versioning import PlanError, parse
from release_cli.view import PlainView, View, choose

COMMANDS = ("connector", "connectors", "hook", "edit", "update", "status", "undo", "notes", "history", "doctor", "hotfix", "secret")
GITHUB_URL = re.compile(r"^(https://[^/@\s]+/[^/@\s]+/[^/@\s]+?)(?:\.git)?/?(?:@(\S+))?$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
SLACK_WARNING = (
    "slack_cloud sends the review to a Cursor Cloud Agent instead of opening a chat in the Cursor app. "
    "It runs in the cloud: that agent needs the same integrations (e.g. a logs MCP) to see the errors, "
    "and cloud_command must be set to the command that starts it."
)
DISCOVER = """\
import json
from importlib.metadata import entry_points
out = []
for ep in entry_points(group="release.connectors"):
    url = ""
    try:
        url = json.loads(ep.dist.read_text("direct_url.json") or "{}").get("url", "")
    except Exception:
        pass
    out.append({"name": ep.name, "dist": ep.dist.name if ep.dist else "", "url": url})
print(json.dumps(out))
"""


def _defaults_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--defaults", action="store_true", help="take every default without asking")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="release")
    sub = parser.add_subparsers(dest="command", required=True)

    connector = sub.add_parser("connector", help="install and manage connectors (global, ~/.config/release/connectors.toml)")
    csub = connector.add_subparsers(dest="action", required=True)
    add = csub.add_parser("add", help="install from a GitHub URL (pin with @ref) or add a built-in (cursor-review, github-release, go-build, homebrew-tap, jira, sign, slack-notify)")
    add.add_argument("target", help="https://github.com/org/repo[@ref], cursor-review, github-release, go-build, homebrew-tap, jira, sign, or slack-notify")
    _defaults_flag(add)
    csub.add_parser("ls", help="list installed connectors, order, and installed SHA")
    update = csub.add_parser("update", help="reinstall a connector from its source (explicit; never during a release)")
    update.add_argument("name")
    _defaults_flag(update)
    remove = csub.add_parser("remove", help="uninstall a connector")
    remove.add_argument("name")

    chain = sub.add_parser("connectors", help="run or inspect the post-push chain of a tag already on the remote")
    chsub = chain.add_subparsers(dest="action", required=True)
    run = chsub.add_parser("run", help="run the chain again for <tag>")
    run.add_argument("tag")
    pick = run.add_mutually_exclusive_group()
    pick.add_argument("--from", dest="start", metavar="NAME", help="start at NAME; earlier connectors feed their saved results")
    pick.add_argument("--only", metavar="NAME", help="run only NAME, with every other saved result as prior")
    run.add_argument("--dry-run", action="store_true", help="show questions; never call run")
    _defaults_flag(run)
    status = chsub.add_parser("status", help="show the saved state and review jobs of <tag>")
    status.add_argument("tag")
    status.add_argument("--json", action="store_true", help="print the saved run, results included, as one JSON object")

    hook = sub.add_parser("hook", help="add a pre-push hook (shell command) to this project")
    hsub = hook.add_subparsers(dest="action", required=True)
    hadd = hsub.add_parser("add")
    hadd.add_argument("--when", choices=("before", "after"), required=True)
    src = hadd.add_mutually_exclusive_group(required=True)
    src.add_argument("--cmd", help="shell command")
    src.add_argument("--url", help="https URL of a script to download and run")
    hadd.add_argument("--default", choices=("y", "n"), default="y", help="answer taken on Enter or with --defaults")
    hadd.add_argument("--team", action="store_true", help=f"write to {TEAM_NAME} instead of {LOCAL_NAME}")

    upd = sub.add_parser(
        "update",
        help="update release-cli (from any directory); asks only new config keys",
        description="Clone installs: pull the release-cli clone (source.toml or the uv receipt), reinstall with uv, ask "
        "only new or changed global config keys. Homebrew or `uv tool install git+...` installs: print the upgrade "
        "command and ask only the new config keys. Built-in connectors update with it; connectors installed from a URL "
        "stay on their SHA. Never rewrites connectors.toml or project .release files.",
    )
    _defaults_flag(upd)
    upd.add_argument("--config-only", action="store_true", help=argparse.SUPPRESS)
    upd.add_argument("--after-install", metavar="CLONE", help=argparse.SUPPRESS)

    st = sub.add_parser("status", help="version, open RC, last tag, branch vs origin, and the last tag's connectors")
    st.add_argument("--json", action="store_true", help="print one JSON object")
    st.add_argument("--no-fetch", action="store_true", help="compare with origin as last fetched")

    dr = sub.add_parser("doctor", help="check why release would not work here (tools, install, connectors, project); changes nothing")
    dr.add_argument("--json", action="store_true", help="print the checks as a JSON list")
    sec = sub.add_parser("secret", help="keep a token or webhook URL in the OS keychain (never in a config file)")
    sec_sub = sec.add_subparsers(dest="action", required=True)
    sec_set = sec_sub.add_parser("set", help="store a secret; the value is typed hidden, never an argument")
    sec_set.add_argument("name", help="e.g. jira-token")
    sec_rm = sec_sub.add_parser("rm", help="remove a secret")
    sec_rm.add_argument("name")
    sec_sub.add_parser("ls", help="list secret names (never values)")
    hist = sub.add_parser("history", help="releases of this repo, newest first, with what each connector did")
    hist.add_argument("--limit", type=int, default=10, metavar="N", help="how many releases to show (default 10)")
    hist.add_argument("--finals", action="store_true", help="finals only, no release candidates")
    hist.add_argument("--json", action="store_true", help="print one JSON object")

    undo = sub.add_parser("undo", help="delete a pushed release candidate's tags (origin and local) after confirming")
    undo.add_argument("tag", help="the RC tag, in any form of tag_format (default X.Y.Z-rcN or <artifact>-X.Y.Z-rcN)")
    undo.add_argument("--force", action="store_true", help="do not ask for confirmation")

    notes = sub.add_parser("notes", help="release notes (markdown) from the commits since the previous tag")
    notes.add_argument("tag", nargs="?", help="default: the latest version tag")

    hot = sub.add_parser("hotfix", help="branch hotfix/X.Y.Z+1 from the released tag X.Y.Z; `release -rc` there ships the patch")
    hot.add_argument("tag", help="the released final tag, in any form of tag_format (default X.Y.Z or <artifact>-X.Y.Z)")

    edit = sub.add_parser("edit", help="edit hooks, connectors, order, and connector config (interactive without args)")
    edit.add_argument("words", nargs=argparse.REMAINDER, help="one editor command, e.g. `config set platform-deploy jira_project_key DEMO`")
    return parser


def main(argv: list[str]) -> None:
    ns = build_parser().parse_args(argv)
    try:
        if ns.command == "connector":
            {"add": lambda: connector_add(ns.target, defaults=ns.defaults), "ls": connector_ls,
             "update": lambda: connector_update(ns.name, defaults=ns.defaults), "remove": lambda: connector_remove(ns.name)}[ns.action]()
        elif ns.command == "connectors":
            if ns.action == "run":
                connectors_run(ns.tag, start=ns.start, only=ns.only, defaults=ns.defaults, dry_run=ns.dry_run)
            else:
                connectors_status(ns.tag, as_json=ns.json)
        elif ns.command == "update":
            update_command(ns)
        elif ns.command == "status":
            status(Path.cwd(), as_json=ns.json, fetch=not ns.no_fetch)
        elif ns.command == "doctor":
            doctor.main_exit(Path.cwd(), as_json=ns.json)
        elif ns.command == "secret":
            secret_command(ns)
        elif ns.command == "history":
            history(Path.cwd(), limit=ns.limit, finals=ns.finals, as_json=ns.json)
        elif ns.command == "undo":
            undo(Path.cwd(), ns.tag, force=ns.force)
        elif ns.command == "notes":
            notes(Path.cwd(), ns.tag)
        elif ns.command == "hotfix":
            hotfix.hotfix(Path.cwd(), ns.tag)
        elif ns.command == "hook":
            hook_add(Path.cwd(), when=ns.when, cmd=ns.cmd, url=ns.url, default=ns.default == "y", team=ns.team)
        else:
            edit(Path.cwd(), ns.words)
    except (cx.ConnectorError, ConfigError, gitops.GitError, prompts.PromptError, update.UpdateError, secret_store.SecretError) as exc:
        fail(str(exc))
    except EOFError:
        fail("no answer (stdin closed); run from a terminal or with --defaults")


# ---------- secret ----------


def secret_command(ns: argparse.Namespace) -> None:
    """set|rm|ls. Prints names and outcomes only; a value is read with getpass and never echoed."""
    if ns.action == "ls":
        for name in secret_store.names():
            print(name)
        return
    secret_store.check_name(ns.name)
    if ns.action == "rm":
        if not secret_store.rm(ns.name):
            fail(f"no secret named {ns.name}")
        info(f"removed {ns.name}")
        return
    value = getpass.getpass(f"{ns.name}: ")
    where = secret_store.set_(ns.name, value.strip())
    info(f"stored {ns.name} in the {where}")


# ---------- update ----------


def update_command(ns: argparse.Namespace) -> None:
    if ns.after_install:
        after_install(Path(ns.after_install), defaults=ns.defaults or not sys.stdin.isatty())
    elif ns.config_only:
        asked = update.ensure_config(defaults=ns.defaults, log=info)
        info(f"config saved: {', '.join(asked)}" if asked else "config: nothing new to ask")
        _add_cursor_review_if_just_enabled(asked)
    else:
        _add_cursor_review_if_just_enabled(update.update(defaults=ns.defaults, log=info))


def _add_cursor_review_if_just_enabled(asked: list[str]) -> None:
    """Homebrew and uv installs never run install.sh, so a yes to cursor-review here also installs its connector."""
    if "cursor-review.notify" not in asked or cx.load_release_toml().get("cursor-review", {}).get("notify") is not True:
        return
    if "cursor-review" not in cx.load_global()["connectors"]:
        connector_add("cursor-review", defaults=True)


def after_install(root: Path, *, defaults: bool, ask: prompts.Ask = input) -> None:
    """install.sh: remember the clone; offer cursor-review only on first install (notify unset); then new keys."""
    if update.register_source(root) is None:
        warn(f"{root} is not a git clone; `release update` will not find it (reinstall from {update.INSTALL_URL})")
    data = cx.load_release_toml()
    if "notify" not in data.get("cursor-review", {}):
        enable = prompts.ask_bool(
            "Enable cursor-review (a Cursor chat 10 min after a deploy; next it asks where that chat opens)?",
            False,
            defaults=defaults,
            ask=ask,
        )
        data.setdefault("cursor-review", {})["notify"] = enable
        cx.save_release_toml(data)
        if enable and "cursor-review" not in cx.load_global()["connectors"]:
            connector_add("cursor-review", defaults=True)
        elif not enable:
            info("cursor-review off. Enable later: release connector add cursor-review")
    update.ensure_config(defaults=defaults, ask=ask, log=info)


# ---------- connector install ----------


def split_target(target: str) -> tuple[str, str]:
    match = GITHUB_URL.match(target.strip())
    if not match:
        raise cx.ConnectorError(f"expected https://github.com/org/repo[@ref], got {target!r}")
    return match.group(1), match.group(2) or ""


def _norm_url(url: str) -> str:
    url = url.strip().lower().removeprefix("git+").rstrip("/")
    return url[:-4] if url.endswith(".git") else url


def _run(args: list[str]) -> str:
    proc = subprocess.run(args, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise cx.ConnectorError(f"{' '.join(args[:3])} failed: {(proc.stderr or proc.stdout).strip()}")
    return proc.stdout


def resolve_sha(url: str, ref: str) -> str:
    if SHA_RE.match(ref):
        return ref
    lines = [line.split("\t") for line in _run(["git", "ls-remote", url, ref or "HEAD"]).splitlines() if "\t" in line]
    if not lines:
        raise cx.ConnectorError(f"ref {ref or 'HEAD'!r} not found in {url}")
    for suffix in ("^{}", ""):
        for sha, name in lines:
            if name in (f"refs/tags/{ref}{suffix}",) or (not suffix and name in (f"refs/heads/{ref}", "HEAD")):
                return sha
    return lines[0][0]


def install(url: str, sha: str) -> list[dict[str, str]]:
    uv = shutil.which("uv")
    if uv is None:
        raise cx.ConnectorError(f"uv is required to install a connector from a URL: {update.uv_install_hint()}")
    if not cx.env_python().is_file():
        _run([uv, "venv", str(cx.env_dir())])
    _run([uv, "pip", "install", "--python", str(cx.env_python()), "--reinstall", f"git+{url}@{sha}"])
    found = json.loads(_run([str(cx.env_python()), "-c", DISCOVER]))
    return [ep for ep in found if _norm_url(ep["url"]) == _norm_url(url)]


def _ask_position(name: str, size: int, *, defaults: bool, ask: prompts.Ask, default: int | None = None) -> int:
    while True:
        raw = prompts.ask_text(f"Position of {name} in the order (1-{size + 1})", str(default or size + 1), defaults=defaults, ask=ask)
        if raw.isdigit() and 1 <= int(raw) <= size + 1:
            return int(raw) - 1


def register(
    g: dict[str, Any],
    names: list[str],
    base: dict[str, Any],
    *,
    break_default: bool,
    defaults: bool,
    ask: prompts.Ask = input,
    position: int | None = None,
) -> list[str]:
    """Add or refresh connectors in the global config. Existing ones keep their position and flags.

    `position` (1-based) is the default offered for a new connector; the end of the order otherwise.
    """
    added: list[str] = []
    for name in names:
        cx.check_name(name)
        entry = g["connectors"].get(name)
        if entry is not None:
            if entry.get("source", "") != base.get("source", ""):
                raise cx.ConnectorError(f"{name} is already installed from {entry.get('source') or 'built-in'}; remove it first")
            entry.update(base)
            continue
        pos = _ask_position(name, len(g["order"]), defaults=defaults, ask=ask, default=position)
        boe = prompts.ask_bool(f"break_on_error for {name} (stop the chain when it fails)?", break_default, defaults=defaults, ask=ask)
        enabled = prompts.ask_bool(f"Enable {name}?", True, defaults=defaults, ask=ask)
        g["connectors"][name] = {**base, "enabled": enabled, "break_on_error": boe}
        g["order"] = [n for n in g["order"] if n != name]
        g["order"].insert(pos, name)
        added.append(name)
    return added


def _jira_url_error(raw: str) -> str | None:
    """The rule `jira_connector.client` applies, checked at the prompt instead of at the first release."""
    try:
        url = urlparse(raw)
        host = url.hostname
    except ValueError:
        host = None
    if host and (url.scheme == "https" or (url.scheme == "http" and host in jira_connector.LOCAL_HOSTS)):
        return None
    return "enter an https:// URL (http only on localhost)"


JIRA_SETTINGS = (
    ("base_url", "Jira site URL (e.g. https://your-site.atlassian.net)", _jira_url_error),
    ("email", "Email of your Jira account", lambda _v: None),
)


def _setup_jira(*, defaults: bool, ask: prompts.Ask) -> None:
    """Ask for what `[jira]` in release.toml lacks. The token is never asked here: only the command that stores it."""
    data = cx.load_release_toml()
    table = data.get("jira", {})
    if not isinstance(table, dict):
        raise ConfigError(f"{cx.release_toml_path()}: [jira] must be a table")
    missing = [s for s in JIRA_SETTINGS if not str(table.get(s[0]) or "").strip()]
    try:
        while missing and not defaults:
            key, question, validate = missing[0]
            data.setdefault("jira", {})[key] = prompts.ask_text(question, ask=ask, validate=validate)
            cx.save_release_toml(data)  # each answer is kept, also when stdin closes before the next one
            info(f"jira.{key} saved in {cx.release_toml_path()}")
            missing.pop(0)
    except EOFError:
        pass
    if missing:
        warn(f"jira: {' and '.join(s[0] for s in missing)} not set; add under [jira] in {cx.release_toml_path()}")
    try:
        token = secret_store.get(jira_connector.TOKEN_SECRET)
    except secret_store.SecretError:
        token = None
    if not token:
        info(f"jira: store the API token with: release secret set {jira_connector.TOKEN_SECRET}")


def connector_add(target: str, *, defaults: bool, ask: prompts.Ask = input) -> None:
    g = cx.load_global()
    if target in cx.BUILTINS:
        base: dict[str, Any] = {"builtin": True}
        if target not in g["connectors"] and target in cx.BUILTIN_CONFIG:
            base["config"] = dict(cx.BUILTIN_CONFIG[target])
        # jira gates the deploy: it goes before the first deploy connector, and a failure must stop the chain
        deploy = next((i for i, n in enumerate(g["order"]) if "deploy" in n), None) if target == "jira" else None
        position = None if deploy is None else deploy + 1
        register(g, [target], base, break_default=target == "jira", defaults=defaults, ask=ask, position=position)
        cx.save_global(g)
        info(f"{target}: built in, order {g['order'].index(target) + 1}")
        if target == "jira":
            _setup_jira(defaults=defaults, ask=ask)
        return
    url, ref = split_target(target)
    sha = resolve_sha(url, ref)
    info(f"installing {url}@{sha[:12]} into {cx.env_dir()}")
    eps = install(url, sha)
    if not eps:
        raise cx.ConnectorError(f"{url} installs no `release.connectors` entry points")
    base = {"source": url, "ref": ref, "sha": sha, "dist": eps[0]["dist"]}
    names = [ep["name"] for ep in eps]
    added = register(g, names, base, break_default=True, defaults=defaults, ask=ask)
    for name in names:
        g["connectors"][name]["entry_point"] = name
    cx.save_global(g)
    for name in names:
        state = "added" if name in added else "updated (order kept)"
        info(f"{name}: {state}, sha {sha[:12]}, order {g['order'].index(name) + 1}")


def connector_update(name: str, *, defaults: bool) -> None:
    entry = cx.load_global()["connectors"].get(name)
    if entry is None:
        raise cx.ConnectorError(f"unknown connector {name!r}")
    if entry.get("builtin"):
        info(f"{name} is built in; it updates with `release update`")
        return
    if not entry.get("source"):
        info(f"{name} is not installed from a URL; nothing to update")
        return
    connector_add(entry["source"] + (f"@{entry['ref']}" if entry.get("ref") else ""), defaults=defaults)


def connector_remove(name: str) -> None:
    g = cx.load_global()
    entry = g["connectors"].pop(name, None)
    if entry is None:
        raise cx.ConnectorError(f"unknown connector {name!r}")
    g["order"] = [n for n in g["order"] if n != name]
    cx.save_global(g)
    dist = entry.get("dist")
    still_used = any(e.get("dist") == dist for e in g["connectors"].values())
    uv = shutil.which("uv")
    if dist and not still_used and uv and cx.env_python().is_file():
        subprocess.run([uv, "pip", "uninstall", "--python", str(cx.env_python()), dist], capture_output=True, check=False)
    info(f"removed {name}")


def connector_ls() -> None:
    g = cx.load_global()
    cfg = _project_or_none(Path.cwd())
    conns = cx.resolve(g, cfg.connectors if cfg else {}, warn=warn)
    if not conns:
        info("no connectors installed. add one: release connector add https://github.com/org/repo")
        return
    for idx, conn in enumerate(conns, start=1):
        entry = g["connectors"][conn.name]
        where = "built-in" if entry.get("builtin") else entry.get("source", " ".join(conn.command))
        ref = f"@{entry['ref']}" if entry.get("ref") else ""
        sha = f" sha={entry['sha'][:12]}" if entry.get("sha") else ""
        info(
            f"{idx}. {conn.name}  enabled={'yes' if conn.enabled else 'no'} ({conn.origin['enabled']})  "
            f"break_on_error={'yes' if conn.break_on_error else 'no'}{sha}  {where}{ref}"
        )


# ---------- post-push chain ----------


def _project_or_none(cwd: Path) -> Config | None:
    try:
        return load(cwd)
    except ConfigError:
        return None


def _prior_from(saved: dict[str, Any], names: list[str]) -> dict[str, Any]:
    return {n: {k: saved[n].get(k) for k in ("status", "result", "error", "job_id")} for n in names if n in saved}


def post_push(
    cwd: Path,
    cfg: Config,
    release_version: str,
    sha: str,
    *,
    defaults: bool,
    dry_run: bool,
    start: str | None = None,
    only: str | None = None,
    ask: prompts.Ask = input,
    report: dict[str, Any] | None = None,
    view: View | None = None,
) -> bool:
    """The post-push phase. Returns False when a connector failed. Never resets or deletes tags."""
    view = view or PlainView()
    conns = cx.resolve(cx.load_global(), cfg.connectors, warn=view.warn)
    if not conns:
        view.info("CONNECTORS: none")
        view.chain_finished(True)  # a live view prints its closing here: no chain will run
        return True
    context = cx.build_context(cwd, gitops.remote_url(), cfg.tags, release_version, sha)
    conns = cx.rc_order(conns, context, log=view.info)
    state = cx.load_state(context["repo"], context["tag"]) or cx.new_state(context)
    state.update({k: v for k, v in context.items() if k != "protocol"})
    saved = state.setdefault("connectors", {})
    names = [c.name for c in conns]
    for picked in (start, only):
        if picked is not None and picked not in names:
            raise cx.ConnectorError(f"unknown connector {picked!r}; installed: {', '.join(names)}")
    selected, prior = conns, {}
    if only:
        selected = [c for c in conns if c.name == only]
        selected[0].enabled = True
        prior = _prior_from(saved, [n for n in names if n != only])
    elif start:
        idx = names.index(start)
        selected = conns[idx:]
        prior = _prior_from(saved, names[:idx])
    return cx.run_chain(
        context, selected, state=state, prior=prior, cwd=cwd, project=dict(cfg.connectors),
        defaults=defaults, dry_run=dry_run, view=view, ask=ask, report=report,
    )


def release_version_of(tag: str, artifact: str, formats: tuple[str, ...] | None = None) -> str:
    """The version a tag names, given in any configured form (default: X.Y.Z or <artifact>-X.Y.Z)."""
    scheme = TagScheme(formats or DEFAULT, artifact)
    version = scheme.version_of(tag)
    if version is None:
        raise cx.ConnectorError(f"{tag} is not a release tag of {artifact} (expected {' or '.join(scheme.formats)})")
    if parse(version).snapshot:
        raise cx.ConnectorError(f"{tag} is a SNAPSHOT, not a release tag")
    return version


def _version_and_primary(cfg: Config, tag: str) -> tuple[str, str]:
    version = release_version_of(tag, cfg.artifact, cfg.tag_format)
    return version, cfg.tags.primary(version)


def _require_project(cwd: Path) -> Config:
    cfg = load(cwd)
    if cfg is None:
        raise ConfigError("no .release or release.toml here; run `release --init`")
    return cfg


def connectors_run(tag: str, *, start: str | None, only: str | None, defaults: bool, dry_run: bool) -> None:
    cwd = Path.cwd()
    cfg = _require_project(cwd)
    version, primary = _version_and_primary(cfg, tag)
    gitops.current_repo()
    if not gitops.remote_tag_exists(tag):
        raise cx.ConnectorError(f"tag {tag} is not on origin; connectors only run for pushed tags")
    if not gitops.tag_exists_local(tag):
        gitops.fetch_tag(tag)
    view = choose(stdout=sys.stdout, stderr=sys.stderr, env=os.environ, dry_run=dry_run)
    try:
        try:
            ok = post_push(
                cwd, cfg, version, gitops.tag_commit(tag), defaults=defaults, dry_run=dry_run, start=start, only=only, view=view
            )
        except (cx.ChainInterrupted, KeyboardInterrupt):
            view.interrupted(f"interrupted. the tag stays. {interrupted_hint(cwd, primary)}")
            raise SystemExit(130) from None
    finally:
        view.close()
    if not ok:
        view.release_failed(f"a connector did not finish for {primary}; the tag stays. see: release connectors status {primary}")


def interrupted_hint(cwd: Path, tag: str) -> str:
    """After Ctrl-C: the status when a connector has a saved run, else the command that runs them all."""
    try:
        state = cx.load_state(cx.repo_name(gitops.remote_url(), cwd), tag)
    except (cx.ConnectorError, gitops.GitError):
        state = None
    if state and state.get("connectors"):
        return f"see: release connectors status {tag}"
    return f"no connector ran yet; run them: release connectors run {tag}"


def connectors_status(tag: str, *, as_json: bool = False) -> None:
    cwd = Path.cwd()
    cfg = _require_project(cwd)
    _version, version = _version_and_primary(cfg, tag)  # runs are saved under the primary tag
    repo = cx.repo_name(gitops.remote_url(), cwd)
    state = cx.load_state(repo, version)
    if as_json:
        saved = (state or {}).get("connectors", {})
        data = {
            "repo": repo,
            "tag": version,
            "state_file": None if state is None else str(cx.state_path(repo, version)),
            "connectors": {
                name: entry | ({"resume": cx.resume_hint(version, name)} if entry.get("status") != "ok" else {})
                for name, entry in saved.items()
            },
        }
        print(json.dumps(data, indent=2))
        return
    if state is None:
        info(f"no connector runs saved for {repo} {version}")
    else:
        info(f"{repo} {version} ({cx.state_path(repo, version)})")
        for name, entry in state.get("connectors", {}).items():
            job = f" job_id={entry['job_id']}" if entry.get("job_id") else ""
            err = f" - {entry['error']}" if entry.get("error") else ""
            info(f"  {name}: {entry['status']}{job} at {entry.get('updated_at', '?')}{err}")
            if entry["status"] != "ok":
                info(f"    resume: {cx.resume_hint(version, name)}")
    for job in cursor_review.list_jobs(repo, version):
        alive = "alive" if cursor_review.pid_alive(job.get("pid")) else "not running"
        info(f"  review job: {job['status']} target {job['target_at']} pid {job.get('pid')} ({alive}) output {job['output']}")


# ---------- status / undo / notes ----------


def status_data(cwd: Path, *, fetch: bool) -> dict[str, Any]:
    cfg = _require_project(cwd)
    try:
        version = adapters.get(cfg.tool).read(cwd, cfg).version
        current = parse(version)
    except (AdapterError, PlanError) as exc:
        raise ConfigError(str(exc)) from exc
    repo = gitops.current_repo()
    data: dict[str, Any] = {
        "tool": cfg.tool,
        "artifact": cfg.artifact,
        "version": version,
        "rc_open": current.rc is not None,
        "branch": repo.branch,
        "dirty": bool(gitops.porcelain()),
        "origin": None,
        "last_tag": github_release.latest_tag(gitops.tags(), cfg.tags),
        "connectors": {},
    }
    try:
        if fetch:
            gitops.fetch_branch(repo.branch)
        data["origin"] = {"behind": gitops.behind(repo.branch), "ahead": gitops.ahead(repo.branch)}
    except gitops.GitError as exc:
        data["origin"] = {"error": str(exc)}
    if data["last_tag"]:
        state = cx.load_state(cx.repo_name(gitops.remote_url(), cwd), data["last_tag"]) or {}
        data["connectors"] = {name: entry.get("status") for name, entry in state.get("connectors", {}).items()}
    return data


def status(cwd: Path, *, as_json: bool, fetch: bool) -> None:
    data = status_data(cwd, fetch=fetch)
    if as_json:
        print(json.dumps(data, indent=2))
        return
    origin = data["origin"]
    if "error" in origin:
        sync = f"origin unreachable ({origin['error']})"
    elif origin["behind"]:
        sync = f"{origin['behind']} behind, {origin['ahead']} ahead of origin: pull before releasing"
    else:
        sync = f"up to date with origin ({origin['ahead']} ahead)" if origin["ahead"] else "up to date with origin"
    info(f"{data['artifact']} ({data['tool']}) {data['version']}")
    info(f"release candidate open: {'yes (release -rc increments it, release -fv finalizes)' if data['rc_open'] else 'no'}")
    info(f"branch: {data['branch']}{' (uncommitted changes)' if data['dirty'] else ''}, {sync}")
    info(f"last tag: {data['last_tag'] or 'none'}")
    for name, state in data["connectors"].items():
        info(f"  {name}: {state}")


def history_data(cwd: Path, *, limit: int, finals: bool) -> dict[str, Any]:
    """Version tags newest first, each joined with the connector runs saved on this machine. Read-only."""
    if limit < 1:
        raise ConfigError("--limit must be at least 1")
    cfg = load(cwd)
    scheme = cfg.tags if cfg else TagScheme()
    gitops.current_repo()
    repo = cx.repo_name(gitops.remote_url(), cwd)
    versions = [(github_release._key(v), tag, v) for tag in gitops.tags() if (v := github_release._plain(tag, scheme)) is not None]
    versions = [item for item in versions if not (finals and item[2].rc is not None)]
    releases = []
    for _, tag, version in sorted(versions, reverse=True)[:limit]:
        state = cx.load_state(repo, tag)
        runs = None
        if state is not None:
            runs = {
                name: {key: entry.get(key) for key in ("status", "updated_at", "error")}
                | ({"resume": cx.resume_hint(tag, name)} if entry.get("status") != "ok" else {})
                for name, entry in state.get("connectors", {}).items()
            }
        releases.append(
            {"version": tag, "final": version.rc is None, "date": gitops.tag_date(tag), "commit": gitops.tag_commit(tag), "connectors": runs}
        )
    return {"repo": repo, "releases": releases}


def history(cwd: Path, *, limit: int, finals: bool, as_json: bool) -> None:
    data = history_data(cwd, limit=limit, finals=finals)
    if as_json:
        print(json.dumps(data, indent=2))
        return
    if not data["releases"]:
        info(f"no {'final ' if finals else ''}version tags in {data['repo']}")
        return
    for rel in data["releases"]:
        info(f"{rel['version']}  {rel['date'][:10]}  {rel['commit'][:7]}{'' if rel['final'] else '  (rc)'}")
        if rel["connectors"] is None:
            info("  no connector runs on this machine")
        for name, entry in (rel["connectors"] or {}).items():
            err = f" - {entry['error']}" if entry.get("error") else ""
            info(f"  {name}: {entry['status']} at {entry.get('updated_at') or '?'}{err}")
            if "resume" in entry:
                info(f"    resume: {entry['resume']}")


def undo(cwd: Path, tag: str, *, force: bool, ask: prompts.Ask = input) -> None:
    """Delete a pushed RC's tags (every configured form). The version commits stay: the next `release -rc` takes the next number."""
    cfg = _require_project(cwd)
    version, primary = _version_and_primary(cfg, tag)
    if parse(version).rc is None:
        raise cx.ConnectorError(f"{version} is a final release; only release candidates can be undone")
    gitops.current_repo()
    tags = cfg.tags.render(version)
    remote = [t for t in tags if gitops.remote_tag_exists(t)]
    local = [t for t in tags if gitops.tag_exists_local(t)]
    if not remote and not local:
        raise cx.ConnectorError(f"no tags {', '.join(tags)} on origin or locally")
    info(f"undo {version}: delete {', '.join(remote) or 'nothing'} on origin and {', '.join(local) or 'nothing'} locally")
    info("the version commits stay; the next `release -rc` creates the next candidate number")
    if not force and not prompts.ask_bool(f"Delete the tags of {version}? This cannot be undone", False, ask=ask):
        info("nothing deleted")
        return
    if remote:
        gitops.delete_remote_tags(remote)
    for name in local:
        gitops.delete_local_tag(name)
    repo = cx.repo_name(gitops.remote_url(), cwd)
    if cursor_review.cancel(repo, primary):
        info("cancelled the pending cursor-review")
    cx.state_path(repo, primary).unlink(missing_ok=True)
    try:
        logs = cx.run_dir_path(repo, primary)
    except ValueError as exc:
        warn(f"not deleting the run folder: {exc}")
    else:
        shutil.rmtree(logs, ignore_errors=True)
        if logs.exists():
            warn(f"could not delete {logs}; remove it yourself")
    info(f"deleted the tags of {version}. if a GitHub Release or a deploy was made from it, remove that too (e.g. gh release delete {primary})")


def notes(cwd: Path, tag: str | None) -> None:
    cfg = load(cwd)
    scheme = cfg.tags if cfg else TagScheme()
    if tag is None:
        tag = github_release.latest_tag(gitops.tags(), scheme)
        if tag is None:
            raise cx.ConnectorError("no version tags yet")
    elif cfg:
        tag = _version_and_primary(cfg, tag)[1]
    try:
        print(github_release.release_notes(cwd, tag, scheme))
    except github_release.NotesError as exc:
        raise cx.ConnectorError(str(exc)) from exc


# ---------- hooks ----------


def _download_hook(url: str) -> str:
    if not url.startswith("https://"):
        raise ConfigError("hook --url must be https")
    with urllib.request.urlopen(url, timeout=30) as resp:  # noqa: S310 (https enforced above)
        body = resp.read()
    digest = hashlib.sha256(body).hexdigest()
    name = re.sub(r"[^A-Za-z0-9._-]", "_", url.rstrip("/").rsplit("/", 1)[-1]) or "hook"
    path = cx.data_dir() / "hooks" / f"{digest[:12]}-{name}"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    path.chmod(0o755)
    info(f"downloaded {url} -> {path} (sha256 {digest}). it runs as a shell hook; review it before releasing")
    return shlex.quote(str(path))


def hook_add(cwd: Path, *, when: str, cmd: str | None, url: str | None, default: bool, team: bool) -> None:
    if url and team:
        raise ConfigError("--url hooks are downloaded to this machine; they cannot go in release.toml")
    command = _download_hook(url) if url else (cmd or "").strip()
    if not command:
        raise ConfigError("empty hook command")
    hook: dict[str, Any] = {"when": when, "cmd": command}
    if not default:
        hook["default"] = False
    update_file(cwd, TEAM_NAME if team else LOCAL_NAME, lambda data: data.setdefault("hooks", []).append(hook))
    info(f"hook added ({when}): {command}")


# ---------- edit ----------

EDIT_HELP = """\
commands (values: y/n for flags, '["A", "B"]' in quotes for a list, anything else as text):
  show
  hook add before|after <cmd...>        hook rm <n>        hook move <n> <to>
  hook set <n> when|cmd|enabled|default <value>
  connector add <github-url>[@ref]|cursor-review         connector rm <name>
  connector move <name> <position> [--project]
  connector set <name> enabled|break_on_error <y|n> [--project]
  config set <name> <key> <value> [--team]    per-project value (.release, or release.toml with --team)
  config unset <name> <key> [--team]
  config share <name> <key>                   copy a .release value to release.toml
  global set <name> <key> <value>             connector config in ~/.config/release/connectors.toml
  help | quit"""


def _flag(value: str) -> bool:
    low = value.lower()
    if low in ("y", "yes", "true", "on"):
        return True
    if low in ("n", "no", "false", "off"):
        return False
    raise ConfigError(f"expected y/n, got {value!r}")


def _scalar(value: str) -> Any:
    """true/false become bools and a JSON array of strings a list; anything else is kept as typed."""
    try:
        parsed = json.loads(value)
    except ValueError:
        parsed = None
    if isinstance(parsed, list) and all(isinstance(v, str) for v in parsed):
        return parsed
    return {"true": True, "false": False}.get(value.lower(), value)


def _refuse_list(name: str, key: str, value: Any) -> None:
    """Keys release-cli itself reads as one value."""
    if not isinstance(value, list):
        return
    registry = any(k.table == name and k.name == key for k in update.REGISTRY)
    if key == "timeout_seconds" or registry or key in cx.BUILTIN_CONFIG.get(name, {}):
        raise ConfigError(f"{name}.{key} takes one value, not a list")


def show(cwd: Path) -> None:
    team, local = load_layers(cwd)
    merged = load(cwd)
    hooks_src = LOCAL_NAME if local and local.hooks_explicit else TEAM_NAME
    info(f"HOOKS (pre-push, {hooks_src})")
    for idx, hook in enumerate(merged.hooks if merged else (), start=1):
        flags = f"{'on' if hook.enabled else 'off'}, default {'y' if hook.default else 'n'}"
        info(f"  {idx}. {hook.when:<6} [{flags}] {hook.cmd}")
    g = cx.load_global()
    conns = cx.resolve(g, merged.connectors if merged else {}, warn=warn)
    info(f"CONNECTORS (post-push, {cx.global_path()})")
    for idx, conn in enumerate(conns, start=1):
        info(
            f"  {idx}. {conn.name} (order: {conn.origin['order']})  enabled={'y' if conn.enabled else 'n'} ({conn.origin['enabled']})"
            f"  break_on_error={'y' if conn.break_on_error else 'n'} (global)"
        )
        registry = cx.load_release_toml().get(conn.name, {})
        values: dict[str, tuple[Any, str]] = {k: (v, "~/.config/release/release.toml") for k, v in registry.items()}
        values.update({k: (v, "connectors.toml") for k, v in g["connectors"][conn.name].get("config", {}).items()})
        for layer, label in ((team, TEAM_NAME), (local, LOCAL_NAME)):
            for k, v in (layer.connectors.get(conn.name, {}) if layer else {}).items():
                values[k] = (v, label)
        for key, (value, label) in values.items():
            info(f"       {key} = {json.dumps(value)} ({label})")


def _project_lists(cwd: Path, change) -> None:
    def apply(data: dict[str, Any]) -> None:
        change(data.setdefault("connectors", {}))

    update_file(cwd, LOCAL_NAME, apply)


def edit_command(cwd: Path, words: list[str], *, ask: prompts.Ask = input) -> None:
    project = "--project" in words
    team = "--team" in words
    words = [w for w in words if w not in ("--project", "--team")]
    head = words[:2]
    if not words or words == ["show"]:
        show(cwd)
    elif words == ["help"]:
        info(EDIT_HELP)
    elif head == ["hook", "add"] and len(words) >= 4 and words[2] in ("before", "after"):
        hook_add(cwd, when=words[2], cmd=" ".join(words[3:]), url=None, default=True, team=team)
    elif head == ["hook", "rm"] and len(words) == 3:
        _edit_hooks(cwd, team, lambda hooks: hooks.pop(_index(words[2], hooks)))
    elif head == ["hook", "move"] and len(words) == 4:
        _edit_hooks(cwd, team, lambda hooks: hooks.insert(_index(words[3], hooks + [None]), hooks.pop(_index(words[2], hooks))))
    elif head == ["hook", "set"] and len(words) >= 5 and words[3] in ("when", "cmd", "enabled", "default"):
        key, raw = words[3], " ".join(words[4:])
        value: Any = _flag(raw) if key in ("enabled", "default") else raw
        _edit_hooks(cwd, team, lambda hooks: hooks[_index(words[2], hooks)].__setitem__(key, value))
    elif head == ["connector", "add"] and len(words) == 3:
        connector_add(words[2], defaults=False, ask=ask)
    elif head == ["connector", "rm"] and len(words) == 3:
        connector_remove(words[2])
    elif head == ["connector", "move"] and len(words) == 4:
        _move_connector(cwd, words[2], words[3], project=project)
    elif head == ["connector", "set"] and len(words) == 5 and words[3] in ("enabled", "break_on_error"):
        _set_connector_flag(cwd, words[2], words[3], _flag(words[4]), project=project)
    elif head == ["config", "set"] and len(words) >= 5:
        value = _scalar(" ".join(words[4:]))
        _refuse_list(words[2], words[3], value)
        set_connector_value(cwd, words[2], words[3], value, name=TEAM_NAME if team else LOCAL_NAME)
        info(f"{words[2]}.{words[3]} saved in {TEAM_NAME if team else LOCAL_NAME}")
    elif head == ["config", "unset"] and len(words) == 4:
        update_file(cwd, TEAM_NAME if team else LOCAL_NAME, lambda d: d.get("connectors", {}).get(words[2], {}).pop(words[3], None))
    elif head == ["config", "share"] and len(words) == 4:
        _, local = load_layers(cwd)
        values = local.connectors.get(words[2], {}) if local else {}
        if words[3] not in values:
            raise ConfigError(f"{words[2]}.{words[3]} is not set in {LOCAL_NAME}")
        set_connector_value(cwd, words[2], words[3], values[words[3]], name=TEAM_NAME)
        info(f"{words[2]}.{words[3]} copied to {TEAM_NAME}; commit it to share")
    elif head == ["global", "set"] and len(words) >= 5:
        _global_set(words[2], words[3], _scalar(" ".join(words[4:])))
    else:
        raise ConfigError(f"unknown edit command: {' '.join(words)}. try `help`")


def _index(raw: str, items: list[Any]) -> int:
    if not raw.isdigit() or not 1 <= int(raw) <= len(items):
        raise ConfigError(f"expected a number from 1 to {len(items)}, got {raw!r}")
    return int(raw) - 1


def _edit_hooks(cwd: Path, team: bool, change) -> None:
    update_file(cwd, TEAM_NAME if team else LOCAL_NAME, lambda data: change(data.setdefault("hooks", [])))


def _move_connector(cwd: Path, name: str, raw_pos: str, *, project: bool) -> None:
    g = cx.load_global()
    if name not in g["connectors"]:
        raise cx.ConnectorError(f"unknown connector {name!r}")
    if project:
        merged = load(cwd)
        order = [c.name for c in cx.resolve(g, merged.connectors if merged else {})]
    else:
        order = [c.name for c in cx.resolve(g, {})]
    order.remove(name)
    order.insert(_index(raw_pos, order + [name]), name)
    if project:
        _project_lists(cwd, lambda c: c.__setitem__("order", order))
    else:
        g["order"] = order
        cx.save_global(g)
    info(f"order ({'project' if project else 'global'}): {', '.join(order)}")


def _set_connector_flag(cwd: Path, name: str, key: str, value: bool, *, project: bool) -> None:
    g = cx.load_global()
    if name not in g["connectors"]:
        raise cx.ConnectorError(f"unknown connector {name!r}")
    if not project:
        g["connectors"][name][key] = value
        cx.save_global(g)
        return
    if key != "enabled":
        raise ConfigError("break_on_error is global; the project can override order, enabled, and disabled")

    def change(c: dict[str, Any]) -> None:
        for lst in ("enabled", "disabled"):
            c[lst] = [n for n in c.get(lst, []) if n != name]
        c["enabled" if value else "disabled"].append(name)

    _project_lists(cwd, change)


def _global_set(name: str, key: str, value: Any) -> None:
    _refuse_list(name, key, value)
    if name == "cursor-review" and key == "surface" and value not in cursor_review.SURFACES:
        raise ConfigError(f"surface must be {' or '.join(cursor_review.SURFACES)}, got {value!r}")
    if name == "cursor-review" and key == "open_folder" and str(value).strip() and not Path(str(value)).expanduser().is_dir():
        raise ConfigError(f"{value} is not a directory")
    if any(k.table == name and k.name == key for k in update.REGISTRY):
        data = cx.load_release_toml()
        data.setdefault(name, {})[key] = value
        cx.save_release_toml(data)
        info(f"{name}.{key} saved in {cx.release_toml_path()}")
        return
    g = cx.load_global()
    if name not in g["connectors"]:
        raise cx.ConnectorError(f"unknown connector {name!r}")
    if key == "timeout_seconds":
        try:
            g["connectors"][name][key] = float(value)
        except ValueError as exc:
            raise ConfigError(f"timeout_seconds must be a number of seconds, got {value!r}") from exc
    else:
        g["connectors"][name].setdefault("config", {})[key] = value
    cx.save_global(g)
    if name == "cursor-review" and key == "slack_cloud" and value is True:
        warn(SLACK_WARNING)


def edit(cwd: Path, words: list[str], *, ask: prompts.Ask = input) -> None:
    if words:
        edit_command(cwd, words, ask=ask)
        return
    show(cwd)
    info("type `help` for commands, `quit` to leave")
    while True:
        try:
            line = ask("edit> ").strip()
        except EOFError:
            return
        if line in ("q", "quit", "exit"):
            return
        if not line:
            continue
        try:
            edit_command(cwd, shlex.split(line), ask=ask)
        except (ValueError, cx.ConnectorError, prompts.PromptError, gitops.GitError) as exc:
            # ValueError covers ConfigError and an unbalanced quote from shlex.
            print(f"error: {exc}", file=sys.stderr)
