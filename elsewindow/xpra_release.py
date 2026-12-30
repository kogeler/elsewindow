# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Resolve and verify one standalone release of the maintained Xpra fork."""

from __future__ import annotations

import dataclasses
import http.client
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from typing import Any, Final

from . import xpra_host

REPOSITORY: Final = "kogeler/xpra"
API: Final = f"https://api.github.com/repos/{REPOSITORY}"
RELEASES_API: Final = f"{API}/releases"
TAG_REF_API: Final = f"{API}/git/ref/tags"
TAG_PREFIX: Final = "standalone-"
LATEST: Final = "latest"
MARKER_OWNER: Final = "xpra-standalone-release"
MARKER_PREFIX: Final = "<!-- xpra-standalone-release:"
MARKER_PATTERN: Final = re.compile(
    r"^<!-- xpra-standalone-release: (\{.*\}) -->$", re.MULTILINE
)
MARKER_KEYS: Final = frozenset({"commit", "owner", "run_id", "schema", "tag"})
VERSION_PATTERN: Final = re.compile(r"[0-9]+(?:\.[0-9]+)+-r[0-9]+-[0-9]+")
OFF: Final = "off"
API_HOSTS: Final = frozenset({"api.github.com"})
COMMIT_PATTERN: Final = re.compile(r"[0-9a-f]{40}")
MAX_RELEASE_PAGES: Final = 100
RELEASES_PER_PAGE: Final = 100
MAX_JSON_BYTES: Final = 32 * 1024 * 1024


class ReleaseError(RuntimeError):
    """The public release state does not satisfy the contract with the fork."""


@dataclasses.dataclass(frozen=True, slots=True)
class ReleaseAsset:
    """One immutable file of a GitHub release."""

    asset_id: int
    name: str
    size: int
    sha256: str
    url: str

    def request(self) -> dict[str, Any]:
        """Return what a host needs to download exactly this file."""
        return {"url": self.url, "size": self.size, "sha256": self.sha256}


@dataclasses.dataclass(frozen=True, slots=True)
class ForkRelease:
    """One canonical standalone release of the Xpra fork."""

    release_id: int
    version: str
    commit: str
    published_at: str
    assets: tuple[ReleaseAsset, ...]

    @property
    def tag(self) -> str:
        return f"{TAG_PREFIX}{self.version}"

    def executable(self, system: str, architecture: str) -> ReleaseAsset:
        """Return the one executable for a system."""
        name = f"xpra-{self.version}-{system}-{architecture}"
        for asset in self.assets:
            if asset.name == name:
                return asset
        raise ReleaseError(
            f"the Xpra release {self.version} has no build for {system} {architecture}"
        )


def _integer(value: Any, name: str) -> int:
    if type(value) is not int or value <= 0:
        raise ReleaseError(f"{name} is not a positive integer")
    return value


