# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Runtime identity follows the project metadata, not a copied version."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from tools import runtime_dependency


def _project(root: Path, *dependencies: str) -> Path:
    path = root / "pyproject.toml"
    path.write_text(
        "[project]\n"
        'name = "fixture"\n'
        f"dependencies = {json.dumps(list(dependencies))}\n",
        encoding="utf-8",
    )
    return path


def test_runtime_identity_reads_changed_input_without_a_cache(tmp_path: Path) -> None:
    for version in ("42.3.7", "43.0rc1"):
        _project(tmp_path, f"ssh-wrapper=={version}")
        assert runtime_dependency.runtime_version(tmp_path) == version


@pytest.mark.parametrize(
    "dependencies",
    (
        (),
        ("ssh-wrapper>=42.3.7",),
        ("ssh-wrapper==42.*",),
        ("ssh-wrapper>=42.3.7,<43",),
        ("another-package==42.3.7",),
        ("ssh-wrapper==42.3.7", "ssh-wrapper==43.0"),
        ("ssh-wrapper==42.3.7", "another-package==43.0"),
        ("ssh-wrapper @ https://example.invalid/package.whl",),
    ),
)
def test_runtime_identity_rejects_nonexclusive_or_nonexact_inputs(
    tmp_path: Path, dependencies: tuple[str, ...]
) -> None:
    _project(tmp_path, *dependencies)
    with pytest.raises(ValueError, match="one exact"):
        runtime_dependency.runtime_version(tmp_path)


@pytest.mark.parametrize(
    "content",
    ("[project]\n", '[project]\ndependencies = "ssh-wrapper==1"\n', "not toml ["),
)
def test_runtime_identity_rejects_missing_or_malformed_metadata(
    tmp_path: Path, content: str
) -> None:
    (tmp_path / "pyproject.toml").write_text(content, encoding="utf-8")
    with pytest.raises(ValueError, match="ssh-wrapper|project metadata"):
        runtime_dependency.runtime_version(tmp_path)


def test_installed_identity_is_checked_against_current_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _project(tmp_path, "ssh-wrapper==42.3.7")
    imported: list[str] = []
    monkeypatch.setattr(
        runtime_dependency.importlib.metadata,
        "version",
        lambda name: "42.3.7" if name == "ssh-wrapper" else None,
    )
    monkeypatch.setattr(runtime_dependency.importlib, "import_module", imported.append)
    runtime_dependency.check_installed(tmp_path)
    assert imported == ["ssh_wrapper"]
    _project(tmp_path, "ssh-wrapper==43.0")
    with pytest.raises(ValueError, match="differs from pyproject.toml"):
        runtime_dependency.check_installed(tmp_path)


def test_runtime_identity_cli_is_standard_library_only_and_cwd_independent(
    tmp_path: Path,
) -> None:
    _project(tmp_path, "ssh-wrapper==42.3.7")
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            runtime_dependency.__file__,
            "--root",
            str(tmp_path),
        ],
        cwd=tmp_path,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "42.3.7\n"


def test_runtime_identity_cli_rejects_missing_input_without_private_paths(
    tmp_path: Path,
) -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            runtime_dependency.__file__,
            "--root",
            str(tmp_path),
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 1
    assert "pyproject.toml" in result.stderr
    assert str(tmp_path) not in result.stderr


def test_repository_runtime_pin_is_the_single_project_dependency() -> None:
    root = Path(runtime_dependency.__file__).resolve().parents[1]
    version = runtime_dependency.runtime_version(root)
    assert version.count(".") == 2
