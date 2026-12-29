# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Public CLI tests for the Xpra application runner."""

from __future__ import annotations

from pathlib import Path

import pytest

from elsewindow import cli
from elsewindow.config import DEFAULT_NETWORK_PROFILE, SUPPORTED_NETWORK_PROFILES
from tests.session_fixtures import install_programs, supported_host, write_build
from tools.runtime_dependency import runtime_version


def test_help_is_english_and_documents_both_authority_forms(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as raised:
        cli.main(["--help"])

    output = capsys.readouterr().out
    assert raised.value.code == 0
    assert "--ssh-alias" in output
    assert "--host" in output
    assert "--backend" not in output
    assert "--encoding-profile" in output
    assert "--network-profile" in output
    assert "--clipboard {off,to-server,both}" in output
    assert "--env NAME[=VALUE]" in output
    assert "--log-level" in output
    assert "debug-clipboard" in output
    assert "--diagnose" in output
    assert DEFAULT_NETWORK_PROFILE in output
    assert "application argv after --" in output


def test_diagnosis_rejects_application_environment() -> None:
    with pytest.raises(SystemExit) as raised:
        cli.main(["--diagnose", "--env", "LANG=C"])
    assert raised.value.code == 2


@pytest.mark.parametrize("error_type", (cli.JournalError, OSError))
def test_optional_diagnostics_warn_without_failing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error_type: type[Exception],
) -> None:
    import subprocess

    install_programs(tmp_path, monkeypatch)
    supported_host(monkeypatch)
    monkeypatch.setattr(
        cli.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args, 0, b'{"notifications": false, "render": false, "video": true}', b""
        ),
    )

    def unavailable(_self) -> None:
        raise error_type("missing")

    monkeypatch.setattr(cli.Journal, "open", unavailable)
    assert cli.main(["--diagnose"]) == 0
    output = capsys.readouterr()
    assert "optional-local-notifications: unavailable" in output.out
    assert "python3-dbus" in output.err and "dunst" in output.err
    assert "journald is unavailable" in output.err
    assert "optional-remote-features: checked after SSH" in output.out


@pytest.mark.parametrize("script", ("exit 1", "exit 0"))
def test_diagnose_fails_when_xpra_does_not_report_a_version(
    script: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    xpra = install_programs(tmp_path, monkeypatch)
    supported_host(monkeypatch)
    write_build(xpra, script=script)
    assert cli.main(["--diagnose"]) == 1
    assert "xpra_failed" in capsys.readouterr().err
    write_build(xpra, script="echo xpra v9.9")
    assert cli._diagnose_xpra("~/.local/bin") is True
    output = capsys.readouterr().out
    assert "xpra-release: 8.0-r1-1" in output
    assert "xpra-version: xpra v9.9" in output


def test_diagnose_names_missing_packages_and_changes_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    xpra = install_programs(tmp_path, monkeypatch)
    supported_host(monkeypatch)
    xpra.unlink()
    # The next session installs Xpra, so its absence is no failure.
    assert cli._diagnose_xpra("~/.local/bin") is True
    assert "the next session installs it" in capsys.readouterr().out
    supported_host(monkeypatch, missing=("libgl1",))
    assert cli._diagnose_xpra("~/.local/bin") is False
    assert "libgl1" in capsys.readouterr().err
    assert not xpra.exists()


def test_diagnose_reports_versions_resources_and_missing_commands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    supported_host(monkeypatch)

    assert cli.main(["--diagnose"]) == 1

    captured = capsys.readouterr()
    assert f"elsewindow: {cli.__version__}" in captured.out
    assert f"ssh-wrapper: {runtime_version()}" in captured.out.splitlines()
    assert "live-cli.yml: sha256:" in captured.out
    assert "profiles.yml: sha256:" in captured.out
    assert captured.err.splitlines() == [
        "elsewindow: missing_dependency: required command not found on PATH: ssh",
        "elsewindow: missing_dependency: required command not found on PATH: false",
    ]


@pytest.mark.parametrize(
    ("option", "value"),
    (
        ("--encoding-profile", "auto"),
        ("--network-profile", "unreviewed"),
        ("--clipboard", "unreviewed"),
        ("--log-level", "unreviewed"),
    ),
)
def test_unreviewed_policy_is_rejected_before_session_start(
    monkeypatch: pytest.MonkeyPatch,
    option: str,
    value: str,
) -> None:
    called = False

    async def unexpected(_config: object) -> int:
        nonlocal called
        called = True
        return 0

    monkeypatch.setattr(cli, "_run_with_signals", unexpected)

    with pytest.raises(SystemExit) as raised:
        cli.main(
            [
                "--ssh-alias",
                "workstation",
                option,
                value,
                "--",
                "xterm",
            ]
        )

    assert raised.value.code == 2
    assert called is False


def test_main_returns_session_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_programs(tmp_path, monkeypatch)

    selected: list[object] = []
    network_profile = next(
        name for name in SUPPORTED_NETWORK_PROFILES if name != DEFAULT_NETWORK_PROFILE
    )

    async def successful(config: object) -> int:
        selected.append(config)
        return 0

    monkeypatch.setattr(cli, "_run_with_signals", successful)

    assert (
        cli.main(
            [
                "--ssh-alias",
                "workstation",
                "--network-profile",
                network_profile,
                "--",
                "xterm",
            ]
        )
        == 0
    )
    assert selected[0].network_profile == network_profile  # type: ignore[attr-defined]


def test_main_sanitizes_expected_runtime_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    install_programs(tmp_path, monkeypatch)

    async def failed(_config: object) -> int:
        from ssh_wrapper.errors import SSHError

        raise SSHError("connection_lost", "SSH master was lost")

    monkeypatch.setattr(cli, "_run_with_signals", failed)

    assert cli.main(["--ssh-alias", "workstation", "--", "xterm"]) == 1
    output = capsys.readouterr().err
    prefix, message = output.split("] ", 1)
    assert prefix.startswith("elsewindow-local: [session=")
    assert len(prefix.rsplit("=", 1)[1]) == 32
    assert message == "connection_lost: SSH master was lost\n"
