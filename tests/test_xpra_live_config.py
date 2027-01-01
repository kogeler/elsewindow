# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Contracts for the Xpra CLI and network configuration mirrored from the fork."""

from __future__ import annotations

from pathlib import Path

import pytest

from elsewindow import live_config


def test_mirrors_drive_every_production_block_without_option_copies() -> None:
    default, profiles = live_config.load_network_profiles()
    assert default in profiles
    assert tuple(profiles) == live_config.network_profile_names()
    assert all(profile.client_options() for profile in profiles.values())

    configured = live_config.load_live_cli()
    for role, blocks in configured.items():
        for block, options in blocks.items():
            if block in {"commands", "transports", *live_config.NAMED_BLOCKS}:
                continue
            assert live_config.static_cli_options(role, block) == options
        for command, options in blocks["commands"].items():
            assert live_config.command_cli_options(role, command) == options
        for encoding, transport in blocks["transports"].items():
            for policy, policy_options in transport["policies"].items():
                assert live_config.transport_options(role, encoding, policy) == (
                    *transport["common"],
                    *policy_options,
                )

    assert live_config.encoding_profile_names() == tuple(
        live_config.ENCODING_PROFILE_POLICIES
    )
    for public_name, (
        encoding,
        policy,
    ) in live_config.ENCODING_PROFILE_POLICIES.items():
        for role in ("server", "client"):
            transport = configured[role]["transports"][encoding]
            assert live_config.production_transport_options(role, public_name) == (
                *transport["common"],
                *transport["policies"][policy],
            )
            accelerated = live_config.OPENGL_POLICIES.get(public_name, policy)
            assert live_config.production_transport_options(
                role, public_name, opengl=True
            ) == (*transport["common"], *transport["policies"][accelerated])


def test_mirrored_configuration_parser_fails_closed_generically(tmp_path: Path) -> None:
    for source in (live_config.NETWORK_PROFILES_PATH, live_config.LIVE_CLI_PATH):
        candidate = tmp_path / source.name
        lines = source.read_text(encoding="utf-8").splitlines()
        first_content = next(
            index
            for index, line in enumerate(lines)
            if line and not line.startswith("#")
        )
        lines[first_content] += " "
        candidate.write_text("\n".join(lines) + "\n", encoding="utf-8")
        with pytest.raises(live_config.LiveConfigError, match="unsafe whitespace"):
            live_config.load_strict_yaml(candidate)


def test_unknown_profile_and_policy_are_rejected() -> None:
    configured = live_config.load_live_cli()
    transport = next(iter(configured["client"]["transports"]))
    with pytest.raises(live_config.LiveConfigError, match="network profile"):
        live_config.network_profile("unreviewed")
    with pytest.raises(live_config.LiveConfigError, match="encoding profile"):
        live_config.production_transport_options("client", "unreviewed")
    with pytest.raises(live_config.LiveConfigError, match="transport"):
        live_config.transport_options("client", transport, "unreviewed")


def test_named_scenario_blocks_are_validated_like_clipboard_policies(
    tmp_path: Path,
) -> None:
    source = live_config.LIVE_CLI_PATH.read_text(encoding="utf-8")
    candidate = tmp_path / "live-cli.yml"
    candidate.write_text(
        source.replace("  programs:\n", '  programs:\n    broken: "--x"\n', 1),
        encoding="utf-8",
    )
    with pytest.raises(live_config.LiveConfigError, match="programs"):
        live_config.load_live_cli(candidate)
    candidate.write_text(
        source.replace("  programs:\n", "  progs:\n", 1), encoding="utf-8"
    )
    with pytest.raises(live_config.LiveConfigError, match="fields are inconsistent"):
        live_config.load_live_cli(candidate)
