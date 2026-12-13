# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Elsewindow resolves its version from the single human-maintained source."""

from __future__ import annotations

from pathlib import Path

import elsewindow

ROOT = Path(__file__).resolve().parents[1]


def test_version_resolves_from_the_single_source() -> None:
    assert (
        elsewindow.__version__
        == (ROOT / ".version").read_text(encoding="utf-8").strip()
    )
