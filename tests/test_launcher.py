# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Repository launcher and machine-scoped Make environments."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tools import machine

ROOT = Path(__file__).resolve().parents[1]


def _run(
    command: list[str], cwd: Path, environment: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        cwd=cwd,
        env=os.environ | (environment or {}),
        text=True,
        capture_output=True,
        check=False,
    )


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    """Copy only the launcher; a fixture selector stands in for the build check."""
    root = tmp_path / "checkout with spaces"
    (root / "bin").mkdir(parents=True)
    (root / "tools").mkdir()
    shutil.copy(ROOT / "bin/elsewindow", root / "bin/elsewindow")
    return root


def _selector(root: Path, body: str) -> None:
    (root / "tools/build_standalone.py").write_text(
        f"import sys\nassert sys.argv[1:] == ['--current']\n{body}\n", encoding="utf-8"
    )


def test_launcher_starts_the_selected_build_and_preserves_argv(checkout: Path) -> None:
    executable = checkout / "built executable"
    executable.write_text('#!/bin/sh\nprintf "<%s>\\n" "$@"\nexit 7\n', "utf-8")
    executable.chmod(0o755)
    _selector(checkout, f"print({str(executable)!r})")
    link = checkout.parent / "elsewindow"
    link.symlink_to(checkout / "bin/elsewindow")
    hostile = {"PYTHONPATH": str(checkout / "hostile")}
    for launcher in (checkout / "bin/elsewindow", link):
        completed = _run(
            [str(launcher), "--option", "value with spaces", ""],
            checkout.parent,
            hostile,
        )
        assert completed.returncode == 7, completed.stderr
        assert completed.stdout == "<--option>\n<value with spaces>\n<>\n"


def test_launcher_refuses_a_missing_or_stale_build(checkout: Path) -> None:
    _selector(checkout, "sys.exit('Elsewindow is stale; run: make standalone')")
    completed = _run([str(checkout / "bin/elsewindow"), "--version"], checkout)
    assert completed.returncode == 1
    assert completed.stdout == ""
    assert "run: make standalone" in completed.stderr


def test_make_selects_machine_scoped_environments_and_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    identity = tmp_path / "machine-id"
    identity.write_text("0123456789abcdef" * 2 + "\n", encoding="ascii")
    monkeypatch.setattr(machine, "MACHINE_ID_FILE", identity)
    (tmp_path / "tools").mkdir()
    helper = Path(machine.__file__).read_text(encoding="utf-8")
    copied = helper.replace(
        'MACHINE_ID_FILE = Path("/etc/machine-id")',
        f"MACHINE_ID_FILE = Path({str(identity)!r})",
    )
    assert copied != helper
    (tmp_path / "tools/machine.py").write_text(copied, encoding="utf-8")
    roles = ("QUALITY", "TEST", "PACKAGE", "DOCS")
    report = "print-venvs:\n\t@printf '%s\\n' " + " ".join(
        f"'$({role}_VENV)'" for role in roles
    )
    command = [
        "make",
        "--no-print-directory",
        "-f",
        str(ROOT / "Makefile"),
        f"--eval={report}",
        "print-venvs",
    ]
    root = machine.repository_venv_root()
    selected = _run(command, tmp_path)
    assert selected.returncode == 0, selected.stderr
    assert selected.stdout.splitlines() == [
        str(root / f"venv-{role.lower()}") for role in roles
    ]
    identity.write_text("uninitialized\n", encoding="ascii")
    refused = _run(command, tmp_path)
    assert refused.returncode != 0
    assert not refused.stdout
    assert "Cannot select machine-specific environments" in refused.stderr
