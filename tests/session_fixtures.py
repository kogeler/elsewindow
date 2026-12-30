# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""A fast, fully local session configuration shared by session tests."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from ssh_wrapper.connection import ConnectionSpec

from elsewindow import xpra_host
from elsewindow.config import DEFAULT_CLIPBOARD_POLICY, XpraConfig
from elsewindow.live_config import DEFAULT_ENCODING_PROFILE, load_network_profiles


def session_config(tmp_path: Path) -> XpraConfig:
    executable = tmp_path / "executable"
    executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    executable.chmod(0o755)
    return XpraConfig(
        connection=ConnectionSpec.from_alias("workstation"),
        application=("spotify", "--profile", "value with spaces", "semi;colon"),
        encoding_profile=DEFAULT_ENCODING_PROFILE,
        network_profile=load_network_profiles()[0],
        clipboard=DEFAULT_CLIPBOARD_POLICY,
        connect_timeout=2,
        ready_timeout=0.2,
        probe_timeout=0.1,
        poll_interval=0.01,
        heartbeat_interval=0.05,
        lease_timeout=0.2,
        grace_timeout=0.05,
        ssh_path=executable,
        false_path=executable,
        xpra_path=executable,
    )


def write_build(
    path: Path,
    version: str = "8.0-r1-1",
    system: str = "debian-13",
    architecture: str = "amd64",
    *,
    script: str = "exit 0",
) -> bytes:
    """Write a runnable file with the trailer of the fork's launcher."""
    name = f"xpra-{version}-{system}-{architecture}"
    manifest = {"scie": {"lift": {"name": name, "files": []}, "jump": {"size": 1}}}
    content = (
        f"#!/bin/sh\n{script}\nexit 0\n".encode()
        + json.dumps(manifest, separators=(",", ":")).encode()
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    path.chmod(0o755)
    return content


def supported_host(
    monkeypatch: pytest.MonkeyPatch, *, missing: tuple[str, ...] = ()
) -> None:
    """Describe the test's own machine as a complete Debian 13 on amd64."""
    monkeypatch.setattr(xpra_host, "host_system", lambda: "debian-13")
    monkeypatch.setattr(xpra_host, "MACHINES", {os.uname().machine: "amd64"})
    names = {
        name
        for role in ("client", "server")
        for group in xpra_host.packages(role, "amd64")
        for name in group
    }
    monkeypatch.setattr(
        xpra_host, "installed_packages", lambda: frozenset(names - set(missing))
    )


def install_programs(home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Provide the local programs: Xpra in its fixed place, the rest on PATH."""
    xpra = home / ".local/bin/xpra"
    write_build(xpra)
    for executable in (home / "ssh", home / "false", home / "python3"):
        executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        executable.chmod(0o755)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(home))
    return xpra
