# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Every operator parameter is a flag with one environment alias."""

from __future__ import annotations

import argparse
from pathlib import Path

import pytest
from ssh_wrapper.errors import SSHError

from elsewindow import cli
from elsewindow.config import (
    DEFAULT_NETWORK_PROFILE,
    SUPPORTED_NETWORK_PROFILES,
    XpraConfig,
)
from elsewindow.container import ContainerSpec
from tests.session_fixtures import install_programs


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
    }
    args, explicit = _parse(["--ssh", "workstation", "--", "xterm"], environment)
    assert args.network_profile == profile
    assert args.connect_timeout == 30.5
    assert args.log_level == "debug"
    assert args.persistent is True
    assert args.clipboard == cli.build_parser().get_default("clipboard")
    assert explicit == {"ssh"}

    args, explicit = _parse(
        [
            "--ssh",
            "workstation",
            f"--network-profile={DEFAULT_NETWORK_PROFILE}",
            "--connect-timeout=7",
            "--log-level=error",
            "--no-persistent",
            "--",
            "xterm",
        ],
        environment,
    )
    assert args.network_profile == DEFAULT_NETWORK_PROFILE
    assert args.connect_timeout == 7
    assert args.log_level == "error"
    assert args.persistent is False
    assert "persistent" in explicit

    args, _explicit = _parse(["--", "xterm"], {})
    assert args.persistent is False
    assert args.env is None
    assert args.port == 22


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
        "ELSEWINDOW_SSH": "workstation",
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
    assert (args.ssh, args.quic_host) == ("workstation", "quic.example")
    # The QUIC host and binds belong to one remote host with its SSH target:
    # naming another target on the command line drops all of their aliases.
    args, _explicit = _parse(["--ssh", "home", "--", "x"], environment)
    assert (args.ssh, args.quic_host, args.quic_bind) == ("home", None, None)
    assert args.transport == "quic"
    args, _explicit = _parse(["--quic-host", "other.example", "--", "x"], environment)
    # Any other option of the group overrides only its own alias.
    assert args.quic_host == "other.example"
    assert args.ssh == "workstation"
    assert args.quic_bind == ["192.0.2.4", "2001:db8::4"]


def test_alias_errors_name_the_variable_and_the_reason(
    capsys: pytest.CaptureFixture[str],
) -> None:
    for name, value, reason in (
        ("ELSEWINDOW_QUIC_PORTS", "80", "QUIC ports"),
        ("ELSEWINDOW_QUIC_BIND", "192.0.2.4,host.example", "literal"),
        ("ELSEWINDOW_READY_TIMEOUT", "0", "between 0.1 and 900"),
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
        ("ELSEWINDOW_READY_TIMEOUT", "soon"),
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
        "ELSEWINDOW_SSH": "aliased-user@aliased.example",
        "ELSEWINDOW_USER": "account",
        "ELSEWINDOW_PORT": "not-even-validated",
    }
    args, _explicit = _parse(["--ssh", "workstation", "--", "xterm"], environment)
    assert (args.ssh, args.user, args.port) == ("workstation", None, 22)
    args, _explicit = _parse(["--podman", "box", "--", "xterm"], environment)
    assert (args.ssh, args.podman, args.user) == (None, "box", None)
    args, _explicit = _parse(
        ["--", "xterm"], {"ELSEWINDOW_SSH": "aliased-user@aliased.example"}
    )
    assert args.ssh == "aliased-user@aliased.example"


@pytest.mark.parametrize(
    ("argv", "hint"),
    (
        (["--ssh-alias", "workstation", "--", "xterm"], "use --ssh NAME"),
        (["--ssh-alias=workstation", "--", "xterm"], "use --ssh NAME"),
        (["--host=box", "--user", "me", "--", "xterm"], "use --ssh USER@HOST"),
    ),
)
def test_a_replaced_option_names_its_new_form(
    argv: list[str], hint: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit):
        _parse(argv, {})
    assert hint in capsys.readouterr().err


def test_aliased_session_reaches_the_validated_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_programs(tmp_path, monkeypatch)
    selected: list[XpraConfig] = []

    async def started(config: XpraConfig) -> int:
        selected.append(config)
        return 0

    monkeypatch.setattr(cli, "_run_with_signals", started)
    monkeypatch.setenv("ELSEWINDOW_SSH", "workstation")
    monkeypatch.setenv("ELSEWINDOW_PERSISTENT", "true")
    monkeypatch.setenv("ELSEWINDOW_ENV", "APP_MODE=debug\nAPP_LABEL=a=b")
    assert cli.main(["--clipboard=off", "--", "xterm"]) == 0
    config = selected[0]
    assert config.connection.ssh_alias == "workstation"
    assert config.persistent is True
    assert config.clipboard == "off"
    assert dict(config.application_environment) == {
        "APP_MODE": "debug",
        "APP_LABEL": "a=b",
    }

    monkeypatch.setenv("ELSEWINDOW_ENV", "BAD NAME=value")
    with pytest.raises(SystemExit) as raised:
        cli.main(["--", "xterm"])
    assert raised.value.code == 2


