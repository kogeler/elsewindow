# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Version gate, CI gate, release state, publication, and PR body sync."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from tests.workflow_scripts import load_script

workflows = load_script("github_workflows")
github_api = load_script("github_api")
pr_body = load_script("pr_body")
WorkflowError = github_api.WorkflowError
REPOSITORY = "kogeler/elsewindow"
PREFIX = f"/repos/{REPOSITORY}"
SHA = "a" * 40
OLD_SHA = "b" * 40
TAG_OBJECT = "c" * 40
VERSION = "1.2.3"
TAG = f"v{VERSION}"
CHANGELOG = f"# Changelog\n\n## Unreleased\n\n## [{VERSION}] - 2026-12-13\n\n- Entry.\n"
NOTES = (
    "- Entry.\n\nFull changelog: "
    f"https://github.com/{REPOSITORY}/blob/{TAG}/CHANGELOG.md\n"
)
WHEEL = f"elsewindow-{VERSION}-py3-none-any.whl"
SDIST = f"elsewindow-{VERSION}.tar.gz"


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def assets_for(*, tweak: str = "") -> dict[str, bytes]:
    files = {
        name: f"{name}{tweak}".encode()
        for name in workflows.release_names(VERSION)
        if name != "SHA256SUMS.txt"
    }
    files["SHA256SUMS.txt"] = workflows.render_checksums(
        {name: digest(data) for name, data in files.items()}
    ).encode()
    return files


class FakeGitHub:
    """An in-memory repository with releases, tags, files, and pull requests."""

    repository = REPOSITORY

    def __init__(self) -> None:
        self.files: dict[tuple[str, str], str] = {}
        self.releases: list[dict[str, Any]] = []
        self.assets: dict[int, list[dict[str, Any]]] = {}
        self.data: dict[int, bytes] = {}
        self.refs: dict[str, dict[str, Any]] = {}
        self.annotated: dict[str, dict[str, Any]] = {}
        self.latest: dict[str, Any] | None = None
        self.pulls: dict[int, list[str | None]] = {}
        self.writes: list[tuple[str, str]] = []
        self.next_id = 1

    def path(self, suffix: str) -> str:
        return f"{PREFIX}{suffix}"

    def _id(self) -> int:
        self.next_id += 1
        return self.next_id

    def source(self, ref: str, version: str = VERSION) -> None:
        self.files[(ref, ".version")] = f"{version}\n"
        self.files[(ref, "CHANGELOG.md")] = CHANGELOG.replace(VERSION, version)

    def release(
        self,
        *,
        target: str = SHA,
        draft: bool = False,
        body: str = NOTES,
        files: dict[str, bytes] | None = None,
        tag: bool | None = None,
    ) -> dict[str, Any]:
        release = {
            "id": self._id(),
            "tag_name": TAG,
            "name": TAG,
            "body": body,
            "target_commitish": target,
            "draft": draft,
            "prerelease": False,
            "html_url": f"https://github.com/{REPOSITORY}/releases/{TAG}",
        }
        self.releases.append(release)
        self.assets[release["id"]] = []
        for name, data in (files or {}).items():
            self._add_asset(release["id"], name, data)
        if tag if tag is not None else not draft:
            self.tag(target)
        return release

    def tag(self, target: str, kind: str = "commit") -> None:
        self.refs[TAG] = {
            "ref": f"refs/tags/{TAG}",
            "object": {"type": kind, "sha": target},
        }

    def _add_asset(self, release_id: int, name: str, data: bytes) -> dict[str, Any]:
        asset = {"id": self._id(), "name": name, "size": len(data), "state": "uploaded"}
        self.assets[release_id].append(asset)
        self.data[asset["id"]] = data
        return asset

    def file(self, path: str, ref: str) -> str:
        try:
            return self.files[(ref, path)]
        except KeyError:
            raise WorkflowError(f"missing {path} at {ref}") from None

    def optional(self, path: str) -> Any:
        suffix = path.removeprefix(PREFIX)
        if suffix.startswith("/git/ref/tags/"):
            return self.refs.get(suffix.removeprefix("/git/ref/tags/"))
        if suffix.startswith("/releases/tags/"):
            tag = suffix.removeprefix("/releases/tags/")
            return next(
                (
                    dict(item)
                    for item in self.releases
                    if item["tag_name"] == tag and not item["draft"]
                ),
                None,
            )
        if suffix == "/releases/latest":
            return self.latest
        raise AssertionError(path)

    def paginate(self, path: str) -> list[dict[str, Any]]:
        suffix = path.removeprefix(PREFIX)
        if suffix == "/releases":
            return [dict(item) for item in self.releases]
        release_id = int(suffix.split("/")[2])
        return [dict(item) for item in self.assets[release_id]]

    def json(
        self,
        method: str,
        path: str,
        *,
        payload: Any = None,
        expected: tuple[int, ...] = (200,),
    ) -> Any:
        suffix = path.removeprefix(PREFIX)
        if method != "GET":
            self.writes.append((method, suffix))
        if method == "GET" and suffix.startswith("/git/tags/"):
            return self.annotated[suffix.removeprefix("/git/tags/")]
        if method == "POST" and suffix == "/releases":
            assert expected == (201,)
            assert payload["tag_name"] == payload["name"] == TAG
            return dict(
                self.release(
                    target=payload["target_commitish"],
                    draft=payload["draft"],
                    body=payload["body"],
                    tag=False,
                )
            )
        if method == "PATCH" and suffix.startswith("/releases/"):
            release = next(
                item
                for item in self.releases
                if item["id"] == int(suffix.split("/")[2])
            )
            release.update(payload)
            if not payload["draft"]:
                self.tag(payload["target_commitish"])
            return dict(release)
        if suffix.startswith("/pulls/"):
            number = int(suffix.split("/")[2])
            if method == "GET":
                return {"number": number, "body": self.pulls[number].pop(0)}
            self.pulls[number].append(payload["body"])
            return {"number": number, "body": payload["body"]}
        raise AssertionError((method, path))

    def download_asset(self, asset_id: int) -> bytes:
        return self.data[asset_id]

    def upload_asset(self, release_id: int, name: str, data: bytes) -> dict[str, Any]:
        self.writes.append(("UPLOAD", name))
        return dict(self._add_asset(release_id, name, data))


