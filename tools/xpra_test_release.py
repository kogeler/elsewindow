#!/usr/bin/env python3

# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Read the Xpra fork release pinned for every Elsewindow test gate.

With ``--show``, print what the fork published for the pin, for another version or
for ``latest``. With ``--check-retention``, fail while there is still time to move the pin: the
fork deletes old releases, and once the pinned one is gone every pull request
fails, whatever it changes.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import sys
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any, Final

ROOT: Final = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from elsewindow import xpra_release

PIN_FILE: Final = ROOT / "XPRA_TEST_RELEASE"
MAX_PIN_BYTES: Final = 4096
# Half of the ten releases that the fork keeps.
MAX_NEWER_RELEASES: Final = 5


def pinned_release_name(path: Path = PIN_FILE) -> str:
    """Return the single validated release name or tag from the pin file."""
    try:
        data = path.read_bytes()
    except OSError as error:
        raise xpra_release.ReleaseError(f"cannot read {path.name}") from error
    if len(data) > MAX_PIN_BYTES:
        raise xpra_release.ReleaseError(f"{path.name} is too large")
    try:
        text = data.decode("utf-8", errors="strict")
    except UnicodeDecodeError as error:
        raise xpra_release.ReleaseError(f"{path.name} is not UTF-8") from error
    values = [
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    if len(values) != 1:
        raise xpra_release.ReleaseError(
            f"{path.name} must contain exactly one release name or tag"
        )
    try:
        return xpra_release.release_version(values[0])
    except ValueError as error:
        raise xpra_release.ReleaseError(f"{path.name}: {error}") from error


def newer_releases(values: Iterable[Any], name: str) -> int:
    """Count the fork's standalone releases published after the named one."""
    published = {
        str(value["tag_name"]): str(value["published_at"])
        for value in values
        if xpra_release.is_standalone(value)
    }
    pinned = published.get(f"{xpra_release.TAG_PREFIX}{name}")
    if pinned is None:
        raise xpra_release.ReleaseError(
            f"the pinned release {name} no longer exists; every pull request fails "
            "until the pin moves"
        )
    # GitHub's UTC timestamps sort as text.
    return sum(date > pinned for date in published.values())


def check_retention(api: xpra_release.GitHubApi, name: str) -> str:
    """Refuse a pin that the fork's retention will soon reach."""
    newer = newer_releases(api.releases(), name)
    if newer >= MAX_NEWER_RELEASES:
        raise xpra_release.ReleaseError(
            f"{newer} releases are newer than the pinned {name}; move the pin "
            "before the fork deletes it"
        )
    return f"the pinned Xpra release {name} exists; newer releases: {newer}"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--check-retention", action="store_true")
    action.add_argument("--show", metavar="VERSION", help="pinned, latest or a version")
    arguments = parser.parse_args(argv)
    try:
        name = pinned_release_name()
        api = xpra_release.GitHubApi(token=os.environ.get("GITHUB_TOKEN") or None)
        if arguments.check_retention:
            print(check_retention(api, name))
        elif arguments.show is not None:
            selector = name if arguments.show == "pinned" else arguments.show
            release = xpra_release.resolve_release(api, selector)
            print(json.dumps(dataclasses.asdict(release), indent=2))
        else:
            print(name)
    except xpra_release.ReleaseError as error:
        print(f"xpra test release: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