def test_diagnosis_ignores_aliased_session_inputs_but_refuses_their_flags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runs: list[None] = []

    def diagnose(_directory: str) -> int:
        runs.append(None)
        return 0

    monkeypatch.setattr(cli, "_diagnose", diagnose)
    for name, value in (
        ("ELSEWINDOW_SSH", "workstation"),
        # Session aliases are not even read: an invalid one never blocks setup.
        ("ELSEWINDOW_PORT", "not-a-port"),
        ("ELSEWINDOW_ENV", "BAD NAME"),
        ("ELSEWINDOW_QUIC_HOST", "user@host"),
        ("ELSEWINDOW_SERVER_XPRA_DIR", "relative"),
        ("ELSEWINDOW_XPRA_UPGRADE", "newest"),
    ):
        monkeypatch.setenv(name, value)
    assert cli.main(["--diagnose"]) == 0
    assert len(runs) == 1
    for flag in (
        "--port=22",
        "--env=LANG",
        "--ssh=direct@direct.example",
        "--server-xpra-dir=/opt/xpra",
        "--xpra-upgrade",
    ):
        with pytest.raises(SystemExit) as raised:
            cli.main(["--diagnose", flag])
        assert raised.value.code == 2


def _config(
    argv: list[str],
    environment: dict[str, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> XpraConfig:
    install_programs(tmp_path, monkeypatch)
    return XpraConfig.from_namespace(_parse([*argv, "--", "xterm"], environment)[0])


@pytest.mark.parametrize(
    ("argv", "environment", "expected"),
    [
        (["--podman", "box"], {}, ("box", None, False, ())),
        (["--podman", "--image=debian"], {}, (None, "debian", False, ())),
        (["--podman=", "--image=debian", "--rm"], {}, (None, "debian", True, ())),
        ([], {"ELSEWINDOW_PODMAN": "box"}, ("box", None, False, ())),
        (
            ["--container-option=--memory=4g", "--container-option=--env=A=b c"],
            {"ELSEWINDOW_PODMAN": "", "ELSEWINDOW_IMAGE": "debian"},
            (None, "debian", False, ("--memory=4g", "--env=A=b c")),
        ),
        (
            ["--no-rm"],
            {
                "ELSEWINDOW_PODMAN": "box",
                "ELSEWINDOW_IMAGE": "debian",
                "ELSEWINDOW_RM": "yes",
                "ELSEWINDOW_CONTAINER_OPTION": "--memory=4g\n--privileged",
            },
            ("box", "debian", False, ("--memory=4g", "--privileged")),
        ),
        # An explicit container drops what was exported for another one.
        (
            ["--podman=box"],
            {
                "ELSEWINDOW_DOCKER": "other",
                "ELSEWINDOW_IMAGE": "debian",
                "ELSEWINDOW_RM": "yes",
                "ELSEWINDOW_CONTAINER_OPTION": "not even valid",
            },
            ("box", None, False, ()),
        ),
    ],
)
def test_the_options_of_a_container_reach_the_configuration(
    argv: list[str],
    environment: dict[str, str],
    expected: tuple[object, ...],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = _config(argv, environment, tmp_path, monkeypatch).connection
    assert isinstance(connection, ContainerSpec)
    assert expected == (
        connection.name,
        connection.image,
        connection.remove,
        connection.options,
    )


@pytest.mark.parametrize(
    ("argv", "text"),
    [
        (["--podman"], "--image"),
        (["--podman=box", "--rm"], "--rm needs"),
        (["--lxc=box", "--container-option=--memory=4g"], "--container-option needs"),
        (["--docker", "--image=debian", "--persistent"], "--persistent needs"),
        (["--ssh=box", "--image=debian"], "need --podman"),
        (["--ssh=box", "--rm"], "need --podman"),
    ],
)
def test_options_that_do_not_fit_together_are_explained(
    argv: list[str], text: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(SSHError) as caught:
        _config(argv, {}, tmp_path, monkeypatch)
    assert text in caught.value.message


@pytest.mark.parametrize(
    "option", ["--image=-v", "--image=", "--container-option=-v", "--docker=b"]
)
def test_invalid_container_values_are_refused_while_parsing(option: str) -> None:
    with pytest.raises(SystemExit):
        _parse([option, "--", "xterm"], {})


def test_the_optional_name_never_takes_the_place_of_the_application(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_programs(tmp_path, monkeypatch)
    args, _explicit = _parse(["--image=debian", "--podman", "firefox", "page"], {})
    with pytest.raises(SSHError, match="put -- before"):
        XpraConfig.from_namespace(args)


@pytest.mark.parametrize("name", cli.REPLACED_ALIASES)
def test_a_replaced_alias_is_named_when_there_is_no_target(
    name: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(name, "workstation")
    with pytest.raises(SystemExit):
        cli.main(["--", "xterm"])
    assert f"ELSEWINDOW_SSH replaces {name}" in capsys.readouterr().err


def test_an_option_without_its_value_shows_the_form(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit):
        _parse(["--container-option", "--memory=4g", "--", "xterm"], {})
    assert "--container-option=--NAME=VALUE" in capsys.readouterr().err
