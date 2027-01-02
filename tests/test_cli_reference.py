# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Exercise the CLI reference rules on fixture documents."""

from __future__ import annotations

import argparse

import pytest

from tools import cli_reference


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--fixture-mode", choices=("one", "two"), default="one")
    parser.add_argument("--fixture-wait", type=float, default=1.5)
    parser.add_argument(
        "--fixture-flag", action=argparse.BooleanOptionalAction, default=True
    )
    return parser


DOCUMENT = f"""\
| `--fixture-mode` | `ELSEWINDOW_FIXTURE_MODE` | `one` | Select. |
| `--fixture-wait` | `ELSEWINDOW_FIXTURE_WAIT` | `1.5` s | Wait. |
| `--fixture-flag`, `--no-fixture-flag` | `ELSEWINDOW_FIXTURE_FLAG` | enabled | Do. |

### Fixture Mode
| `one` | First. |
| `two` | Second. |

## Profiles
{cli_reference.network_table()}
{cli_reference.encoding_table()}
"""


def test_a_matching_reference_is_accepted() -> None:
    cli_reference.verify(DOCUMENT, _parser())


@pytest.mark.parametrize(
    ("old", "new", "reason"),
    (
        ("`--fixture-wait`", "`--fixture-pause`", "option table differs"),
        ("ELSEWINDOW_FIXTURE_WAIT", "ELSEWINDOW_WAIT", "alias must be"),
        ("| `1.5` s |", "| `2` s |", "default must be"),
        ("| enabled |", "| disabled |", "default must be"),
        ("| `two` | Second. |\n", "", "must list exactly"),
        ("### Fixture Mode", "### Other", "no section named"),
        ("XPRA NETWORK PROFILES", "XPRA OTHER PROFILES", "generated table"),
        ("| CLI value |", "| Value |", "generated table"),
    ),
)
def test_a_different_reference_is_refused(old: str, new: str, reason: str) -> None:
    assert old in DOCUMENT
    with pytest.raises(cli_reference.ReferenceError, match=reason):
        cli_reference.verify(DOCUMENT.replace(old, new), _parser())
