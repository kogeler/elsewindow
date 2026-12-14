# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Every operator parameter is a flag with one environment alias."""

from __future__ import annotations

import argparse
from pathlib import Path

import pytest

from elsewindow import cli
from elsewindow.config import (
    DEFAULT_NETWORK_PROFILE,
    SUPPORTED_NETWORK_PROFILES,
    XpraConfig,
)


def _parse(
    argv: list[str], environment: dict[str, str]
) -> tuple[argparse.Namespace, frozenset[str]]:
    return cli.parse_arguments(cli.build_parser(), argv, environment)


def test_every_parameter_has_one_derived_alias_and_commands_have_none() -> None:
    parser = cli.build_parser()
    aliases = cli.parameters(parser)
    options = [action for action in parser._actions if action.option_strings]
    assert {action.dest for action in options} - {
        action.dest for action in aliases.values()
    } == cli.COMMANDS
    for alias, action in aliases.items():
        long_names = [name for name in action.option_strings if name.startswith("--")]
        assert alias == "ELSEWINDOW_" + long_names[0][2:].upper().replace("-", "_")
        if action.nargs == 0:
            # The command line must be able to override a boolean alias.
            assert isinstance(action, argparse.BooleanOptionalAction), alias
        if isinstance(action, argparse._AppendAction):
            assert cli.LIST_SEPARATORS[action.dest], alias
    assert cli.SESSION_INPUTS <= {action.dest for action in aliases.values()}
    assert "ELSEWINDOW_" in (parser.epilog or "")


def test_two_options_with_one_alias_are_refused() -> None:
    parser = cli.build_parser()
    parser.add_argument("--quic_ports")
    with pytest.raises(RuntimeError, match="ELSEWINDOW_QUIC_PORTS"):
        cli.parameters(parser)


def test_flag_wins_over_alias_which_wins_over_default() -> None:
    profile = next(
        name for name in SUPPORTED_NETWORK_PROFILES if name != DEFAULT_NETWORK_PROFILE
    )
    environment = {
        "ELSEWINDOW_NETWORK_PROFILE": profile,
        "ELSEWINDOW_CONNECT_TIMEOUT": "30.5",
        "ELSEWINDOW_LOG_LEVEL": "debug",
        "ELSEWINDOW_PERSISTENT": "yes",
        "ELSEWINDOW_XPRA_VENV": "/aliased/xpra",
    }
    args, explicit = _parse(["--ssh-alias", "workstation", "--", "xterm"], environment)
    assert args.network_profile == profile
    assert args.connect_timeout == 30.5
    assert args.log_level == "debug"
    assert args.persistent is True
    assert args.xpra_venv == Path("/aliased/xpra")
    assert args.clipboard == cli.build_parser().get_default("clipboard")
    assert explicit == {"ssh_alias"}

    args, explicit = _parse(
        [
            "--ssh-alias",
            "workstation",
            f"--network-profile={DEFAULT_NETWORK_PROFILE}",
            "--connect-timeout=7",
            "--log-level=error",
            "--no-persistent",
            "--xpra-venv=/explicit/xpra",
            "--",
            "xterm",
        ],
        environment,
    )
    assert args.network_profile == DEFAULT_NETWORK_PROFILE
    assert args.connect_timeout == 7
    assert args.log_level == "error"
    assert args.persistent is False
    assert args.xpra_venv == Path("/explicit/xpra")
    assert "persistent" in explicit

    args, _explicit = _parse(["--", "xterm"], {})
    assert args.persistent is False
    assert args.env is None
    assert args.port == 22
    assert args.xpra_venv is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    (("true", True), ("yes", True), ("1", True), ("false", False), ("no", False)),
)
def test_boolean_alias_values(raw: str, expected: bool) -> None:
    args, _explicit = _parse(["--", "xterm"], {"ELSEWINDOW_PERSISTENT": raw})
    assert args.persistent is expected
    args, _explicit = _parse(
        ["--persistent", "--", "xterm"], {"ELSEWINDOW_PERSISTENT": raw}
    )
    assert args.persistent is True


