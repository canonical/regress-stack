# Copyright 2026 - Canonical Ltd
# SPDX-License-Identifier: GPL-3.0-only

import re
import subprocess

import pytest

from regress_stack.core import quiet


@pytest.mark.parametrize("stderr_pattern", [None, re.compile("stderr-secret")])
def test_private_command_hides_secrets(caplog, monkeypatch, stderr_pattern):
    def failed(*args, **kwargs):
        raise subprocess.CalledProcessError(
            1, ["mysql", "secret"], "stdout-secret", "stderr-secret"
        )

    monkeypatch.setattr(quiet.subprocess, "run", failed)
    with pytest.raises(quiet.CommandError) as error:
        quiet.run(
            "mysql",
            ["password-secret"],
            input="sql-secret",
            stderr_pattern=stderr_pattern,
        )
    assert "secret" not in str(error.value)
    assert error.value.cmd == ["mysql"]
    assert error.value.stdout is None and error.value.stderr is None
    assert error.value.__context__ is None
    assert error.value.stderr_matched is (stderr_pattern is not None)
    assert "secret" not in caplog.text
