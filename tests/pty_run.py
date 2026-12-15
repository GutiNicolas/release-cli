"""Run a command on a pseudo-terminal and return everything it printed (stdout and stderr merged, as a tty does).

Stdlib only (`pty`, `termios`, `fcntl`); POSIX only, so callers skip on Windows. Used by the plain-output goldens and
by the live-view tests.
"""

from __future__ import annotations

import os
import select
import struct
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest

if sys.platform == "win32":  # pragma: no cover - the import below does not exist there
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
    timeout: float = 60.0,
) -> tuple[bytes, int]:
    """Run `argv` with a fixed window and a fixed locale; `env` is added to `FIXED_ENV` and wins over it.

    `stdin` is typed into the terminal right after the start (a newline is not added). Returns (bytes, exit code).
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
    try:
        if stdin:
            os.write(master, stdin)
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                proc.kill()
                raise TimeoutError(f"{argv[0]} did not finish in {timeout}s; so far: {bytes(out)[-300:]!r}")
            ready, _, _ = select.select([master], [], [], min(left, 0.5))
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
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        os.close(master)
    return bytes(out).replace(b"\r\n", b"\n"), code
