# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Audit every locked dependency graph against exact vulnerability exceptions.

The audited graphs are every group of the universal ``uv.lock``, including the
Xpra groups the product ships as exported hash locks, and the hash-pinned uv. Without a baseline
the audit is strict: every advisory needs an exact reviewed exception. With a
baseline tree, the pull-request base, only advisories the change introduces
fail; an advisory that already affects the same package in the base is
reported as a warning, because the change neither caused it nor can be
expected to fix it. Stale exceptions are warnings in both modes, so an update
that removes a vulnerable package is never blocked by a file only a person can
edit.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

DEFAULT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_EXCEPTIONS = DEFAULT_ROOT / ".github" / "dependency-audit-exceptions.json"
UV_LOCK = "uv.lock"
REQUIREMENT_LOCKS = ("tools/uv/requirements.txt",)
Finding = tuple[str, str, str]


class AuditError(ValueError):
    """Raised when audit data or its exception contract is invalid."""


def _normalize_package(name: str) -> str:
    """Normalize a package name according to Python comparison rules."""
    return re.sub(r"[-_.]+", "-", name).casefold()


def _load_json(path: Path, *, source: str) -> object:
    """Load JSON with a concise source-specific error."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as err:
        raise AuditError(f"cannot read {source}: {err}") from err


def _audit_findings(report: object) -> frozenset[Finding]:
    """Extract unique package, version, and advisory findings."""
    if not isinstance(report, dict) or not isinstance(
        dependencies := report.get("dependencies"), list
    ):
        raise AuditError("pip-audit report must contain a dependencies list")

    findings: set[Finding] = set()
    for dependency in dependencies:
        if not isinstance(dependency, dict):
            raise AuditError("pip-audit dependency entry must be an object")
        name = dependency.get("name")
        version = dependency.get("version")
        vulnerabilities = dependency.get("vulns")
        if (
            not isinstance(name, str)
            or not isinstance(version, str)
            or not isinstance(vulnerabilities, list)
        ):
            raise AuditError("pip-audit dependency entry has an invalid shape")
        for vulnerability in vulnerabilities:
            if not isinstance(vulnerability, dict) or not isinstance(
                vulnerability_id := vulnerability.get("id"), str
            ):
                raise AuditError("pip-audit vulnerability entry has an invalid shape")
            findings.add((_normalize_package(name), version, vulnerability_id))
    return frozenset(findings)


def _format_finding(finding: Finding) -> str:
    """Format a finding for deterministic diagnostics."""
    package, version, vulnerability_id = finding
    return f"{package}=={version}: {vulnerability_id}"


def _allowed_findings(config: object) -> frozenset[Finding]:
    """Expand the exact reviewed exception configuration."""
    if (
        not isinstance(config, dict)
        or set(config) != {"exceptions"}
        or not isinstance(exceptions := config.get("exceptions"), list)
    ):
        raise AuditError("exception config must contain only an exceptions list")

    allowed: set[Finding] = set()
    for exception in exceptions:
        if not isinstance(exception, dict) or set(exception) != {
            "package",
            "version",
            "vulnerabilities",
            "reason",
        }:
            raise AuditError("exception entry has an invalid shape")
        package = exception.get("package")
        version = exception.get("version")
        vulnerabilities = exception.get("vulnerabilities")
        reason = exception.get("reason")
        if (
            not isinstance(package, str)
            or not package
            or not isinstance(version, str)
            or not version
            or not isinstance(vulnerabilities, list)
            or not vulnerabilities
            or not isinstance(reason, str)
            or not reason.strip()
        ):
            raise AuditError("exception entry has an invalid shape")
        for vulnerability_id in vulnerabilities:
            if not isinstance(vulnerability_id, str) or not vulnerability_id:
                raise AuditError(
                    "exception vulnerability ID must be a non-empty string"
                )
            finding = (_normalize_package(package), version, vulnerability_id)
            if finding in allowed:
                raise AuditError(f"duplicate exception for {_format_finding(finding)}")
            allowed.add(finding)
    return frozenset(allowed)


def _pip_audit(label: str, arguments: list[str]) -> frozenset[Finding]:
    """Run one strict pip-audit pass and return its findings."""
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pip_audit",
            "--strict",
            "--progress-spinner",
            "off",
            "--format",
            "json",
            *arguments,
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode not in (0, 1):
        detail = result.stderr.strip() or "no diagnostic output"
        raise AuditError(f"pip-audit failed for {label}: {detail}")
    try:
        report = json.loads(result.stdout)
    except json.JSONDecodeError as err:
        # pip-audit also exits 1 for fatal errors, reported only on stderr.
        detail = result.stderr.strip() or f"invalid JSON report: {err}"
        raise AuditError(f"pip-audit failed for {label}: {detail}") from err
    return _audit_findings(report)


def _export_lock(uv: str, project: Path, output: Path, *, frozen: bool) -> None:
    """Export every locked group of one project without running package code."""
    result = subprocess.run(
        [
            uv,
            "export",
            "--quiet",
            "--project",
            str(project),
            "--frozen" if frozen else "--locked",
            "--all-groups",
            "--no-emit-project",
            "--format",
            "pylock.toml",
            "--output-file",
            str(output / "pylock.toml"),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or "no diagnostic output"
        raise AuditError(f"uv export failed: {detail}")


def _tree_findings(root: Path, uv: str, *, baseline: bool) -> frozenset[Finding]:
    """Audit every graph a tree has; a baseline may predate some of them."""
    findings: set[Finding] = set()
    if (root / UV_LOCK).is_file():
        with tempfile.TemporaryDirectory(prefix="dependency-audit-") as temporary:
            exported = Path(temporary)
            _export_lock(uv, root, exported, frozen=baseline)
            findings.update(_pip_audit(UV_LOCK, ["--locked", str(exported)]))
    elif not baseline:
        raise AuditError(f"{UV_LOCK} is missing")
    for name in REQUIREMENT_LOCKS:
        lock = root / name
        if not lock.is_file():
            if baseline:
                continue
            raise AuditError(f"{name} is missing")
        findings.update(
            _pip_audit(name, ["--no-deps", "--disable-pip", "--requirement", str(lock)])
        )
    return frozenset(findings)


def _warn(message: str) -> None:
    """Report a non-blocking finding, as an annotation inside GitHub Actions."""
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::warning title=Dependency audit::{message}")
    else:
        print(f"warning: {message}", file=sys.stderr)


def _build_parser() -> argparse.ArgumentParser:
    """Build the command-line parser."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exceptions", type=Path, default=DEFAULT_EXCEPTIONS)
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--uv", default="uv", help="uv executable for lock export")
    parser.add_argument(
        "--report",
        type=Path,
        help="read existing pip-audit JSON for deterministic tests",
    )
    parser.add_argument(
        "--baseline-root",
        type=Path,
        help="pull-request base tree whose existing findings are only reported",
    )
    parser.add_argument(
        "--baseline-report",
        type=Path,
        help="read baseline pip-audit JSON for deterministic tests",
    )
    return parser


