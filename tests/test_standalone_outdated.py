# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

from __future__ import annotations

import pytest

from tools import standalone_outdated as inputs


def _pages(*, python: str = "3.14.11", scie: str = "1.13.1") -> inputs.Fetch:
    sums = "".join(
        f"{'a' * 64}  cpython-{version}+20270101-x86_64-unknown-linux-gnu.tar.gz\n"
        for version in ("3.13.99", "3.14.9", python, "3.15.0")
    )

    def get(url: str) -> tuple[str, str]:
        if url == inputs.PYTHON_LATEST:
            return url, '{"tag": "20270101"}'
        if url == inputs.SCIE_JUMP_LATEST:
            return f"https://github.com/a-scie/jump/releases/tag/v{scie}", ""
        assert url == f"{inputs.PYTHON_RELEASES}20270101/SHA256SUMS"
        return url, sums

    return get


PINS = {"python": "3.14.11", "scie_jump": "1.13.1"}


def test_current_inputs_are_accepted() -> None:
    # Another minor series is a deliberate move, never an update.
    assert inputs.outdated(PINS, _pages()) == {}


def test_a_newer_release_of_either_input_is_named() -> None:
    assert inputs.outdated(PINS, _pages(python="3.14.12", scie="1.14.0")) == {
        "python": ("3.14.11", "3.14.12"),
        "scie_jump": ("1.13.1", "1.14.0"),
    }


def test_an_unreadable_newest_release_is_never_taken_for_current() -> None:
    with pytest.raises(inputs.OutdatedError, match="has no 3.12"):
        inputs.outdated(PINS | {"python": "3.12.1"}, _pages())
    with pytest.raises(inputs.OutdatedError, match="not a release version"):
        inputs.outdated(PINS, _pages(scie="next"))
    with pytest.raises(inputs.OutdatedError, match="not named"):
        inputs.outdated(PINS, lambda url: (url, "{}"))
