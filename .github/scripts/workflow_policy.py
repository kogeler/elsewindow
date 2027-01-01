# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Enforce that workflows are triggers of pinned actions and make targets.

Standard-library only; `make workflow-policy` runs it on the real workflows and
unit tests run it on fixture workflows. Rules:

- every external action is pinned to one full commit SHA with a version comment;
- no workflow uses pull_request_target, actions/github-script, a multi-line
  run block, a working-directory, or a parent path;
- every run step is exactly one make invocation;
- only a step that calls the GitHub API receives the job token: a GitHub
  adapter or a target that resolves the Xpra fork's release;
- a pull_request trigger has no paths or branches filter, because a filtered
  required check never reports; only a workflow that just writes pull-request
  metadata, which is never required, may filter;
- the CI gate always reports and needs every other CI job.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = Path(".github/workflows")
GATE_WORKFLOW = "ci.yml"
GATE_JOB = "gate"
EXTERNAL_ACTION = re.compile(
    r"^\s*(?:-\s+)?uses:\s*([^@\s]+)@([0-9a-f]{40})\s+#\s+v[0-9][^\s]*$"
)
USES = re.compile(r"^\s*(?:-\s+)?uses:\s*(\S+)")
RUN = re.compile(r"^(\s*)(?:-\s+)?run:\s*(.*)$")
MAKE_RUN = re.compile(r"make(?: [A-Za-z0-9._=/-]+)+")
TOKEN = "GITHUB_TOKEN: ${{ github.token }}"
TOKEN_RUN = re.compile(
    r"make (?:github-[a-z-]+|xpra-provision-test|xpra-pin-check|live-test|container-test)(?: .*)?"
)
FILTER = re.compile(
    r"^ {4}(paths|paths-ignore|branches|branches-ignore):", re.MULTILINE
)


class WorkflowPolicyError(ValueError):
    """A workflow cannot be read."""


def trigger_block(workflow: str, event: str) -> str | None:
    """Return the indented body of one top-level ``on:`` event, if present."""
    lines = workflow.split("\n")
    for index, line in enumerate(lines):
        if line.rstrip() == f"  {event}:":
            body = []
            for following in lines[index + 1 :]:
                if following.strip() and not following.startswith("    "):
                    break
                body.append(following)
            return "\n".join(body)
    return None


def jobs(workflow: str) -> dict[str, str]:
    """Return every job's key and indented body."""
    if "\njobs:\n" not in workflow:
        return {}
    section = workflow.split("\njobs:\n", 1)[1]
    found: dict[str, str] = {}
    current: str | None = None
    for line in section.split("\n"):
        header = re.fullmatch(r"  ([A-Za-z0-9_-]+):", line)
        if header is not None:
            current = header.group(1)
            found[current] = ""
        elif current is not None and (line.startswith("    ") or not line.strip()):
            found[current] += line + "\n"
        elif line.strip() and not line.startswith("#"):
            current = None
    return found


def steps(job: str) -> list[str]:
    """Split one job body into its steps."""
    return [part for part in re.split(r"\n(?=      - )", job) if part.strip()][1:]


def _needs(job: str) -> list[str]:
    block = re.search(
        r"^    needs:\n((?:      - [A-Za-z0-9_-]+\n)+)", job, re.MULTILINE
    )
    if block is None:
        single = re.search(r"^    needs: ([A-Za-z0-9_-]+)$", job, re.MULTILINE)
        return [single.group(1)] if single else []
    return re.findall(r"^      - ([A-Za-z0-9_-]+)$", block.group(1), re.MULTILINE)


def workflow_violations(name: str, content: str) -> list[str]:
    """Return every rule one workflow breaks."""
    found: list[str] = []
    lines = content.split("\n")
    if trigger_block(content, "pull_request_target") is not None:
        found.append(f"{name}: uses pull_request_target")
    for marker in ("working-directory:", "../"):
        if marker in content:
            found.append(f"{name}: contains {marker!r}")
    for line in lines:
        used = USES.match(line)
        if used is None:
            continue
        target = used.group(1)
        if target.startswith("./"):
            continue
        if target.startswith("actions/github-script"):
            found.append(f"{name}: runs actions/github-script")
        if EXTERNAL_ACTION.match(line) is None:
            found.append(f"{name}: action {target} is not pinned to a commit SHA")
    for line in lines:
        command = RUN.match(line)
        if command is None:
            continue
        value = command.group(2).strip()
        if MAKE_RUN.fullmatch(value) is None:
            found.append(f"{name}: run step is not one make invocation: {value!r}")
    for job_name, job in jobs(content).items():
        for step in steps(job):
            if TOKEN not in step:
                continue
            command = re.search(r"run:\s*(.*)", step)
            if command is None or TOKEN_RUN.fullmatch(command.group(1).strip()) is None:
                found.append(
                    f"{name}: {job_name} gives the job token to a step that is not "
                    "known to call the GitHub API"
                )
    pull_request = trigger_block(content, "pull_request")
    metadata_only = "pull-requests: write" in content
    if pull_request is not None and not metadata_only:
        for key in FILTER.findall(pull_request):
            found.append(f"{name}: pull_request trigger has a {key} filter")
    return found


def gate_violations(name: str, content: str) -> list[str]:
    """Require the CI gate to always report and to need every other job."""
    defined = jobs(content)
    gate = defined.get(GATE_JOB)
    if gate is None:
        return [f"{name}: has no {GATE_JOB} job"]
    found: list[str] = []
    if not re.search(r"^    if: always\(\)$", gate, re.MULTILINE):
        found.append(f"{name}: the {GATE_JOB} job does not always report")
    others = [job for job in defined if job != GATE_JOB]
    if sorted(_needs(gate)) != sorted(others):
        missing = sorted(set(others) - set(_needs(gate)))
        found.append(f"{name}: the {GATE_JOB} job does not need {', '.join(missing)}")
    if list(defined)[-1] != GATE_JOB:
        found.append(f"{name}: the {GATE_JOB} job is not the last job")
    return found


def violations(root: Path) -> list[str]:
    """Return every workflow rule the repository breaks."""
    directory = root / WORKFLOWS
    paths = sorted(directory.glob("*.yml"))
    if not paths:
        raise WorkflowPolicyError("no workflows found")
    found: list[str] = []
    for path in paths:
        content = path.read_text(encoding="utf-8")
        found.extend(workflow_violations(path.name, content))
        if path.name == GATE_WORKFLOW:
            found.extend(gate_violations(path.name, content))
    if not (directory / GATE_WORKFLOW).is_file():
        found.append(f"{GATE_WORKFLOW} is missing")
    return found


def main(argv: list[str] | None = None) -> int:
    """Check the workflows and return a process status."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    arguments = parser.parse_args(argv)
    try:
        problems = violations(arguments.root.resolve())
    except (OSError, UnicodeError, WorkflowPolicyError) as error:
        print(f"workflow policy error: {error}", file=sys.stderr)
        return 1
    for problem in problems:
        print(f"workflow policy: {problem}", file=sys.stderr)
    if problems:
        return 1
    print("workflow policy passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
