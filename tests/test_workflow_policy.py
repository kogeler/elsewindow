# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""The workflow validator, exercised only on fixture workflows."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.workflow_scripts import load_script

policy = load_script("workflow_policy")
PIN = "actions/checkout@" + "a" * 40 + " # v1.0.0"

CI = f"""name: CI

on:
  pull_request:
  push:
    branches:
      - main

jobs:
  quality:
    runs-on: ubuntu-26.04
    steps:
      - name: Check out
        uses: {PIN}
      - name: Check
        run: make check SYSTEM_PYTHON=python

  version:
    runs-on: ubuntu-26.04
    steps:
      - name: Compare
        env:
          GITHUB_TOKEN: ${{{{ github.token }}}}
        run: make github-version-check

  gate:
    name: CI gate
    if: always()
    needs:
      - quality
      - version
    runs-on: ubuntu-26.04
    steps:
      - name: Decide
        run: make github-ci-result
"""

METADATA = """name: PR body

on:
  pull_request:
    paths:
      - CHANGELOG.md

jobs:
  update:
    permissions:
      pull-requests: write
    steps:
      - name: Sync
        env:
          GITHUB_TOKEN: ${{ github.token }}
        run: make github-pr-body
"""


def _workflows(root: Path, files: dict[str, str]) -> Path:
    directory = root / ".github/workflows"
    directory.mkdir(parents=True, exist_ok=True)
    for name, content in files.items():
        (directory / name).write_text(content, encoding="utf-8")
    return root


def test_triggers_of_pinned_actions_and_make_targets_pass(tmp_path: Path) -> None:
    root = _workflows(tmp_path, {"ci.yml": CI, "pr-body.yml": METADATA})
    assert policy.violations(root) == []
    assert policy.main(["--root", str(root)]) == 0


@pytest.mark.parametrize(
    ("target", "allowed"),
    [
        ("container-test SYSTEM_PYTHON=python", True),
        ("container-test-host SYSTEM_PYTHON=python", False),
        ("container-tests", False),
    ],
)
def test_only_targets_that_ask_github_get_the_token(
    target: str, allowed: bool, tmp_path: Path
) -> None:
    changed = CI.replace("make github-version-check", f"make {target}")
    root = _workflows(tmp_path, {"ci.yml": changed})
    assert any("job token" in item for item in policy.violations(root)) is not allowed


@pytest.mark.parametrize(
    ("old", "new", "problem"),
    (
        (PIN, "actions/checkout@v1", "not pinned"),
        (PIN, "actions/github-script@" + "b" * 40 + " # v9.0.0", "github-script"),
        (
            "run: make check SYSTEM_PYTHON=python",
            "run: |\n          make check",
            "not one make invocation",
        ),
        ("run: make check SYSTEM_PYTHON=python", "run: python check.py", "make"),
        ("run: make github-version-check", "run: make audit", "job token"),
        ("  pull_request:\n", "  pull_request:\n    paths:\n      - doc/**\n", "paths"),
        ("  pull_request:\n", "  pull_request_target:\n", "pull_request_target"),
        ("      - version\n", "", "does not need version"),
        ("    if: always()\n", "", "always report"),
        ("      - name: Check\n", "      - working-directory: x\n", "working"),
    ),
)
def test_each_workflow_rule_is_enforced(
    tmp_path: Path, old: str, new: str, problem: str
) -> None:
    assert old in CI
    root = _workflows(tmp_path, {"ci.yml": CI.replace(old, new, 1)})
    found = policy.violations(root)
    assert any(problem in item for item in found), found
    assert policy.main(["--root", str(root)]) == 1


def test_only_metadata_workflows_may_filter_pull_requests(tmp_path: Path) -> None:
    unprivileged = METADATA.replace("      pull-requests: write\n", "")
    root = _workflows(tmp_path, {"ci.yml": CI, "pr-body.yml": unprivileged})
    assert any("paths filter" in item for item in policy.violations(root))


def test_gate_must_be_the_last_job_and_the_gate_workflow_must_exist(
    tmp_path: Path,
) -> None:
    later = CI + "\n  late:\n    runs-on: ubuntu-26.04\n"
    root = _workflows(tmp_path, {"ci.yml": later})
    found = policy.violations(root)
    assert any("not the last job" in item for item in found)
    assert any("does not need late" in item for item in found)
    other = _workflows(tmp_path / "other", {"pages.yml": METADATA})
    assert any("ci.yml is missing" in item for item in policy.violations(other))
    with pytest.raises(policy.WorkflowPolicyError):
        policy.violations(tmp_path / "empty")