class PyPI:
    """Fake public PyPI transport; credentials must never reach it."""

    def __init__(self, answer: Any = 404) -> None:
        self.answer = answer

    def __call__(self, request: Any) -> Any:
        assert "Authorization" not in request.headers
        assert urlsplit(request.url).hostname == "pypi.org"
        if isinstance(self.answer, int):
            return github_api.Response(self.answer, {}, b"{}")
        return github_api.Response(200, {}, json.dumps(self.answer).encode())


def pypi_document(files: dict[str, bytes]) -> dict[str, Any]:
    kinds = {WHEEL: "bdist_wheel", SDIST: "sdist"}
    return {
        "info": {"name": "elsewindow", "version": VERSION},
        "urls": [
            {
                "filename": name,
                "packagetype": kinds[name],
                "size": len(files[name]),
                "digests": {"sha256": digest(files[name])},
                "yanked": False,
            }
            for name in (WHEEL, SDIST)
        ],
    }


def state(github: FakeGitHub, answer: Any = 404) -> Any:
    return workflows.release_state(
        github, SHA, ref="refs/heads/main", event="push", transport=PyPI(answer)
    )


# Version progression ---------------------------------------------------------


def repository(root: Path, version: str = VERSION) -> Path:
    (root / ".version").write_text(f"{version}\n", encoding="utf-8")
    (root / "pyproject.toml").write_text(
        '[project]\ndynamic = ["version"]\n'
        '[tool.setuptools.dynamic]\nversion = { file = ".version" }\n',
        encoding="utf-8",
    )
    (root / "CHANGELOG.md").write_text(
        CHANGELOG.replace(VERSION, version), encoding="utf-8"
    )
    return root


def test_version_gate_requires_an_increase_over_the_base(tmp_path: Path) -> None:
    github = FakeGitHub()
    github.source(OLD_SHA, "1.2.2")
    assert workflows.version_gate(github, repository(tmp_path), OLD_SHA) == VERSION
    github.source(OLD_SHA, "1.3.0")
    with pytest.raises(WorkflowError, match="must be greater"):
        workflows.version_gate(github, tmp_path, OLD_SHA)


