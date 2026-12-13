# Copyright (c) 2026 kogeler. SPDX-License-Identifier: MIT.

"""Tests for the exact-lock audit and its pull-request baseline."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from tests.workflow_scripts import load_script

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / ".github/scripts/dependency_audit.py"
Vulnerabilities = dict[str, list[str]]


def report(path: Path, packages: Vulnerabilities, *, version: str = "1.0") -> Path:
    dependencies = [
        {
            "name": name,
            "version": version,
            "vulns": [{"id": identifier} for identifier in identifiers],
        }
        for name, identifiers in packages.items()
    ]
    path.write_text(json.dumps({"dependencies": dependencies}), encoding="utf-8")
    return path


def audit(
    tmp_path: Path,
    head: Vulnerabilities,
    base: Vulnerabilities | None = None,
    exceptions: list[dict[str, object]] | None = None,
    *,
    base_version: str = "1.0",
) -> subprocess.CompletedProcess[str]:
    config = tmp_path / "exceptions.json"
    config.write_text(json.dumps({"exceptions": exceptions or []}), encoding="utf-8")
    arguments = [
        sys.executable,
        str(SCRIPT),
        "--exceptions",
        str(config),
        "--report",
        str(report(tmp_path / "head.json", head)),
    ]
    if base is not None:
        baseline = report(tmp_path / "base.json", base, version=base_version)
        arguments += ["--baseline-report", str(baseline)]
    return subprocess.run(
        arguments,
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": "/usr/bin:/bin"},
    )


def test_without_baseline_every_finding_fails(tmp_path: Path) -> None:
    result = audit(tmp_path, {"filelock": ["CVE-1"]})

    assert result.returncode == 1
    assert "unexpected vulnerabilities" in result.stderr
    assert "filelock==1.0: CVE-1" in result.stderr


def test_baseline_reports_inherited_findings_without_failing(tmp_path: Path) -> None:
    result = audit(tmp_path, {"filelock": ["CVE-1"]}, {"filelock": ["CVE-1"]})

    assert result.returncode == 0, result.stderr
    assert "inherited from the base" in result.stderr
    assert "filelock==1.0: CVE-1" in result.stderr
    assert "1 inherited from the base" in result.stdout


def test_baseline_inherits_an_advisory_across_affected_versions(
    tmp_path: Path,
) -> None:
    result = audit(
        tmp_path, {"filelock": ["CVE-1"]}, {"filelock": ["CVE-1"]}, base_version="0.9"
    )

    assert result.returncode == 0, result.stderr


def test_baseline_rejects_findings_the_change_adds(tmp_path: Path) -> None:
    result = audit(
        tmp_path,
        {"filelock": ["CVE-1", "CVE-2"], "msgpack": ["CVE-3"]},
        {"filelock": ["CVE-1"], "msgpack": ["CVE-1"]},
    )

    assert result.returncode == 1
    assert "introduced by this change" in result.stderr
    assert "- filelock==1.0: CVE-1" not in result.stderr
    assert "filelock==1.0: CVE-2" in result.stderr
    assert "msgpack==1.0: CVE-3" in result.stderr


def test_exact_exceptions_pass_and_stale_ones_only_warn(tmp_path: Path) -> None:
    exceptions: list[dict[str, object]] = [
        {
            "package": "filelock",
            "version": "1.0",
            "vulnerabilities": ["CVE-1"],
            "reason": "reviewed",
        },
        {
            "package": "msgpack",
            "version": "1.0",
            "vulnerabilities": ["CVE-9"],
            "reason": "reviewed",
        },
    ]

    result = audit(tmp_path, {"filelock": ["CVE-1"]}, None, exceptions)

    assert result.returncode == 0, result.stderr
    assert "stale vulnerability exception: msgpack==1.0: CVE-9" in result.stderr
    assert "accepted 1 exact reviewed findings" in result.stdout


@pytest.mark.parametrize(
    "config",
    (
        {"exceptions": [{"package": "filelock"}]},
        {"exceptions": [], "extra": True},
        {
            "exceptions": [
                {
                    "package": "filelock",
                    "version": "1.0",
                    "vulnerabilities": ["CVE-1"],
                    "reason": " ",
                }
            ]
        },
    ),
)
def test_malformed_exception_config_fails(
    tmp_path: Path, config: dict[str, object]
) -> None:
    path = tmp_path / "exceptions.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--exceptions",
            str(path),
            "--report",
            str(report(tmp_path / "head.json", {})),
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 1
    assert "exception" in result.stderr


def test_pip_audit_fatal_error_reports_its_own_diagnostic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    audit_script = load_script("dependency_audit")

    def fail(
        *_arguments: object, **_options: object
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            [], 1, stdout="", stderr="Connection to vulnerability service failed"
        )

    monkeypatch.setattr(audit_script.subprocess, "run", fail)
    with pytest.raises(audit_script.AuditError, match="vulnerability service"):
        audit_script._pip_audit("uv.lock", ["--locked", "export"])


def test_live_audit_covers_every_lock_and_tolerates_an_older_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    audit_script = load_script("dependency_audit")
    calls: list[tuple[str, ...]] = []
    exports: list[tuple[Path, bool]] = []
    monkeypatch.setattr(
        audit_script,
        "_export_lock",
        lambda _uv, project, _output, *, frozen: exports.append((project, frozen)),
    )
    monkeypatch.setattr(
        audit_script,
        "_pip_audit",
        lambda label, arguments: calls.append((label, *arguments)) or frozenset(),
    )
    head = tmp_path / "head"
    base = tmp_path / "base"
    for name in (audit_script.UV_LOCK, *audit_script.REQUIREMENT_LOCKS):
        (head / name).parent.mkdir(parents=True, exist_ok=True)
        (head / name).write_text("locked\n", encoding="utf-8")
    # A base that predates uv.lock still contributes the graphs it has.
    (base / "tools/uv").mkdir(parents=True)
    (base / "tools/uv/requirements.txt").write_text("old\n", encoding="utf-8")

    assert audit_script._tree_findings(head, "uv", baseline=False) == frozenset()
    assert audit_script._tree_findings(base, "uv", baseline=True) == frozenset()

    assert exports == [(head, False)]
    labels = [call[0] for call in calls]
    assert labels == [
        "uv.lock",
        *audit_script.REQUIREMENT_LOCKS,
        *audit_script.REQUIREMENT_LOCKS,
    ]
    assert all("--disable-pip" in call for call in calls[1:])
    (head / "tools/uv/requirements.txt").unlink()
    with pytest.raises(audit_script.AuditError, match="tools/uv/requirements.txt"):
        audit_script._tree_findings(head, "uv", baseline=False)
