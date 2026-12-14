# Copyright 2026 - Canonical Ltd
# SPDX-License-Identifier: GPL-3.0-only

import subprocess
from unittest.mock import Mock

import pytest

from regress_stack.core import deployment
from regress_stack.modules import ovn


@pytest.mark.parametrize(
    ("stderr", "warns"),
    [
        ("iptables: No chain/target/match by that name.", False),
        ("iptables: failed to load table", True),
    ],
)
def test_postrouting_rule_check_in_explicit_deployment(
    monkeypatch, caplog, stderr, warns
):
    monkeypatch.setattr(deployment, "current", lambda: object())
    runner = Mock(
        side_effect=[
            subprocess.CalledProcessError(
                1, ["iptables-legacy", "--check"], stderr=f"{stderr} stderr-secret"
            ),
            subprocess.CompletedProcess(args=[], returncode=0, stdout=""),
        ],
    )
    monkeypatch.setattr(subprocess, "run", runner)

    ovn._add_iptable_postrouting_rule("192.0.2.0/24", "ovn-external-bridge")

    check, append = (call.args[0] for call in runner.call_args_list)
    assert check[:3] == ["iptables-legacy", "--check", "POSTROUTING"]
    assert append == ["iptables-legacy", "--append", *check[2:]]
    assert ("Failed to lookup postrouting iptable rule" in caplog.text) is warns
    assert "stderr-secret" not in caplog.text
