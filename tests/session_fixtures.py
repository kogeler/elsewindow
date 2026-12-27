# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""A fast, fully local session configuration shared by session tests."""

from __future__ import annotations

from pathlib import Path

import pytest
from ssh_wrapper.connection import ConnectionSpec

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


def install_programs(home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Provide the local programs: Xpra in its fixed place, the rest on PATH."""
    xpra = home / ".local/bin/xpra"
    xpra.parent.mkdir(parents=True)
    for executable in (home / "ssh", home / "false", home / "python3", xpra):
        executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        executable.chmod(0o755)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(home))
    return xpra
