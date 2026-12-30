# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""The ordered live matrix can resume at a fixed failure."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.live_support.application import parse_arguments
from tests.live_support.process import LiveFailure
from tests.live_support.xpra import (
    LINGER_CASES,
    LIVE_CASES,
    REPEATABLE_CASES,
    resumed_cases,
    split_case,
)
from tests.live_support.xpra_target import AGENT_CASE, AUDIO_CASE, QUIC_CASE

ROOT = Path(__file__).resolve().parents[1]


def test_matrix_order_and_resumed_tails() -> None:
    assert LIVE_CASES == (
        "linger-declined@ssh",
        "linger-declined@quic",
        "linger@ssh",
        "linger@quic",
        "detach@ssh",
        "detach@quic",
        "abrupt@ssh",
        "abrupt@quic",
        "persistent@ssh",
        "persistent@quic",
        f"{AGENT_CASE}@ssh",
        f"{AGENT_CASE}@quic",
        f"{AUDIO_CASE}@ssh",
        f"{AUDIO_CASE}@quic",
        QUIC_CASE,
    )
    assert resumed_cases(None) == LIVE_CASES
    assert resumed_cases("persistent@quic") == (
        "persistent@quic",
        f"{AGENT_CASE}@ssh",
        f"{AGENT_CASE}@quic",
        f"{AUDIO_CASE}@ssh",
        f"{AUDIO_CASE}@quic",
        QUIC_CASE,
    )
    assert resumed_cases(QUIC_CASE) == (QUIC_CASE,)
    assert split_case("detach@quic") == ("detach", "quic")
    assert split_case(QUIC_CASE) == (QUIC_CASE, "quic")
    for unknown in ("scenario", "persistent", "detach@udp"):
        with pytest.raises(LiveFailure, match="unknown live case"):
            resumed_cases(unknown)


def test_harness_exposes_one_resume_point() -> None:
    arguments = ("--target-image", "target", "--client-image", "client")
    assert parse_arguments(list(arguments)).from_case is None
    resumed = parse_arguments([*arguments, "--from-case", "abrupt@quic"])
    assert resumed.from_case == "abrupt@quic"
    with pytest.raises(SystemExit):
        parse_arguments([*arguments, "--from-case", "unknown"])


def test_harness_repeats_one_case_apart_from_the_matrix() -> None:
    arguments = ("--target-image", "target", "--client-image", "client")
    repeated = parse_arguments(
        [*arguments, "--repeat-case", "gui@quic", "--repeat-count", "7"]
    )
    assert (repeated.repeat_case, repeated.repeat_count) == ("gui@quic", 7)
    assert "gui@quic" not in LIVE_CASES
    assert set(LIVE_CASES) - set(REPEATABLE_CASES) == set(LINGER_CASES)
    for rejected in (
        ("--repeat-case", "unknown"),
        ("--repeat-case", "gui@ssh", "--repeat-count", "0"),
        ("--repeat-case", "detach@ssh", "--from-case", "detach@ssh"),
    ):
        with pytest.raises(SystemExit):
            parse_arguments([*arguments, *rejected])
