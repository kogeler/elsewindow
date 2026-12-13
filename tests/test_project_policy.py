# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Behavior of the maintained-tree inventory and the live confinement policy.

Repository-boundary rules are enforced by tools/tree_policy.py and
.github/scripts/workflow_policy.py in `make check`; their own tests use
fixtures and never read another maintained file.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.live_support.process import (
    LIVE_CLIENT_USER_NAMESPACE,
    LIVE_TARGET_USER_NAMESPACE,
    LiveFailure,
    parse_policy,
)
from tools.project_tree import ProjectTreeError, project_files


def test_every_live_runtime_uses_the_bounded_user_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert LIVE_CLIENT_USER_NAMESPACE == LIVE_TARGET_USER_NAMESPACE
    policy = f"--pull=never {LIVE_CLIENT_USER_NAMESPACE} --cap-drop=ALL"
    monkeypatch.setenv("ELSEWINDOW_TEST_POLICY", policy)
    assert parse_policy("ELSEWINDOW_TEST_POLICY") == policy.split()


@pytest.mark.parametrize(
    "user_namespace",
    (
        "",
        "--userns=auto",
        "--userns=keep-id:size=2048",
        "--userns=nomap:size=2048",
        "--userns=host",
        "--userns=auto:size=65536",
    ),
)
def test_live_runtime_rejects_missing_or_unbounded_user_namespace(
    monkeypatch: pytest.MonkeyPatch, user_namespace: str
) -> None:
    monkeypatch.setenv(
        "ELSEWINDOW_TEST_POLICY",
        f"--pull=never {user_namespace} --cap-drop=ALL",
    )
    with pytest.raises(LiveFailure, match="must contain exactly"):
        parse_policy("ELSEWINDOW_TEST_POLICY")


def test_project_enumeration_uses_current_files_without_git_state(
    tmp_path: Path,
) -> None:
    (tmp_path / "source").mkdir()
    (tmp_path / "source/changed.py").write_text("first\n", encoding="utf-8")
    (tmp_path / "untracked.txt").write_text("included\n", encoding="utf-8")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git/index").write_bytes(b"irrelevant")
    (tmp_path / "site").mkdir()
    (tmp_path / "site/index.html").write_text("generated\n", encoding="utf-8")
    (tmp_path / "doc/site").mkdir(parents=True)
    (tmp_path / "doc/site/hooks.py").write_text("maintained\n", encoding="utf-8")
    (tmp_path / ".venv-xpra-interrupted").mkdir()
    (tmp_path / ".venv-xpra-interrupted/staged.py").write_text(
        "generated\n", encoding="utf-8"
    )
    (tmp_path / ".venv-xpra.lock").touch()
    for key in ("machine-a", "machine-b"):
        environment = tmp_path / ".venvs" / key / "venv-runtime"
        environment.mkdir(parents=True)
        (environment / "dependency.py").write_text("generated\n", encoding="utf-8")
        (environment / "python").symlink_to("/usr/bin/python3")

    expected = {"doc/site/hooks.py", "source/changed.py", "untracked.txt"}
    assert {
        path.relative_to(tmp_path).as_posix() for path in project_files(tmp_path)
    } == expected

    (tmp_path / "source/changed.py").write_text("second\n", encoding="utf-8")
    changed = next(
        path for path in project_files(tmp_path) if path.name == "changed.py"
    )
    assert changed.read_text(encoding="utf-8") == "second\n"


def test_project_enumeration_rejects_maintained_symlinks(tmp_path: Path) -> None:
    target = tmp_path / "target.txt"
    target.write_text("target\n", encoding="utf-8")
    (tmp_path / "link.txt").symlink_to(target)

    with pytest.raises(ProjectTreeError, match="symlink"):
        project_files(tmp_path)
