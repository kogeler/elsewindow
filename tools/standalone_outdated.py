# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Name the standalone executable's inputs that have a newer release.

`tools/standalone/inputs.toml` is moved by hand, and neither Dependabot nor the
lock audit reads it. This check fails when the bundled CPython or scie-jump is
behind the newest release of its series. It uses public download pages without
the GitHub API, sends nothing about this project, and changes nothing.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools.build_standalone import (
    ARCHITECTURES,
    StandaloneBuildError,
    load_inputs,
)

PYTHON_LATEST = (
    "https://raw.githubusercontent.com/astral-sh/python-build-standalone/"
    "latest-release/latest-release.json"
)
PYTHON_RELEASES = (
    "https://github.com/astral-sh/python-build-standalone/releases/download/"
)
SCIE_JUMP_LATEST = "https://github.com/a-scie/jump/releases/latest"
VERSION = re.compile(r"[0-9]+(?:\.[0-9]+)+")
MAX_BYTES = 4 * 1024 * 1024
# Returns the final address and the body of one public page.
Fetch = Callable[[str], tuple[str, str]]


class OutdatedError(RuntimeError):
    """A newest release cannot be determined."""


def fetch(url: str) -> tuple[str, str]:
    """Read one of the fixed https pages above."""
    request = urllib.request.Request(url, headers={"User-Agent": "python"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # nosec B310
            return response.geturl(), response.read(MAX_BYTES).decode("utf-8")
    except (OSError, UnicodeDecodeError, urllib.error.URLError) as error:
        raise OutdatedError(f"cannot read {url}") from error


def _key(version: str) -> tuple[int, ...]:
    if VERSION.fullmatch(version) is None:
        raise OutdatedError(f"not a release version: {version}")
    return tuple(int(part) for part in version.split("."))


def newest_python(series: str, get: Fetch) -> str:
    """Return the newest CPython of one minor series that has a bundled build."""
    try:
        tag = json.loads(get(PYTHON_LATEST)[1])["tag"]
    except (ValueError, KeyError, TypeError) as error:
        raise OutdatedError("the newest Python build is not named") from error
    if not isinstance(tag, str) or re.fullmatch(r"[0-9]{8}", tag) is None:
        raise OutdatedError("the newest Python build has an invalid name")
    sums = get(f"{PYTHON_RELEASES}{tag}/SHA256SUMS")[1]
    found = re.findall(rf"cpython-({re.escape(series)}\.[0-9]+)\+{tag}-", sums)
    if not found:
        raise OutdatedError(f"the newest Python build has no {series}")
    return max(found, key=_key)


def newest_scie_jump(get: Fetch) -> str:
    """Return the version that the project's latest-release page leads to."""
    return get(SCIE_JUMP_LATEST)[0].rstrip("/").rpartition("/v")[2]


def outdated(pins: dict[str, str], get: Fetch = fetch) -> dict[str, tuple[str, str]]:
    """Return each input whose pinned version is older than the newest one."""
    newest = {
        "python": newest_python(pins["python"].rpartition(".")[0], get),
        "scie_jump": newest_scie_jump(get),
    }
    return {
        name: (pins[name], version)
        for name, version in newest.items()
        if _key(pins[name]) < _key(version)
    }


def main() -> int:
    argparse.ArgumentParser(description=__doc__).parse_args()
    try:
        behind = {
            (architecture, *item)
            for architecture in sorted(set(ARCHITECTURES.values()))
            for item in outdated(
                {
                    name: pin["version"]
                    for name, pin in load_inputs(ROOT, architecture).items()
                }
            ).items()
        }
    except (OSError, OutdatedError, StandaloneBuildError) as error:
        print(f"standalone inputs check failed: {error}", file=sys.stderr)
        return 2
    for architecture, name, (pinned, version) in sorted(behind):
        print(f"{architecture} {name}: {pinned} is pinned, {version} is released")
    if behind:
        print("Move the pins in tools/standalone/inputs.toml", file=sys.stderr)
        return 1
    print("The standalone inputs are current")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