def _string(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value or not value.isprintable():
        raise ReleaseError(f"{name} is not a safe nonempty string")
    return value


def _mapping(value: Any, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ReleaseError(f"{name} is not an object")
    return value


def release_version(value: str) -> str:
    """Validate a version of the fork; its exact release tag means the same."""
    version = value.removeprefix(TAG_PREFIX)
    if VERSION_PATTERN.fullmatch(version) is None:
        raise ValueError(
            "must be a release version of the Xpra fork, such as 8.0-r44374-7"
        )
    return version


def release_order(release: Mapping[str, Any]) -> tuple[tuple[int, ...], str]:
    """Order releases by version; a tag that is no version comes before all.

    The date decides only between equals: a fix of an older version can be
    published last. GitHub's UTC times sort as text.
    """
    version = str(release.get("tag_name")).removeprefix(TAG_PREFIX)
    numbers: tuple[int, ...] = ()
    if VERSION_PATTERN.fullmatch(version) is not None:
        upstream, revision, fork = version.split("-")
        numbers = (*map(int, upstream.split(".")), int(revision[1:]), int(fork))
    return numbers, str(release.get("published_at") or "")


def is_standalone(release: Mapping[str, Any]) -> bool:
    """Tell a published standalone release from drafts and other releases."""
    return (
        release.get("draft") is False
        and release.get("prerelease") is False
        and MARKER_PREFIX in (release.get("body") or "")
    )


def parse_release(value: Any) -> ForkRelease:
    """Verify one API release: its marker, identity and executables."""
    release = _mapping(value, "release")
    body = release.get("body")
    body = body if isinstance(body, str) else ""
    # GitHub may return the body with CRLF line endings.
    matches = MARKER_PATTERN.findall(body.replace("\r\n", "\n"))
    if len(matches) != 1 or body.count(MARKER_PREFIX) != 1:
        raise ReleaseError("the release has no single standalone marker")
    try:
        marker = _mapping(json.loads(matches[0]), "release marker")
    except json.JSONDecodeError as error:
        raise ReleaseError("the release marker is invalid JSON") from error
    if (
        set(marker) != MARKER_KEYS
        or marker["schema"] != 1
        or marker["owner"] != MARKER_OWNER
    ):
        raise ReleaseError("the release marker is not canonical")
    tag = _string(release.get("tag_name"), "release tag")
    version = tag.removeprefix(TAG_PREFIX)
    if (
        tag != marker["tag"]
        or tag != f"{TAG_PREFIX}{version}"
        or VERSION_PATTERN.fullmatch(version) is None
    ):
        raise ReleaseError("the release tag does not match its marker")
    commit = _string(marker["commit"], "release commit")
    if (
        COMMIT_PATTERN.fullmatch(commit) is None
        or release.get("target_commitish") != commit
    ):
        raise ReleaseError("the release target does not match its marker")

    raw_assets = release.get("assets")
    if not isinstance(raw_assets, list):
        raise ReleaseError("the release has no asset list")
    assets: list[ReleaseAsset] = []
    for raw in raw_assets:
        asset = _mapping(raw, "release asset")
        name = _string(asset.get("name"), "release asset name")
        match = xpra_host.BUILD_NAME.fullmatch(name)
        if match is None or match["version"] != version:
            continue  # checksums, build manifests and the document
        if any(item.name == name for item in assets):
            raise ReleaseError("the release contains a duplicate asset")
        digest = _string(asset.get("digest"), f"{name} digest")
        sha256 = digest.removeprefix("sha256:")
        if digest == sha256 or xpra_host.SHA256.fullmatch(sha256) is None:
            raise ReleaseError(f"{name} has no SHA-256 digest")
        size = _integer(asset.get("size"), f"{name} size")
        if size > xpra_host.MAX_BUILD_BYTES:
            raise ReleaseError(f"{name} is too large")
        try:
            url = xpra_host.safe_url(
                asset.get("browser_download_url"), frozenset({"github.com"})
            )
        except xpra_host.HostError as error:
            raise ReleaseError(str(error)) from error
        assets.append(
            ReleaseAsset(
                _integer(asset.get("id"), f"{name} id"), name, size, sha256, url
            )
        )
    return ForkRelease(
        _integer(release.get("id"), "release id"),
        version,
        commit,
        _string(release.get("published_at"), "release date"),
        tuple(sorted(assets, key=lambda item: item.name)),
    )


class GitHubApi:
    """Bounded standard-library reader of the public GitHub API."""

    def __init__(
        self,
        *,
        token: str | None = None,
        opener: urllib.request.OpenerDirector | None = None,
    ) -> None:
        self._token = token
        self._opener = opener or xpra_host.default_opener(API_HOSTS)

    def get_json(self, url: str) -> Any:
        try:
            xpra_host.safe_url(url, API_HOSTS)
        except xpra_host.HostError as error:
            raise ReleaseError(str(error)) from error
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": xpra_host.USER_AGENT,
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        request = urllib.request.Request(url, headers=headers)

        def read() -> bytes:
            with self._opener.open(request, timeout=xpra_host.HTTP_TIMEOUT) as response:
                payload: bytes = response.read(MAX_JSON_BYTES + 1)
                return payload

        try:
            payload = xpra_host.retry_transient(read)
        except urllib.error.HTTPError as error:
            hint = {
                401: "; the token in GITHUB_TOKEN is not valid",
                403: "; the request limit may be exhausted, try again later",
                429: "; the request limit is exhausted, try again later",
            }.get(error.code, "")
            raise ReleaseError(
                f"the GitHub API request failed with status {error.code}{hint}"
            ) from error
        except xpra_host.HostError as error:  # a refused redirect
            raise ReleaseError(str(error)) from error
        except (OSError, ValueError, http.client.HTTPException) as error:
            raise ReleaseError(f"cannot reach the GitHub API: {error}") from error
        if len(payload) > MAX_JSON_BYTES:
            raise ReleaseError("the GitHub API response is too large")
        try:
            return json.loads(payload)
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ReleaseError("the GitHub API returned invalid JSON") from error

    def releases(self) -> tuple[Mapping[str, Any], ...]:
        values: list[Mapping[str, Any]] = []
        for page in range(1, MAX_RELEASE_PAGES + 1):
            query = urllib.parse.urlencode(
                {"page": page, "per_page": RELEASES_PER_PAGE}
            )
            payload = self.get_json(f"{RELEASES_API}?{query}")
            if not isinstance(payload, list):
                raise ReleaseError("the GitHub release collection is not a list")
            values.extend(_mapping(item, "release") for item in payload)
            if len(payload) < RELEASES_PER_PAGE:
                return tuple(values)
        raise ReleaseError("the GitHub release collection has too many pages")

    def verify_tag(self, release: ForkRelease) -> None:
        """Require the release's tag to point directly at its commit."""
        payload = _mapping(
            self.get_json(f"{TAG_REF_API}/{urllib.parse.quote(release.tag, safe='')}"),
            "tag reference",
        )
        target = _mapping(payload.get("object"), "tag target")
        if (
            payload.get("ref") != f"refs/tags/{release.tag}"
            or target.get("type") != "commit"
            or target.get("sha") != release.commit
        ):
            raise ReleaseError("the release tag does not point at its commit")


def resolve_release(api: GitHubApi, selector: str = LATEST) -> ForkRelease:
    """Return the newest standalone release, or the one with this version."""
    candidates = [
        release
        for release in api.releases()
        if is_standalone(release)
        and selector in {LATEST, str(release.get("tag_name")).removeprefix(TAG_PREFIX)}
    ]
    if not candidates:
        name = "" if selector == LATEST else f" {selector}"
        raise ReleaseError(
            f"the Xpra fork has no standalone release{name}; it keeps only its "
            f"newest ones, see https://github.com/{REPOSITORY}/releases"
        )
    # Only the selected release has to be canonical: one that this version does
    # not understand must not hide the others.
    release = parse_release(max(candidates, key=release_order))
    api.verify_tag(release)
    return release
