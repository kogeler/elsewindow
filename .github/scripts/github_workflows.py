# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Decisions and GitHub API work of the CI and release workflows.

Each subcommand backs exactly one ``make github-*`` target:

  version-gate     compare .version with the exact base and publication state
  ci-result        fail the required CI gate unless every CI job succeeded
  release-state    inspect the exact PyPI and GitHub state of .version
  release-publish  verify the gated files and publish the exact GitHub release

GitHub values arrive through the Actions environment (``GITHUB_REPOSITORY``,
``GITHUB_SHA``, ``GITHUB_REF``, ``GITHUB_EVENT_NAME``, ``GITHUB_TOKEN``,
``GITHUB_OUTPUT``), never through Make text.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import sys
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

SCRIPTS = Path(__file__).resolve().parent
ROOT = SCRIPTS.parents[1]


def _load(name: str, path: Path) -> ModuleType:
    """Load a sibling module by exact path, independent of sys.path."""
    existing = sys.modules.get(name)
    if existing is not None and getattr(existing, "__file__", None) == str(path):
        return existing
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


github_api = _load("github_api", SCRIPTS / "github_api.py")
version_policy = _load("version", SCRIPTS / "version.py")
pypi_release = _load("verify_pypi_release", SCRIPTS / "verify_pypi_release.py")
release_inventory = _load("release_inventory", SCRIPTS / "release_inventory.py")

WorkflowError = github_api.WorkflowError
ZERO_SHA = "0" * 40
PYPI_PROJECT = "elsewindow"
PYPI_VERSION_URL = "https://pypi.org/pypi/{project}/{version}/json"
CHECKSUM_FILE = "SHA256SUMS.txt"
CI_RESULTS = frozenset({"success", "failure", "cancelled", "skipped"})
# Dependency review needs a pull request; every other job always runs.
PULL_REQUEST_ONLY_JOBS = frozenset({"dependency-review"})
MAX_TAG_DEPTH = 8
SHA256 = re.compile(r"[0-9a-f]{64}")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _commit(value: str, *, source: str) -> str:
    if github_api.COMMIT_SHA.fullmatch(value) is None:
        raise WorkflowError(f"{source} is not a full commit SHA")
    return value


def _positive_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _version(value: str, *, source: str) -> Any:
    try:
        return version_policy.Version.parse(value, source=source)
    except version_policy.VersionError as error:
        raise WorkflowError(str(error)) from None


def tag_name(version: object) -> str:
    """Return the Git tag and release name of one version."""
    return f"v{version}"


def release_names(version: str) -> tuple[str, ...]:
    """Return the complete GitHub release inventory, checksums last."""
    return (
        f"elsewindow-{version}-py3-none-any.whl",
        f"elsewindow-{version}.tar.gz",
        "elsewindow-linux-amd64",
        # arm64: disabled until the Xpra fork publishes arm64 standalone builds.
        # "elsewindow-linux-arm64",
        CHECKSUM_FILE,
    )


def render_checksums(digests: Mapping[str, str]) -> str:
    """Render SHA256SUMS.txt exactly as tools/checksums.py writes it."""
    return "".join(f"{digests[name]}  {name}\n" for name in sorted(digests))


# Version progression ---------------------------------------------------------


def version_gate(github: Any, root: Path, base_ref: str) -> str:
    """Require a published unchanged version or a strictly increasing one."""
    try:
        current = version_policy.validate(root)
    except version_policy.VersionError as error:
        raise WorkflowError(str(error)) from None
    base = _version("0.0.0", source="base version")
    if base_ref and base_ref != ZERO_SHA:
        _commit(base_ref, source="BASE_REF")
        base = _version(github.file(".version", base_ref), source="base .version")

    release = github.optional(
        github.path(f"/releases/tags/{urllib.parse.quote(tag_name(current))}")
    )
    published_current = (
        isinstance(release, dict)
        and release.get("draft") is False
        and release.get("prerelease") is False
    )
    unpublished = None
    if current == base and not published_current:
        latest = github.optional(github.path("/releases/latest"))
        tag = latest.get("tag_name") if isinstance(latest, dict) else "v0.0.0"
        if not isinstance(tag, str) or not tag.startswith("v"):
            raise WorkflowError("latest release is not a stable vX.Y.Z tag")
        unpublished = _version(tag.removeprefix("v"), source="latest release")
    if current != base or not published_current:
        try:
            version_policy.require_increment(current, base, unpublished)
        except version_policy.VersionError as error:
            raise WorkflowError(str(error)) from None
    return str(current)


# Required CI gate ------------------------------------------------------------


