"""Run user-configured release hooks: shell commands, before the atomic push."""

from __future__ import annotations

import subprocess

from release_cli import prompts
from release_cli.config import Hook, When
from release_cli.ui import child_stdout
from release_cli.view import PlainView, View


class HookError(RuntimeError):
    pass


def run_command(cmd: str) -> int:
    return subprocess.run(cmd, shell=True, check=False, stdout=child_stdout()).returncode


def question(hook: Hook) -> str:
    if hook.when == "before":
        return f"Would you like to run [{hook.cmd}] before releasing?"
    return f"Would you like to run [{hook.cmd}] after setting version?"


def run_hooks(
    hooks: tuple[Hook, ...],
    when: When,
    *,
    defaults: bool,
    skip: bool,
    dry_run: bool,
    log,
    ask=input,
    view: View | None = None,
) -> None:
    view = view or PlainView()
    for hook in hooks:
        if hook.when != when or not hook.enabled:
            continue
        if dry_run:
            log(f"HOOK {when}: {hook.cmd} [{'y' if hook.default else 'n'}]")
            continue
        with view.paused():
            if skip or not prompts.ask_bool(question(hook), hook.default, defaults=defaults, ask=ask):
                log(f"skipping [{hook.cmd}]")
                continue
            view.hook_started(hook.cmd)
            code = run_command(hook.cmd)
        view.hook_finished(hook.cmd, code == 0)
        if code != 0:
            raise HookError(f"command failed ({code}): {hook.cmd}")
