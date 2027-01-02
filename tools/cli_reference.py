# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Require the CLI reference to describe exactly the production parser.

`make cli-reference` compares `doc/cli.md` with the real parser and the mirrored
Xpra profiles; unit tests run the same rules on fixture documents.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from elsewindow import live_config
from elsewindow.cli import build_parser, parameters

NONE = "\N{EM DASH}"
OPTION_ROW = re.compile(
    r"^\| (`-[^|]+) \| ([^|]+) \| ([^|]+) \| ([^|]+) \|$", re.MULTILINE
)


class ReferenceError(ValueError):
    """The CLI reference differs from the parser."""


def _default(action: argparse.Action) -> str:
    value = action.default
    if value is None or value == argparse.SUPPRESS:
        return NONE
    if value is False:
        return "disabled"
    if value is True:
        return "enabled"
    if isinstance(value, float):
        return f"`{value:g}` s"
    return f"`{value}`"


def _verify_options(document: str, parser: argparse.ArgumentParser) -> None:
    rows = {
        tuple(re.findall(r"`([^`]+)`", names)): tuple(
            cell.strip() for cell in (alias, default, description)
        )
        for names, alias, default, description in OPTION_ROW.findall(document)
    }
    aliases = {action.dest: alias for alias, action in parameters(parser).items()}
    actions = {
        tuple(action.option_strings): action
        for action in parser._actions
        if action.option_strings
    }
    if len(OPTION_ROW.findall(document)) != len(rows) or set(rows) != set(actions):
        different = sorted(name for names in set(rows) ^ set(actions) for name in names)
        raise ReferenceError(
            f"the option table differs from the parser: {different or 'repeated rows'}"
        )
    for names, action in actions.items():
        alias = aliases.get(action.dest)
        alias, default = f"`{alias}`" if alias else NONE, _default(action)
        observed_alias, observed_default, description = rows[names]
        if observed_alias != alias:
            raise ReferenceError(f"{names[-1]}: the alias must be {alias}")
        if observed_default != default:
            raise ReferenceError(f"{names[-1]}: the default must be {default}")
        if not description:
            raise ReferenceError(f"{names[-1]}: the description is empty")


def _verify_choices(document: str, parser: argparse.ArgumentParser) -> None:
    for action in parser._actions:
        if action.choices is None:
            continue
        heading = action.dest.replace("_", " ").title()
        section = re.search(
            rf"^### {re.escape(heading)}\n(.*?)(?=^##|\Z)",
            document,
            flags=re.MULTILINE | re.DOTALL,
        )
        if section is None:
            raise ReferenceError(f"there is no section named {heading}")
        listed = re.findall(r"^\| `([^`]+)`", section.group(1), flags=re.MULTILINE)
        if listed != list(action.choices):
            raise ReferenceError(f"{heading} must list exactly {list(action.choices)}")


def _table(name: str, lines: list[str]) -> str:
    return "\n".join(
        (
            f"<!-- BEGIN GENERATED XPRA {name} PROFILES -->",
            *lines,
            f"<!-- END GENERATED XPRA {name} PROFILES -->",
        )
    )


def network_table() -> str:
    """Render the network profiles of the mirrored Xpra configuration."""
    default, profiles = live_config.load_network_profiles()
    lines = [
        "| Profile | Minimum quality | Minimum speed | Auto refresh | Refresh rate | Bandwidth limit |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for name, profile in profiles.items():
        label = f"`{name}`" + (" (default)" if name == default else "")
        if profile.bandwidth_limit == "0":
            bandwidth = "unlimited (`0`)"
        else:
            bandwidth = re.sub(r"(?=[KMG]bps$)", " ", profile.bandwidth_limit)
        lines.append(
            f"| {label} | {profile.min_quality} | {profile.min_speed} | "
            f"{profile.auto_refresh_delay_seconds:.2f} s | "
            f"{profile.refresh_rate_hz} Hz | {bandwidth} |"
        )
    return _table("NETWORK", lines)


def encoding_table() -> str:
    """Render the encoding profiles that the command accepts."""
    return _table(
        "ENCODING",
        [
            "| CLI value | Canonical transport and policy |",
            "|---|---|",
            *(
                f"| `{public}` | `{transport}.{policy}` |"
                for public, (
                    transport,
                    policy,
                ) in live_config.ENCODING_PROFILE_POLICIES.items()
            ),
        ],
    )


def verify(document: str, parser: argparse.ArgumentParser) -> None:
    """Compare one reference document with the parser and the Xpra profiles."""
    _verify_options(document, parser)
    _verify_choices(document, parser)
    for table in (network_table(), encoding_table()):
        if document.count(table) != 1:
            raise ReferenceError(f"the generated table must be exactly:\n{table}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--document", type=Path, default=ROOT / "doc/cli.md")
    arguments = parser.parse_args()
    try:
        verify(arguments.document.read_text(encoding="utf-8"), build_parser())
    except (OSError, ReferenceError) as error:
        print(f"CLI reference check failed: {error}", file=sys.stderr)
        return 1
    print("The CLI reference matches the parser")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
