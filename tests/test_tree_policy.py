# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""The repository-boundary validator, exercised only on fixture trees."""

from __future__ import annotations

from pathlib import Path

import pytest

from tools import tree_policy


def _tree(root: Path, files: dict[str, str]) -> Path:
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


CLEAN = {
    "README.md": "See [the guide](doc/guide.md) and [upstream](https://example.org).\n",
    "doc/guide.md": "# Guide\n\nBack to [the overview](../README.md#top).\n",
    "elsewindow/module.py": "import json\nfrom . import sibling\n",
    "tests/live_support/case.py": "AUTOMATIC = True\n",
    "Makefile": "check:\n\t@true\n",
    "containers/image/Containerfile": "FROM scratch\n",
}


def test_a_clean_tree_passes(tmp_path: Path) -> None:
    assert tree_policy.violations(_tree(tmp_path, CLEAN)) == []
    assert tree_policy.main(["--root", str(tmp_path)]) == 0


@pytest.mark.parametrize(
    ("name", "content", "problem"),
    (
        ("notes.txt", "moved from " + "remote_" + "xpra\n", "foreign identity"),
        ("doc/a.md", "Built under /" + "home/someone\n", "host-local path"),
        ("doc/a.md", "[missing](absent.md)\n", "does not resolve"),
        ("doc/a.md", "[absolute](/etc/passwd)\n", "is not relative"),
        ("doc/a.md", "[escape](../../outside.md)\n", "leaves the project"),
        ("tools/x.py", "import " + "joplin_" + "md_" + "sync\n", "another project"),
        ("elsewindow/x.py", "from xpra.client import gtk\n", "Xpra implementation"),
        ("tests/live_support/x.py", "OPTION = '--" + "scenario'\n", "manual live"),
        ("make/extra.mk", "copy:\n\tpodman" + " cp a b\n", "host filesystem"),
        ("containers/x/run.sh", "podman run --" + "volume a:b\n", "host filesystem"),
        ("tools/broken.py", "def (:\n", "cannot parse"),
    ),
)
def test_each_boundary_rule_is_enforced(
    tmp_path: Path, name: str, content: str, problem: str
) -> None:
    _tree(tmp_path, {**CLEAN, name: content})
    found = tree_policy.violations(tmp_path)
    assert len(found) == 1 and problem in found[0], found
    assert tree_policy.main(["--root", str(tmp_path)]) == 1


def test_rules_are_scoped_to_their_owners(tmp_path: Path) -> None:
    # The Xpra implementation may be imported outside the package, host paths
    # may appear in code, and container channels only matter where containers
    # are run.
    _tree(
        tmp_path,
        {
            **CLEAN,
            "tools/probe.py": "import xpra\nPATH = '/" + "home/user'\n",
            "doc/podman.md": "Never use podman" + " cp.\n",
        },
    )
    assert tree_policy.violations(tmp_path) == []


def test_generated_and_binary_files_are_outside_the_policy(tmp_path: Path) -> None:
    _tree(tmp_path, CLEAN)
    (tmp_path / "image.bin").write_bytes(b"\xff\xfe" + b"remote_" + b"xpra")
    _tree(tmp_path, {".venvs/key/venv-runtime/x.md": "[x](missing.md)\n"})
    assert tree_policy.violations(tmp_path) == []