def test_repeatable_alias_uses_its_separator_and_a_flag_replaces_it() -> None:
    environment = {"ELSEWINDOW_ENV": "APP_MODE=debug\nAPP_LABEL=one two\nLANG"}
    args, _explicit = _parse(["--", "xterm"], environment)
    assert args.env == ["APP_MODE=debug", "APP_LABEL=one two", "LANG"]
    args, explicit = _parse(["--env", "ONLY=flag", "--", "xterm"], environment)
    assert args.env == ["ONLY=flag"]
    assert "env" in explicit


def test_quic_aliases_follow_the_same_rules() -> None:
    environment = {
        "ELSEWINDOW_SSH_ALIAS": "workstation",
        "ELSEWINDOW_TRANSPORT": "quic",
        "ELSEWINDOW_QUIC_PORTS": "15000-15003",
        "ELSEWINDOW_QUIC_BIND": "192.0.2.4,2001:DB8::4",
        "ELSEWINDOW_QUIC_HOST": "quic.example",
    }
    args, _explicit = _parse(["--", "x"], environment)
    assert args.transport == "quic"
    assert args.quic_ports == (15000, 15001, 15002, 15003)
    # The comma separates aliased addresses; values are canonical.
    assert args.quic_bind == ["192.0.2.4", "2001:db8::4"]
    assert (args.ssh_alias, args.quic_host) == ("workstation", "quic.example")
    # The QUIC host and binds belong to one remote host with its SSH target:
    # naming another target on the command line drops all of their aliases.
    args, _explicit = _parse(["--ssh-alias", "home", "--", "x"], environment)
    assert (args.ssh_alias, args.quic_host, args.quic_bind) == ("home", None, None)
    assert args.transport == "quic"
    args, _explicit = _parse(["--quic-host", "other.example", "--", "x"], environment)
    assert args.quic_host == "other.example"
    assert args.ssh_alias is None and args.quic_bind is None


def test_alias_errors_name_the_variable_and_the_reason(
    capsys: pytest.CaptureFixture[str],
) -> None:
    for name, value, reason in (
        ("ELSEWINDOW_QUIC_PORTS", "80", "QUIC ports"),
        ("ELSEWINDOW_QUIC_BIND", "192.0.2.4,host.example", "literal"),
        ("ELSEWINDOW_READY_TIMEOUT", "0", "between 0.1 and 900"),
        ("ELSEWINDOW_XPRA_VENV", "", "dedicated absolute"),
        ("ELSEWINDOW_ENV", "BAD NAME=x", "application variable"),
    ):
        with pytest.raises(SystemExit):
            _parse(["--", "x"], {name: value})
        error = capsys.readouterr().err
        assert f"{name}: " in error and reason in error, error


