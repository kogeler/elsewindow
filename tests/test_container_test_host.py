# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""The preparation of a disposable runner, without running any of it."""

from __future__ import annotations

import pytest

from elsewindow import xpra_host
from tools import container_test_host as host


@pytest.mark.parametrize(
    "variables",
    [
        {},
        {"GITHUB_ACTIONS": "true"},
        {"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "self-hosted"},
        {"RUNNER_ENVIRONMENT": "github-hosted"},
    ],
)
def test_no_other_machine_is_changed(
    variables: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("GITHUB_ACTIONS", "RUNNER_ENVIRONMENT"):
        monkeypatch.delenv(name, raising=False)
    for name, value in variables.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(host.sys, "argv", ["container_test_host", "--runtime=lxc"])
    monkeypatch.setattr(
        host.subprocess, "run", lambda *_a, **_o: pytest.fail("a command ran")
    )
    assert host.main() == 2


@pytest.mark.parametrize("architecture", sorted(set(xpra_host.MACHINES.values())))
def test_a_runner_gets_the_client_packages_and_only_the_wanted_runtime(
    architecture: str,
) -> None:
    required, optional = xpra_host.packages("client", architecture)
    podman = host.commands("podman", architecture, docker=True)
    assert any({*required, *optional} <= set(command) for command in podman)
    assert not any("lxd" in part for command in podman for part in command)
    for docker in (False, True):
        lxc = host.commands("lxc", architecture, docker=docker)
        # Docker is a part of GitHub's machines already.
        plain = host.commands("docker", architecture, docker=docker)
        assert lxc[: len(plain)] == plain and len(lxc) > len(plain)
        assert any("iptables" in command for command in lxc) is docker