def test_version_gate_accepts_only_published_or_recoverable_unchanged_versions(
    tmp_path: Path,
) -> None:
    github = FakeGitHub()
    github.source(OLD_SHA)
    root = repository(tmp_path)
    github.latest = {"tag_name": "v1.2.2"}
    # An unpublished version may be retried while it is still newer than history.
    assert workflows.version_gate(github, root, OLD_SHA) == VERSION
    github.latest = {"tag_name": TAG}
    with pytest.raises(WorkflowError, match="must be greater"):
        workflows.version_gate(github, root, OLD_SHA)
    github.release(files=assets_for())
    assert workflows.version_gate(github, root, OLD_SHA) == VERSION
    # A manual run without a base compares with 0.0.0.
    assert workflows.version_gate(github, root, "") == VERSION


def test_version_gate_validates_local_metadata(tmp_path: Path) -> None:
    root = repository(tmp_path)
    (root / "CHANGELOG.md").write_text("# Changelog\n", encoding="utf-8")
    with pytest.raises(WorkflowError, match="dated"):
        workflows.version_gate(FakeGitHub(), root, "")


# Required CI gate ------------------------------------------------------------


def test_ci_gate_allows_only_dependency_review_to_skip_outside_pull_requests() -> None:
    needs = {
        "quality": {"result": "success"},
        "dependency-review": {"result": "skipped"},
    }
    assert workflows.ci_failures(needs, "push") == []
    assert workflows.ci_failures(needs, "pull_request") == [
        "dependency-review was skipped"
    ]
    needs["live"] = {"result": "skipped"}
    needs["audit"] = {"result": "cancelled"}
    needs["codeql"] = {"result": "neutral"}
    assert workflows.ci_failures(needs, "workflow_call") == [
        "audit cancelled",
        "codeql reported an unknown result",
        "live was skipped",
    ]
    assert workflows.ci_failures({}, "push") == ["no CI job results were provided"]