def ci_failures(needs: object, event_name: str) -> list[str]:
    """Return every reason the aggregate CI gate must fail."""
    if not isinstance(needs, dict) or not needs:
        return ["no CI job results were provided"]
    failures: list[str] = []
    for job, state in sorted(needs.items()):
        result = state.get("result") if isinstance(state, dict) else None
        if result not in CI_RESULTS:
            failures.append(f"{job} reported an unknown result")
        elif result == "skipped":
            # GitHub treats a skipped required check as passing, so only a job
            # that cannot run outside a pull request may be skipped there.
            if event_name == "pull_request" or job not in PULL_REQUEST_ONLY_JOBS:
                failures.append(f"{job} was skipped")
        elif result != "success":
            failures.append(f"{job} {result}")
    return failures


# Release state ---------------------------------------------------------------


def _release_for(github: Any, tag: str) -> dict[str, Any] | None:
    releases = github.paginate(github.path("/releases"))
    matches = [item for item in releases if item.get("tag_name") == tag]
    if len(matches) > 1:
        raise WorkflowError(f"multiple GitHub releases use {tag}")
    return matches[0] if matches else None


def tagged_commit(github: Any, tag: str) -> str | None:
    """Resolve a tag, lightweight or annotated, to its commit, if it exists."""
    reference = github.optional(github.path(f"/git/ref/tags/{urllib.parse.quote(tag)}"))
    if reference is None:
        return None
    target = reference.get("object") if isinstance(reference, dict) else None
    for _depth in range(MAX_TAG_DEPTH):
        if not isinstance(target, dict) or target.get("type") != "tag":
            break
        sha = _commit(str(target.get("sha")), source=f"tag {tag} object")
        annotated = github.json("GET", github.path(f"/git/tags/{sha}"))
        target = annotated.get("object") if isinstance(annotated, dict) else None
    if not isinstance(target, dict) or target.get("type") != "commit":
        raise WorkflowError(f"tag {tag} does not resolve to a commit")
    return _commit(str(target.get("sha")), source=f"tag {tag} commit")


def _asset_list(github: Any, release_id: object) -> list[dict[str, Any]]:
    if not _positive_int(release_id):
        raise WorkflowError("release has no valid identifier")
    return list(github.paginate(github.path(f"/releases/{release_id}/assets")))


def _release_files(
    github: Any, release: dict[str, Any], version: str
) -> tuple[dict[str, tuple[int, str]], str | None]:
    """Download every asset: name to size and SHA-256, and the checksum text."""
    expected = set(release_names(version))
    files: dict[str, tuple[int, str]] = {}
    checksums: str | None = None
    for asset in _asset_list(github, release.get("id")):
        name = asset.get("name")
        size = asset.get("size")
        if (
            name not in expected
            or name in files
            or asset.get("state") != "uploaded"
            or not _positive_int(size)
        ):
            raise WorkflowError(f"unexpected or invalid GitHub asset {name}")
        data = github.download_asset(asset.get("id"))
        if len(data) != size:
            raise WorkflowError(f"GitHub asset size changed for {name}")
        files[str(name)] = (len(data), _sha256(data))
        if name == CHECKSUM_FILE:
            checksums = data.decode("ascii", "replace")
    return files, checksums


def pypi_files(
    version: str,
    *,
    transport: Callable[..., Any] = github_api.urllib_transport,
) -> dict[str, tuple[int, str]] | None:
    """Return the complete PyPI release, or None when PyPI has no such version."""
    url = PYPI_VERSION_URL.format(
        project=PYPI_PROJECT, version=urllib.parse.quote(version)
    )
    status, document = github_api.public_json(url, transport=transport)
    if status == 404:
        return None
    if status != 200:
        raise WorkflowError(f"PyPI answered HTTP {status} for {PYPI_PROJECT} {version}")
    try:
        published: dict[str, tuple[int, str]] = pypi_release.published_files(
            document, project=PYPI_PROJECT, version=version
        )
    except pypi_release.PyPIReleaseError as error:
        raise WorkflowError(f"PyPI {PYPI_PROJECT} {version}: {error}") from None
    return published


@dataclass(frozen=True)
class ReleaseState:
    """What of the current version still needs publication."""

    version: str
    github_required: bool
    pypi_required: bool

    @property
    def release_required(self) -> bool:
        """Whether the reusable CI gate has to produce release candidates."""
        return self.github_required or self.pypi_required

    def outputs(self) -> dict[str, str]:
        """Render step outputs."""
        return {
            "github_required": str(self.github_required).lower(),
            "pypi_required": str(self.pypi_required).lower(),
            "release_required": str(self.release_required).lower(),
        }


