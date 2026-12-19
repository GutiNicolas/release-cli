"""Run a command on a pseudo-terminal and return everything it printed (stdout and stderr merged, as a tty does).

Stdlib only (`pty`, `termios`, `fcntl`); POSIX only, so callers skip on Windows. Used by the plain-output goldens and
by the live-view tests.
"""

from __future__ import annotations

import os
import select
import signal
import struct
import subprocess
import time
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest

if os.name == "nt":  # pragma: no cover - the imports below do not exist there
    pytest.skip("a pseudo-terminal needs a POSIX system", allow_module_level=True)

import fcntl
import pty
import termios

ROWS, COLS = 40, 100
FIXED_ENV = {"LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "TERM": "xterm-256color"}


def run_pty(
    argv: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    stdin: bytes = b"",
    rows: int = ROWS,
    cols: int = COLS,
    timeout: float = 30.0,
    sigint_after: tuple[bytes, float] | None = None,
) -> tuple[bytes, int]:
    """Run `argv` with a fixed window and a fixed locale; `env` is added to `FIXED_ENV` and wins over it.

    `stdin` is typed into the terminal right after the start (a newline is not added). Returns (bytes, exit code).
    A run that is not over after `timeout` seconds fails loudly (TimeoutError with what it had printed) and its whole
    process group is killed, so a stray child cannot keep the terminal open and hang the caller.

    `sigint_after=(marker, delay)` sends SIGINT to the whole process group, as Ctrl-C at a terminal does, `delay`
    seconds after `marker` first shows up in the output.
    """
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
    proc = subprocess.Popen(
        list(argv),
        cwd=cwd,
        env={**FIXED_ENV, **env},
        stdin=slave,
        stdout=slave,
        stderr=slave,
        start_new_session=True,
        close_fds=True,
    )
    os.close(slave)
    out = bytearray()
    deadline = time.monotonic() + timeout
    sigint_at: float | None = None
    try:
        if stdin:
            os.write(master, stdin)
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                kill_group(proc)
                raise TimeoutError(f"{argv[0]} did not finish in {timeout}s; so far: {bytes(out)[-300:]!r}")
            ready, _, _ = select.select([master], [], [], min(left, 0.1 if sigint_after else 0.5))
            if sigint_after is not None:
                if sigint_at is None and sigint_after[0] in out:
                    sigint_at = time.monotonic() + sigint_after[1]
                if sigint_at is not None and time.monotonic() >= sigint_at:
                    sigint_after, sigint_at = None, None
                    os.killpg(proc.pid, signal.SIGINT)
            if not ready:
                if proc.poll() is not None:
                    break
                continue
            try:
                chunk = os.read(master, 65536)
            except OSError:  # EIO: the last holder of the slave side closed it
                break
            if not chunk:
                break
            out += chunk
        code = proc.wait(timeout=max(1.0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired as exc:
        kill_group(proc)
        raise TimeoutError(f"{argv[0]} closed the terminal but did not exit in {timeout}s") from exc
    finally:
        kill_group(proc)
        os.close(master)
    return bytes(out).replace(b"\r\n", b"\n"), code


def kill_group(proc: subprocess.Popen[bytes]) -> None:
    """SIGKILL the child's process group (the child leads its own session) and reap the child."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass
