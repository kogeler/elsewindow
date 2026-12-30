# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Configuration tests for the Xpra command."""

from __future__ import annotations

from pathlib import Path

import pytest
from ssh_wrapper.errors import SSHError

from elsewindow.cli import build_parser, parse_arguments
from elsewindow.config import (
    DEFAULT_CLIPBOARD_POLICY,
    DEFAULT_ENCODING_PROFILE,
    DEFAULT_NETWORK_PROFILE,
    SUPPORTED_ENCODING_PROFILES,
    SUPPORTED_NETWORK_PROFILES,
    XpraConfig,
)
from tests.session_fixtures import install_programs


@pytest.fixture
def executable_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    install_programs(tmp_path, monkeypatch)
    return tmp_path


def test_source_defaults_and_application_argv(executable_path: Path) -> None:
    args = build_parser().parse_args(
        ["--ssh-alias", "workstation", "--", "spotify", "value with spaces"]
    )

    config = XpraConfig.from_namespace(args)

    assert config.ready_timeout == 45
    assert config.probe_timeout == 8
    assert config.poll_interval == 1
    assert config.heartbeat_interval == 10
    assert config.lease_timeout == 45
    assert config.encoding_profile == DEFAULT_ENCODING_PROFILE
    assert config.network_profile == DEFAULT_NETWORK_PROFILE
    assert config.clipboard == DEFAULT_CLIPBOARD_POLICY
    assert config.log_level == "warning"
    assert config.persistent is False
    assert config.application_environment == ()
    assert config.application == ("spotify", "value with spaces")
    assert config.authority_uri == "ssh://workstation"


def test_application_environment_supports_explicit_inherited_empty_and_last_values(
    executable_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("INHERITED", "local value")
    args = build_parser().parse_args(
        [
            "--ssh-alias",
            "workstation",
            "--env",
            "MODE=first",
            "--env",
            "INHERITED",
            "--env",
            "EMPTY=",
            "--env",
            "MODE=last=value",
            "--",
            "xterm",
            "--env",
            "APP_ARGUMENT=literal",
        ]
    )
    config = XpraConfig.from_namespace(args)
    assert config.application_environment == (
        ("EMPTY", ""),
        ("INHERITED", "local value"),
        ("MODE", "last=value"),
    )
    assert config.application == ("xterm", "--env", "APP_ARGUMENT=literal")


def test_unset_local_environment_fails_before_startup(
    executable_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("UNSET", raising=False)
    args = build_parser().parse_args(
        ["--ssh-alias", "workstation", "--env", "UNSET", "--", "xterm"]
    )
    with pytest.raises(SSHError) as raised:
        XpraConfig.from_namespace(args)
    assert raised.value.code == "invalid_application_environment"


@pytest.mark.parametrize(
    "entry", ("BAD-NAME=private-value", "NAME=bad\0value", "DISPLAY=:99")
)
def test_invalid_environment_entry_is_refused_while_parsing(
    entry: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit):
        build_parser().parse_args(
            ["--ssh-alias", "workstation", "--env", entry, "--", "xterm"]
        )
    error = capsys.readouterr().err
    assert "--env" in error and "application variable" in error
    assert "private-value" not in error


def test_direct_ipv6_authority_has_an_unambiguous_uri(executable_path: Path) -> None:
    args = build_parser().parse_args(
        [
            "--host",
            "2001:db8::7",
            "--user",
            "deploy",
            "--port",
            "2222",
            "--",
            "xterm",
        ]
    )

    config = XpraConfig.from_namespace(args)

    assert config.authority_uri == "ssh://deploy@[2001:db8::7]:2222"
    assert config.connection.ssh_options == ("-l", "deploy", "-p", "2222")


def test_reviewed_profiles_and_clipboard_policy_are_public_inputs(
    executable_path: Path,
) -> None:
    encoding_profile = next(
        name for name in SUPPORTED_ENCODING_PROFILES if name != DEFAULT_ENCODING_PROFILE
    )
    network_profile = next(
        name for name in SUPPORTED_NETWORK_PROFILES if name != DEFAULT_NETWORK_PROFILE
    )
    args = build_parser().parse_args(
        [
            "--ssh-alias",
            "workstation",
            "--encoding-profile",
            encoding_profile,
            "--network-profile",
            network_profile,
            "--clipboard",
            "to-server",
            "--log-level=debug-clipboard",
            "--persistent",
            "--",
            "xterm",
        ]
    )

    config = XpraConfig.from_namespace(args)

    assert config.encoding_profile == encoding_profile
    assert config.network_profile == network_profile
    assert config.clipboard == "to-server"
    assert config.log_level == "debug-clipboard"
    assert config.persistent is True
    assert config.xpra_path.is_absolute()


@pytest.mark.parametrize(
    "arguments",
    [
        ["--ssh-alias", "workstation"],
        ["--ssh-alias", "workstation", "--user", "deploy", "--", "xterm"],
        ["--host", "host.example", "--", "xterm"],
        [
            "--host",
            "host.example",
            "--user",
            "deploy",
            "--heartbeat-interval",
            "10",
            "--lease-timeout",
            "20",
            "--",
            "xterm",
        ],
    ],
)
def test_invalid_authority_lifecycle_or_application_is_rejected(
    executable_path: Path, arguments: list[str]
) -> None:
    parsed = build_parser().parse_args(arguments)

    with pytest.raises(SSHError):
        XpraConfig.from_namespace(parsed)


@pytest.mark.parametrize(
    ("option", "value", "reason"),
    (
        ("--port", "70000", "1 through 65535"),
        ("--port", "22x", "1 through 65535"),
        ("--host", "user@host", "host must be"),
        ("--user", "-root", "user must"),
        ("--ssh-alias", "-oProxyCommand=x", "ssh_alias must"),
        ("--ready-timeout", "0", "between 0.1 and 900"),
        ("--lease-timeout", "nan", "between 0.1 and 900"),
        ("--connect-timeout", "soon", "number of seconds"),
        ("--quic-ports", "14500", "reserved"),
        ("--quic-bind", "host.example", "literal"),
        ("--quic-host", "fe80::1%eth0", "scoped"),
    ),
)
def test_invalid_values_are_refused_while_parsing_with_their_reason(
    option: str, value: str, reason: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit):
        build_parser().parse_args([f"{option}={value}"])
    error = capsys.readouterr().err
    assert option in error and reason in error


@pytest.mark.parametrize(
    "option",
    (
        "--backend",
        "--display",
        "--title",
        "--cursors",
        "--mousewheel",
        "--dpi",
        "--notifications",
    ),
)
def test_display_backend_and_title_are_not_public_inputs(option: str) -> None:
    with pytest.raises(SystemExit):
        build_parser().parse_args(
            ["--ssh-alias", "workstation", option, "value", "--", "xterm"]
        )


def test_local_xpra_is_only_the_owned_executable(executable_path: Path) -> None:
    args = build_parser().parse_args(["--ssh-alias", "workstation", "--", "xterm"])
    xpra = executable_path / ".local/bin/xpra"
    assert XpraConfig.from_namespace(args).xpra_path == xpra
    # Another Xpra on PATH, such as an old system package, is never used.
    xpra.rename(executable_path / "xpra")
    assert XpraConfig.from_namespace(args).xpra_path == xpra


def test_each_host_has_its_own_xpra_directory_and_one_release(
    executable_path: Path,
) -> None:
    parser = build_parser()
    base = ["--ssh-alias", "workstation"]
    config = XpraConfig.from_namespace(
        parser.parse_args(
            [
                *base,
                "--client-xpra-dir=~/tools/",
                "--server-xpra-dir=/srv/xpra",
                "--xpra-upgrade=standalone-8.0-r44374-7",
                "--",
                "xterm",
            ]
        )
    )
    assert config.xpra_path == executable_path / "tools/xpra"
    assert config.server_xpra == "/srv/xpra/xpra"
    assert config.xpra_upgrade == "8.0-r44374-7"
    # The option ends at the application separator and then means the newest.
    config = XpraConfig.from_namespace(
        parser.parse_args([*base, "--xpra-upgrade", "--", "xterm"])
    )
    assert (config.xpra_upgrade, config.application) == ("latest", ("xterm",))
    assert config.server_xpra == "~/.local/bin/xpra"
    # The command line can take back what the environment asks for.
    args, _explicit = parse_arguments(
        parser,
        [*base, "--xpra-upgrade=off", "--", "xterm"],
        {"ELSEWINDOW_XPRA_UPGRADE": "latest"},
    )
    assert XpraConfig.from_namespace(args).xpra_upgrade is None


@pytest.mark.parametrize(
    "option",
    (
        "--client-xpra-dir=bin",
        "--client-xpra-dir=",
        "--client-xpra-dir=/",
        "--server-xpra-dir=~root/bin",
        "--server-xpra-dir=~/a b",
        "--server-xpra-dir=~/$(id)",
        "--server-xpra-dir=/opt/../etc",
        "--server-xpra-dir=/" + "a" * 2000,
        "--xpra-upgrade=newest",
        "--xpra-upgrade=8.0",
        "--xpra-upgrade=",
    ),
)
def test_unsafe_xpra_locations_and_releases_are_rejected(option: str) -> None:
    with pytest.raises(SystemExit):
        build_parser().parse_args(["--ssh-alias", "workstation", option, "--", "x"])