def test_ci_result_command_reads_the_needs_context(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("CI_NEEDS", json.dumps({"quality": {"result": "failure"}}))
    assert workflows.main(["ci-result"]) == 1
    assert "::error::quality failure" in capsys.readouterr().out
    monkeypatch.setenv("CI_NEEDS", json.dumps({"quality": {"result": "success"}}))
    assert workflows.main(["ci-result"]) == 0
    monkeypatch.setenv("CI_NEEDS", "not json")
    assert workflows.main(["ci-result"]) == 1


# Release state ---------------------------------------------------------------


def test_new_version_requires_both_publication_targets() -> None:
    github = FakeGitHub()
    github.source(SHA)

    result = state(github)

    assert result.outputs() == {
        "github_required": "true",
        "pypi_required": "true",
        "release_required": "true",
    }


def test_complete_release_is_verified_against_its_annotated_tag() -> None:
    github = FakeGitHub()
    github.source(SHA, "1.2.3")
    github.source(OLD_SHA)
    files = assets_for()
    github.release(target=OLD_SHA, files=files)
    github.tag(TAG_OBJECT, kind="tag")
    github.annotated[TAG_OBJECT] = {"object": {"type": "commit", "sha": OLD_SHA}}
    # main advanced after the release; its own changelog is never consulted.
    github.files[(SHA, "CHANGELOG.md")] = "# Changelog\n"

    result = state(github, pypi_document(files))

    assert result.outputs() == {
        "github_required": "false",
        "pypi_required": "false",
        "release_required": "false",
    }


def test_pypi_without_github_and_draft_recovery_require_release_gates() -> None:
    github = FakeGitHub()
    github.source(SHA)
    files = assets_for()
    partial = {WHEEL: files[WHEEL]}
    github.release(draft=True, files=partial)

    result = state(github, pypi_document(files))

    assert result.outputs() == {
        "github_required": "true",
        "pypi_required": "false",
        "release_required": "true",
    }


@pytest.mark.parametrize(
    ("arrange", "message"),
    (
        (lambda github: github.release(files=assets_for()), "PyPI is missing"),
        (lambda github: github.tag(OLD_SHA), "points to"),
        (lambda github: github.release(draft=True, body="other"), "conflicting"),
        (
            lambda github: github.release(
                draft=True, files={WHEEL: assets_for(tweak="x")[WHEEL]}
            ),
            "conflicts with PyPI",
        ),
        (
            lambda github: github.release(
                draft=True, files={"SHA256SUMS.txt": b"premature\n"}
            ),
            "before every release artifact",
        ),
        (
            lambda github: github.release(files={WHEEL: assets_for()[WHEEL]}),
            "incomplete",
        ),
    ),
)
def test_conflicting_publication_state_fails_closed(arrange: Any, message: str) -> None:
    github = FakeGitHub()
    github.source(SHA)
    arrange(github)
    answer = 404 if message == "PyPI is missing" else pypi_document(assets_for())
    with pytest.raises(WorkflowError, match=message):
        state(github, answer)


def test_release_state_runs_only_for_main_pushes() -> None:
    github = FakeGitHub()
    github.source(SHA)
    with pytest.raises(WorkflowError, match="refusing release inspection"):
        workflows.release_state(
            github, SHA, ref="refs/heads/feature", event="push", transport=PyPI()
        )


# GitHub release publication -------------------------------------------------


def test_publication_creates_uploads_checksums_last_and_publishes() -> None:
    github = FakeGitHub()
    files = assets_for()

    url = workflows.publish_release(
        github, version=VERSION, body=NOTES, target=SHA, assets=files
    )

    assert url.endswith(f"/releases/{TAG}")
    uploads = [name for method, name in github.writes if method == "UPLOAD"]
    assert uploads == list(workflows.release_names(VERSION))
    assert github.writes[0][0] == "POST" and github.writes[-1][0] == "PATCH"
    assert github.releases[0]["draft"] is False
    assert github.refs[TAG]["object"] == {"type": "commit", "sha": SHA}


def test_publication_recovers_an_exact_draft_without_reuploading() -> None:
    github = FakeGitHub()
    files = assets_for()
    github.release(draft=True, files={WHEEL: files[WHEEL]})

    workflows.publish_release(
        github, version=VERSION, body=NOTES, target=SHA, assets=files
    )

    uploads = [name for method, name in github.writes if method == "UPLOAD"]
    assert uploads == [
        name for name in workflows.release_names(VERSION) if name != WHEEL
    ]
    assert not any(method == "POST" for method, _ in github.writes)


@pytest.mark.parametrize(
    "arrange",
    (
        lambda github: github.release(draft=True, files={WHEEL: b"different"}),
        lambda github: github.release(draft=True, body="other notes"),
        lambda github: github.release(draft=False),
        lambda github: github.tag(OLD_SHA),
    ),
)
def test_publication_refuses_conflicting_state(arrange: Any) -> None:
    github = FakeGitHub()
    arrange(github)
    with pytest.raises(WorkflowError):
        workflows.publish_release(
            github, version=VERSION, body=NOTES, target=SHA, assets=assets_for()
        )
    assert not any(method == "UPLOAD" for method, _ in github.writes)


def test_local_assets_require_the_exact_verified_inventory(tmp_path: Path) -> None:
    files = assets_for()
    for name, data in files.items():
        (tmp_path / name).write_bytes(data)
    assert workflows.local_assets(tmp_path, VERSION) == files
    (tmp_path / "SHA256SUMS.txt").write_text("broken\n", encoding="ascii")
    with pytest.raises(WorkflowError):
        workflows.local_assets(tmp_path, VERSION)


# Pull-request body ------------------------------------------------------------


def test_pr_body_sync_writes_only_unchanged_same_repository_bodies() -> None:
    github = FakeGitHub()
    event = {"pull_request": {"number": 7, "head": {"repo": {"full_name": REPOSITORY}}}}
    number = pr_body.same_repository_pull_request(event, REPOSITORY)
    github.pulls[number] = ["Manual text.", "Manual text."]

    assert pr_body.synchronize(github, number, CHANGELOG) is True
    written = github.pulls[number][-1]
    assert written is not None and written.startswith("Manual text.\n\n")
    assert pr_body.START_MARKER in written

    github.pulls[number] = ["first", "edited meanwhile"]
    with pytest.raises(pr_body.PullRequestBodyError, match="concurrent"):
        pr_body.synchronize(github, number, CHANGELOG)
    fork = {"pull_request": {"number": 8, "head": {"repo": {"full_name": "other/x"}}}}
    with pytest.raises(pr_body.PullRequestBodyError, match="fork"):
        pr_body.same_repository_pull_request(fork, REPOSITORY)
