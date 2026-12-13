# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""The lock contract validator, exercised only on fixture projects."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.workflow_scripts import load_script

locks = load_script("lock_validation")
GROUPS = {
    "quality": ["ruff>=1.0"],
    "test": ["pytest>=1.0"],
    "package": ["build>=1.0", "setuptools>=1.0"],
    "standalone": ["pyinstaller>=1.0"],
    "docs": ["mkdocs-material>=1.0"],
    "xpra": ["PyOpenGL==3.1.10", "PyOpenGL-accelerate==3.1.10"],
    "xpra-build": ["Cython>=1.0", "numpy>=1.0", "setuptools>=1.0"],
}
VERSIONS = {
    "ssh-wrapper": "1.2.3",
    "ruff": "1.0",
    "pytest": "1.0",
    "build": "1.0",
    "setuptools": "1.0",
    "pyinstaller": "1.0",
    "mkdocs-material": "1.0",
    "pyopengl": "3.1.10",
    "pyopengl-accelerate": "3.1.10",
    "cython": "1.0",
    "numpy": "1.0",
}
UV = "uv==1.0.0 \\\n    --hash=sha256:" + "a" * 64 + "\n"


def _artifact(name: str, kind: str) -> str:
    return (
        f'{{ url = "https://files.pythonhosted.org/{name}.{kind}", '
        f'hash = "sha256:{"b" * 64}" }}'
    )


def _project(
    root: Path,
    *,
    groups: dict[str, list[str]] | None = None,
    runtime: str = "ssh-wrapper==1.2.3",
    versions: dict[str, str] | None = None,
    sdists: tuple[str, ...] = ("pyopengl-accelerate",),
    source: str = 'registry = "https://pypi.org/simple"',
    uv: str = UV,
) -> Path:
    selected = GROUPS if groups is None else groups
    lines = [
        "[project]",
        'name = "elsewindow"',
        'dynamic = ["version"]',
        f"dependencies = {json.dumps([runtime])}",
        "[dependency-groups]",
        *(f"{group} = {json.dumps(items)}" for group, items in selected.items()),
        "[tool.uv]",
        "default-groups = []",
    ]
    (root / "pyproject.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    entries = [
        'version = 1\nrequires-python = ">=3.13, <3.15"\n',
        "[[package]]\n"
        'name = "elsewindow"\n'
        'source = { editable = "." }\n'
        "[package.metadata]\n"
        'requires-dist = [{ name = "ssh-wrapper", specifier = "==1.2.3" }]\n'
        "[package.metadata.requires-dev]\n"
        + "".join(f"{group} = []\n" for group in selected),
    ]
    for name, version in (VERSIONS if versions is None else versions).items():
        sdist = f"sdist = {_artifact(name, 'tar.gz')}\n" if name in sdists else ""
        entries.append(
            "[[package]]\n"
            f'name = "{name}"\nversion = "{version}"\n'
            f"source = {{ {source} }}\n{sdist}"
            f"wheels = [{_artifact(name, 'whl')}]\n"
        )
    (root / "uv.lock").write_text("\n".join(entries), encoding="utf-8")
    (root / "tools/uv").mkdir(parents=True, exist_ok=True)
    (root / "tools/uv/requirements.txt").write_text(uv, encoding="utf-8")
    return root


def test_the_complete_contract_passes(tmp_path: Path) -> None:
    counts = locks.validate(_project(tmp_path))
    assert counts == {"uv.lock": len(VERSIONS), "tools/uv/requirements.txt": 1}


@pytest.mark.parametrize(
    ("options", "message"),
    (
        ({"runtime": "ssh-wrapper>=1.2.3"}, "one exact ssh-wrapper pin"),
        ({"groups": {**GROUPS, "test": ["pytest==1.0"]}}, "must use one >="),
        (
            {
                "groups": {
                    **GROUPS,
                    "xpra": ["PyOpenGL>=3.1.10", "PyOpenGL-accelerate>=3"],
                }
            },
            "must use one ==",
        ),
        (
            {
                "groups": {
                    **GROUPS,
                    "xpra": ["PyOpenGL==3.1.10", "PyOpenGL-accelerate==3.1.9"],
                }
            },
            "matched PyOpenGL pair",
        ),
        ({"groups": {**GROUPS, "xpra-build": ["Cython>=1.0"]}}, "xpra-build"),
        ({"groups": {k: v for k, v in GROUPS.items() if k != "docs"}}, "exactly"),
        ({"versions": {**VERSIONS, "pyopengl": "3.1.9"}}, "exact pyopengl pin"),
        ({"versions": {**VERSIONS, "ssh-wrapper": "9.9.9"}}, "pinned ssh-wrapper"),
        ({"sdists": ()}, "accelerator source archive"),
        ({"source": 'git = "https://example.invalid/x"'}, "outside PyPI"),
        ({"uv": "uv==1.0.0\n"}, "unsupported entry"),
        (
            {"uv": UV + "pip==1.0 \\\n    --hash=sha256:" + "c" * 64 + "\n"},
            "exactly uv",
        ),
    ),
)
def test_each_contract_violation_is_rejected(
    tmp_path: Path, options: dict[str, object], message: str
) -> None:
    with pytest.raises(locks.LockError, match=message):
        locks.validate(_project(tmp_path, **options))  # type: ignore[arg-type]


def test_a_group_package_missing_from_the_lock_is_rejected(tmp_path: Path) -> None:
    versions = {name: v for name, v in VERSIONS.items() if name != "mkdocs-material"}
    with pytest.raises(locks.LockError, match="mkdocs-material"):
        locks.validate(_project(tmp_path, versions=versions))
