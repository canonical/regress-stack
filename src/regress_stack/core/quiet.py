# Copyright 2026 - Canonical Ltd
# SPDX-License-Identifier: GPL-3.0-only

"""Run local commands without exposing arguments, input, or output."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import os
from pathlib import Path
import re
import subprocess


class CommandError(subprocess.CalledProcessError):
    """A subprocess failure with no raw input or output."""

    stderr_matched: bool = False


def run(
    command: str,
    args: Sequence[str] = (),
    *,
    input: str | None = None,
    env: Mapping[str, str] | None = None,
    cwd: str | os.PathLike[str] | None = None,
    timeout: float | None = 120,
    stderr_pattern: re.Pattern[str] | None = None,
) -> str:
    """Run locally without logging arguments, stdin, or command output.

    SQL, service configuration, and errors may contain credentials. A caller
    can classify stderr with a pattern. Only the match result is retained.
    """
    try:
        result = subprocess.run(
            [command, *args],
            input=input,
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
            timeout=timeout,
            cwd=cwd,
        )
    except subprocess.CalledProcessError as error:
        failure = CommandError(error.returncode, [Path(command).name])
        if stderr_pattern is not None:
            failure.stderr_matched = bool(stderr_pattern.search(error.stderr or ""))
    except FileNotFoundError:
        raise FileNotFoundError(
            f"Local executable {Path(command).name} was not found"
        ) from None
    except (subprocess.TimeoutExpired, OSError):
        raise RuntimeError(
            f"Local {Path(command).name} command failed; sensitive output suppressed"
        ) from None
    else:
        return result.stdout
    # Raise outside the handler so the raw subprocess error is not chained.
    raise failure