def release_state(
    github: Any,
    sha: str,
    *,
    ref: str,
    event: str,
    transport: Callable[..., Any] = github_api.urllib_transport,
) -> ReleaseState:
    """Inspect only the current version; a complete release is verified, not redone."""
    if ref != "refs/heads/main" or event != "push":
        raise WorkflowError(f"refusing release inspection for {event} of {ref}")
    _commit(sha, source="GITHUB_SHA")
    version = str(_version(github.file(".version", sha), source=".version"))
    tag = tag_name(version)

    release = _release_for(github, tag)
    tag_commit = tagged_commit(github, tag)
    published = release is not None and release.get("draft") is False
    if not published and tag_commit is not None and tag_commit != sha:
        raise WorkflowError(f"tag {tag} points to {tag_commit}, not {sha}")
    if release is None and tag_commit is not None:
        raise WorkflowError(f"tag {tag} exists without its release")
    if published and tag_commit is None:
        raise WorkflowError(f"published release {tag} has no tag")
    release_commit = tag_commit if published and tag_commit is not None else sha
    release_version = github.file(".version", release_commit).strip()
    if release_version != version:
        raise WorkflowError(
            f"release source {release_commit} contains .version {release_version}"
        )
    try:
        notes = version_policy.release_notes(
            github.file("CHANGELOG.md", release_commit),
            _version(version, source=".version"),
            github.repository,
        )
    except version_policy.VersionError as error:
        raise WorkflowError(str(error)) from None

    github_files: dict[str, tuple[int, str]] = {}
    checksum: str | None = None
    if release is not None:
        if (
            release.get("name") != tag
            or release.get("body") != notes
            or release.get("target_commitish") != release_commit
            or release.get("prerelease") is not False
        ):
            raise WorkflowError(f"GitHub release {tag} has conflicting metadata")
        github_files, checksum = _release_files(github, release, version)

    published_pypi = pypi_files(version, transport=transport)
    for name, fact in (published_pypi or {}).items():
        if name in github_files and github_files[name] != fact:
            raise WorkflowError(f"GitHub asset {name} conflicts with PyPI")
    names = release_names(version)
    if checksum is not None:
        artifacts = [name for name in names if name != CHECKSUM_FILE]
        if not all(name in github_files for name in artifacts):
            raise WorkflowError("GitHub checksums exist before every release artifact")
        expected = render_checksums({name: github_files[name][1] for name in artifacts})
        if checksum != expected:
            raise WorkflowError("GitHub checksum asset conflicts with release bytes")

    github_required = True
    if published:
        if set(github_files) != set(names):
            raise WorkflowError(f"published release {tag} is incomplete")
        if published_pypi is None:
            raise WorkflowError("GitHub publication exists while PyPI is missing")
        github_required = False
    return ReleaseState(version, github_required, published_pypi is None)


# GitHub release publication -------------------------------------------------


def local_assets(directory: Path, version: str) -> dict[str, bytes]:
    """Read the gated release files after their inventory was verified."""
    try:
        release_inventory.local_facts(directory, version=version)
    except release_inventory.ReleaseInventoryError as error:
        raise WorkflowError(str(error)) from None
    assets: dict[str, bytes] = {}
    for name in release_names(version):
        path = directory / name
        if path.is_symlink() or not path.is_file():
            raise WorkflowError(f"release asset is not a regular file: {name}")
        assets[name] = path.read_bytes()
    return assets


