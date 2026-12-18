"""Run external commands with timeouts and redacted output."""

from __future__ import annotations

import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from .errors import CommandTimeout, ToolMissing
from .security import redact, scrubbed_env

_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


@dataclass
class CommandResult:
    args: list[str]
    returncode: int
    stdout: str
    stderr: str
    seconds: float

    @property
    def ok(self) -> bool:
        return self.returncode == 0

    @property
    def command(self) -> str:
        return redact(" ".join(self.args))


def require_tool(name: str) -> str:
    found = shutil.which(name)
    if not found:
        hint = " Install it from https://docs.astral.sh/uv/." if name.endswith("uv") else ""
        raise ToolMissing(f"'{name}' was not found on PATH.{hint}")
    return found


def run(
    args: list[str],
    cwd: Path,
    timeout: float,
    env: dict[str, str] | None = None,
) -> CommandResult:
    require_tool(args[0])
    start = time.monotonic()
    try:
        proc = subprocess.run(
            args,
            cwd=cwd,
            env=env if env is not None else scrubbed_env(),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise CommandTimeout(
            f"'{redact(' '.join(args[:3]))} ...' did not finish within {timeout:.0f}s. "
            "Raise the timeout with DEPGUARD_RESOLVE_TIMEOUT or DEPGUARD_TEST_TIMEOUT."
        ) from exc
    return CommandResult(
        args=args,
        returncode=proc.returncode,
        stdout=redact(_ANSI.sub("", proc.stdout)),
        stderr=redact(_ANSI.sub("", proc.stderr)),
        seconds=round(time.monotonic() - start, 3),
    )