@pytest.mark.parametrize(
    ("name", "value"),
    (
        ("ELSEWINDOW_LOG_LEVEL", "unreviewed"),
        ("ELSEWINDOW_LOG_LEVEL", ""),
        ("ELSEWINDOW_ENCODING_PROFILE", "auto"),
        ("ELSEWINDOW_PORT", "twenty-two"),
        ("ELSEWINDOW_LEASE_TIMEOUT", "soon"),
        ("ELSEWINDOW_PERSISTENT", "maybe"),
        ("ELSEWINDOW_PERSISTENT", ""),
    ),
)
def test_invalid_alias_fails_closed_and_names_the_variable(
    name: str, value: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as raised:
        _parse(["--", "xterm"], {name: value})
    assert raised.value.code == 2
    assert name in capsys.readouterr().err


def test_command_line_authority_replaces_every_authority_alias() -> None:
    environment = {
        "ELSEWINDOW_SSH_ALIAS": "aliased",
        "ELSEWINDOW_HOST": "aliased.example",
        "ELSEWINDOW_USER": "aliased-user",
        "ELSEWINDOW_PORT": "not-even-validated",
    }
    args, _explicit = _parse(["--ssh-alias", "workstation", "--", "xterm"], environment)
    assert (args.ssh_alias, args.host, args.user, args.port) == (
        "workstation",
        None,
        None,
        22,
    )
    args, _explicit = _parse(
        ["--host", "direct.example", "--user", "direct", "--", "xterm"], environment
    )
    assert (args.ssh_alias, args.host, args.user, args.port) == (
        None,
        "direct.example",
        "direct",
        22,
    )
    args, _explicit = _parse(
        ["--", "xterm"],
        {"ELSEWINDOW_HOST": "aliased.example", "ELSEWINDOW_USER": "aliased-user"},
    )
    assert (args.ssh_alias, args.host, args.user) == (
        None,
        "aliased.example",
        "aliased-user",
    )


@pytest.fixture
def programs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[Path | None]:
    directories: list[Path | None] = []

    def launcher(path: Path, directory: Path | None = None) -> Path:
        directories.append(directory)
        return path

    monkeypatch.setattr("elsewindow.config.prepared_launcher", launcher)
    for name in ("ssh", "false", "xpra"):
        executable = tmp_path / name
        executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        executable.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    return directories


def test_aliased_session_reaches_the_validated_configuration(
    programs: list[Path | None], monkeypatch: pytest.MonkeyPatch
) -> None:
    selected: list[XpraConfig] = []

    async def started(config: XpraConfig) -> int:
        selected.append(config)
        return 0

    monkeypatch.setattr(cli, "_run_with_signals", started)
    monkeypatch.setenv("ELSEWINDOW_SSH_ALIAS", "workstation")
    monkeypatch.setenv("ELSEWINDOW_PERSISTENT", "true")
    monkeypatch.setenv("ELSEWINDOW_ENV", "APP_MODE=debug\nAPP_LABEL=a=b")
    monkeypatch.setenv("ELSEWINDOW_XPRA_VENV", "/aliased/xpra")
    assert cli.main(["--clipboard=off", "--", "xterm"]) == 0
    config = selected[0]
    assert config.connection.ssh_alias == "workstation"
    assert config.persistent is True
    assert config.clipboard == "off"
    assert dict(config.application_environment) == {
        "APP_MODE": "debug",
        "APP_LABEL": "a=b",
    }
    assert programs == [Path("/aliased/xpra")]

    monkeypatch.setenv("ELSEWINDOW_ENV", "BAD NAME=value")
    with pytest.raises(SystemExit) as raised:
        cli.main(["--", "xterm"])
    assert raised.value.code == 2


@pytest.mark.parametrize("command", ("--diagnose", "--prepare-xpra"))
def test_commands_ignore_aliased_session_inputs_but_refuse_their_flags(
    command: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    used: list[Path | None] = []

    def diagnose(directory: Path | None = None) -> int:
        used.append(directory)
        return 0

    def prepare(_xpra: Path, directory: Path | None = None) -> Path:
        used.append(directory)
        return Path("/prepared/bin/xpra")

    monkeypatch.setattr(cli, "_diagnose", diagnose)
    monkeypatch.setattr(cli, "prepare", prepare)
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/usr/bin/" + name)
    for name, value in (
        ("ELSEWINDOW_SSH_ALIAS", "workstation"),
        # Session aliases are not even read: an invalid one never blocks setup.
        ("ELSEWINDOW_PORT", "not-a-port"),
        ("ELSEWINDOW_ENV", "BAD NAME"),
        ("ELSEWINDOW_QUIC_HOST", "user@host"),
        ("ELSEWINDOW_XPRA_VENV", "/aliased/xpra"),
    ):
        monkeypatch.setenv(name, value)
    assert cli.main([command]) == 0
    assert cli.main([command, "--xpra-venv=/explicit/xpra"]) == 0
    assert used == [Path("/aliased/xpra"), Path("/explicit/xpra")]
    for flag in ("--port=22", "--env=LANG", "--host=direct.example"):
        with pytest.raises(SystemExit) as raised:
            cli.main([command, flag])
        assert raised.value.code == 2