def publish_release(
    github: Any,
    *,
    version: str,
    body: str,
    target: str,
    assets: Mapping[str, bytes],
) -> str:
    """Create or recover one exact draft, verify every byte, then publish it."""
    tag = tag_name(_version(version, source=".version"))
    _commit(target, source="GITHUB_SHA")
    if not body.strip():
        raise WorkflowError("release notes are empty")
    if tuple(assets) != release_names(version) or not all(assets.values()):
        raise WorkflowError("release assets are incomplete or empty")
    local = {name: (len(data), _sha256(data)) for name, data in assets.items()}

    reference = github.optional(github.path(f"/git/ref/tags/{urllib.parse.quote(tag)}"))
    target_object = reference.get("object") if isinstance(reference, dict) else None
    if reference is not None and (
        not isinstance(target_object, dict)
        or target_object.get("type") != "commit"
        or target_object.get("sha") != target
    ):
        raise WorkflowError(f"tag {tag} conflicts with {target}")
    release = _release_for(github, tag)
    if release is None and reference is not None:
        raise WorkflowError(f"tag {tag} exists without a recoverable draft")
    if release is not None:
        if (
            release.get("draft") is not True
            or release.get("name") != tag
            or release.get("body") != body
            or release.get("target_commitish") != target
            or release.get("prerelease") is not False
        ):
            raise WorkflowError(f"existing release {tag} is not an exact draft")
    else:
        release = github.json(
            "POST",
            github.path("/releases"),
            payload={
                "tag_name": tag,
                "target_commitish": target,
                "name": tag,
                "body": body,
                "draft": True,
                "prerelease": False,
            },
            expected=(201,),
        )
        if not isinstance(release, dict):
            raise WorkflowError("GitHub returned an invalid draft release")
    release_id = release.get("id")

    present: set[str] = set()
    for asset in _asset_list(github, release_id):
        name = str(asset.get("name"))
        expected = local.get(name)
        if expected is None or name in present or asset.get("state") != "uploaded":
            raise WorkflowError(f"unexpected or duplicate draft asset {name}")
        data = github.download_asset(asset.get("id"))
        if (len(data), _sha256(data)) != expected:
            raise WorkflowError(f"draft asset {name} conflicts with gated bytes")
        present.add(name)
    # The checksum file goes last, after every file it describes.
    for name, data in assets.items():
        if name in present:
            continue
        uploaded = github.upload_asset(release_id, name, data)
        if (
            not isinstance(uploaded, dict)
            or uploaded.get("name") != name
            or uploaded.get("state") != "uploaded"
            or uploaded.get("size") != len(data)
        ):
            raise WorkflowError(f"release upload was not verified: {name}")

    final = _asset_list(github, release_id)
    if len(final) != len(local):
        raise WorkflowError("final draft asset inventory is incomplete")
    for asset in final:
        name = str(asset.get("name"))
        expected = local.get(name)
        if (
            expected is None
            or asset.get("state") != "uploaded"
            or asset.get("size") != expected[0]
        ):
            raise WorkflowError(f"final draft asset metadata conflicts: {name}")
        if _sha256(github.download_asset(asset.get("id"))) != expected[1]:
            raise WorkflowError(f"final draft asset hash conflicts: {name}")

    payload = {
        "tag_name": tag,
        "target_commitish": target,
        "name": tag,
        "body": body,
        "draft": False,
        "prerelease": False,
    }
    published = github.json(
        "PATCH", github.path(f"/releases/{release_id}"), payload=payload
    )
    if not isinstance(published, dict) or any(
        published.get(key) != value for key, value in payload.items()
    ):
        raise WorkflowError(f"published release {tag} failed exact verification")
    return str(published.get("html_url", tag))


# Command line ----------------------------------------------------------------


def _environment(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise WorkflowError(f"{name} is required")
    return value


def _client() -> Any:
    return github_api.GitHub.from_environment()


def _command_version_gate(arguments: argparse.Namespace) -> None:
    checked = version_gate(_client(), arguments.root, os.environ.get("BASE_REF", ""))
    print(checked)


def _command_ci_result(_arguments: argparse.Namespace) -> None:
    try:
        needs = json.loads(_environment("CI_NEEDS"))
    except json.JSONDecodeError as error:
        raise WorkflowError("CI_NEEDS is not JSON") from error
    failures = ci_failures(needs, os.environ.get("GITHUB_EVENT_NAME", ""))
    for failure in failures:
        github_api.annotate("error", failure)
    if failures:
        raise WorkflowError("at least one CI job did not succeed")
    print(f"every CI job succeeded: {', '.join(sorted(needs))}")


def _command_release_state(_arguments: argparse.Namespace) -> None:
    state = release_state(
        _client(),
        _environment("GITHUB_SHA"),
        ref=_environment("GITHUB_REF"),
        event=_environment("GITHUB_EVENT_NAME"),
    )
    github_api.annotate(
        "notice",
        f"Publication state of {state.version}: release required="
        f"{state.release_required}, PyPI required={state.pypi_required}, "
        f"GitHub required={state.github_required}",
    )
    github_api.write_outputs(state.outputs())


def _command_release_publish(arguments: argparse.Namespace) -> None:
    version = github_api.stable_version(
        (arguments.root / ".version").read_text(encoding="utf-8"), source=".version"
    )
    try:
        # The GitHub release follows PyPI and must carry its exact bytes.
        pypi_release.verify(
            project=PYPI_PROJECT, version=version, dist_dir=arguments.dist
        )
    except pypi_release.PyPIReleaseError as error:
        raise WorkflowError(str(error)) from None
    url = publish_release(
        _client(),
        version=version,
        body=arguments.notes.read_text(encoding="utf-8"),
        target=_environment("GITHUB_SHA"),
        assets=local_assets(arguments.dist, version),
    )
    github_api.annotate("notice", f"Published {url}")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--root", type=Path, default=ROOT)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("version-gate").set_defaults(run=_command_version_gate)
    commands.add_parser("ci-result").set_defaults(run=_command_ci_result)
    commands.add_parser("release-state").set_defaults(run=_command_release_state)
    publish = commands.add_parser("release-publish")
    publish.add_argument("--dist", type=Path, required=True)
    publish.add_argument("--notes", type=Path, required=True)
    publish.set_defaults(run=_command_release_publish)
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run one workflow adapter and return its exit status."""
    arguments = _parser().parse_args(argv)
    arguments.root = arguments.root.resolve()
    try:
        arguments.run(arguments)
    except (WorkflowError, OSError, UnicodeError) as error:
        github_api.annotate("error", str(error))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