def _baseline(args: argparse.Namespace) -> frozenset[Finding] | None:
    """Return the base tree's findings, or None for the strict audit."""
    if args.baseline_report is not None:
        return _audit_findings(
            _load_json(args.baseline_report, source="baseline pip-audit report")
        )
    if args.baseline_root is None:
        return None
    if not args.baseline_root.is_dir():
        raise AuditError("the baseline tree is missing")
    return _tree_findings(args.baseline_root, args.uv, baseline=True)


def _run(args: argparse.Namespace) -> None:
    """Compare actual findings with reviewed exceptions and the base graph."""
    actual = (
        _audit_findings(_load_json(args.report, source="pip-audit report"))
        if args.report is not None
        else _tree_findings(args.root, args.uv, baseline=False)
    )
    allowed = _allowed_findings(_load_json(args.exceptions, source="exception config"))
    base = _baseline(args)
    unexpected = actual - allowed
    inherited: frozenset[Finding] = frozenset()
    if base is not None:
        # An advisory already affecting the same package in the base is not
        # caused by this change, even when the change moves to another
        # still-affected version.
        known = {(package, advisory) for package, _version, advisory in base}
        inherited = frozenset(
            finding for finding in unexpected if (finding[0], finding[2]) in known
        )
    introduced = sorted(unexpected - inherited)

    for finding in sorted(inherited):
        _warn(f"inherited from the base, strict on main: {_format_finding(finding)}")
    for finding in sorted(allowed - actual):
        _warn(f"stale vulnerability exception: {_format_finding(finding)}")
    if introduced:
        details = "\n".join(f"- {_format_finding(item)}" for item in introduced)
        label = (
            "vulnerabilities introduced by this change"
            if base is not None
            else "unexpected vulnerabilities"
        )
        raise AuditError(f"{label}:\n{details}")
    summary = (
        f"Dependency audit accepted {len(actual & allowed)} exact reviewed findings"
    )
    if base is not None:
        summary += f" and {len(inherited)} inherited from the base"
    print(summary)


def main(argv: list[str] | None = None) -> int:
    """Run the audit helper and return its process status."""
    try:
        _run(_build_parser().parse_args(argv))
    except AuditError as err:
        print(f"dependency audit error: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
