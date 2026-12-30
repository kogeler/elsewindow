#!/usr/bin/env python3

# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Install the newest or a named standalone Xpra release for this account.

The Xpra executable of the maintained fork goes to ``~/.local/bin/xpra`` without
root. Only APT, for the native libraries, runs through sudo.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import hashlib
import http.client
import json
import os
import re
import shlex
import shutil
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, BinaryIO, Final, TextIO

REPOSITORY: Final = "kogeler/xpra"
DEVELOP_BRANCH: Final = "develop"
RELEASES_API: Final = f"https://api.github.com/repos/{REPOSITORY}/releases"
COMPARE_API: Final = f"https://api.github.com/repos/{REPOSITORY}/compare"
TAG_REF_API: Final = f"https://api.github.com/repos/{REPOSITORY}/git/ref/tags"
TAG_PREFIX: Final = "standalone-"
MARKER_OWNER: Final = "xpra-standalone-release"
MARKER_PREFIX: Final = "<!-- xpra-standalone-release:"
MARKER_PATTERN: Final = re.compile(
    r"^<!-- xpra-standalone-release: (\{.*\}) -->$", re.MULTILINE
)
MARKER_KEYS: Final = frozenset({"commit", "owner", "run_id", "schema", "tag"})
# Debian's names of the architectures that the fork builds for.
ARCHITECTURES: Final = ("amd64", "arm64")
SUPPORTED_SYSTEMS: Final = {
    ("debian", "13"): "debian-13",
    ("ubuntu", "26.04"): "ubuntu-26.04",
}
DISTROS: Final = tuple(sorted(SUPPORTED_SYSTEMS.values()))
CHECKSUMS: Final = "SHA256SUMS"
DOCUMENT: Final = "standalone.md"
ALLOWED_DOWNLOAD_HOSTS: Final = frozenset(
    {
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
    }
)
MAX_RELEASE_PAGES: Final = 100
RELEASES_PER_PAGE: Final = 100
MAX_JSON_BYTES: Final = 8 * 1024 * 1024
MAX_ASSET_BYTES: Final = 512 * 1024 * 1024
MAX_RELEASE_SELECTOR_BYTES: Final = 256
RELEASE_SELECTOR_PATTERN: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.+~:_-]*$")
VERSION_PATTERN: Final = re.compile(r"^[0-9]+(?:\.[0-9]+)+-r[0-9]+-[0-9]+$")
HTTP_TIMEOUT: Final = 60.0
HTTP_ATTEMPTS: Final = 4
HTTP_RETRY_SECONDS: Final = 2.0
TRANSIENT_STATUSES: Final = frozenset({500, 502, 503, 504})
SHA256_PATTERN: Final = re.compile(r"^[0-9a-f]{64}$")
COMMIT_PATTERN: Final = re.compile(r"^[0-9a-f]{40}$")
# Python packages that Elsewindow's transports and rendering need in the build.
REQUIRED_PYTHON_PACKAGES: Final = frozenset(
    {"aioquic", "pyopengl", "pyopengl-accelerate"}
)
IMAGE_LABEL_PREFIX: Final = "io.elsewindow.xpra-release"
# One symmetric set for both roles, distributions and architectures: what the fork's
# document requires, and its optional packages for the features Elsewindow uses.
REQUIRED_APT_PACKAGES: Final = (
    # Required by a server or a client.
    "ca-certificates",
    "dbus-x11",
    "gir1.2-gtk-3.0",
    "libegl1",
    "libgirepository-2.0-0",
    "libgl1",
    "libgl1-mesa-dri",
    "libglx-mesa0",
    "liblz4-1",
    "libturbojpeg0",
    "libwebpdemux2",
    "libwebpmux3",
    "libxkbfile1",
    "libxpresent1",
    "libxres1",
    "libxtst6",
    "openssh-client",
    "openssl",
    "x11-xkb-utils",
    "xauth",
    "xkb-data",
    "xserver-xorg-core",
    "xserver-xorg-video-dummy",
    # The Wayland server that runs the remote application.
    "libgles2",
    "libwayland-server0",
    # Colours of H.264.
    "libyuv0",
    # Notification presentation on the client.
    "gir1.2-ayatanaappindicator3-0.1",
    "gir1.2-notify-0.7",
    # The user manager and its bus, which run persistent sessions.
    "dbus-user-session",
    "libpam-systemd",
    # Elsewindow's own notification bus and portal helpers on the system Python.
    "dbus-daemon",
    "python3-dbus",
    "python3-gi",
    "xdg-desktop-portal",
    "xdg-desktop-portal-gtk",
)
# Hardware H.264. The fork's arm64 builds have none, and the distributions have
# no libvpl2 there.
HARDWARE_VIDEO_PACKAGES: Final = {
    "amd64": ("libva-drm2", "libvpl2", "mesa-va-drivers"),
    "arm64": (),
}
EXECUTABLE: Final = Path(".local/bin/xpra")
APT_GET: Final = "/usr/bin/apt-get"
DPKG: Final = "/usr/bin/dpkg"
DPKG_QUERY: Final = "/usr/bin/dpkg-query"
ENV: Final = "/usr/bin/env"
PYTHON: Final = "/usr/bin/python3"
SUDO: Final = "/usr/bin/sudo"
BINARY_NAME_PATTERN: Final = re.compile(
    r"^[a-z0-9][a-z0-9+.-]*(?::[a-z0-9][a-z0-9-]*)?$"
)
APT_REMOVE_PATTERN: Final = re.compile(r"^(?:Remv|Purg)\s+(\S+)", re.MULTILINE)
PROMPT: Final = "Replace exactly these with the selected Xpra release? [y/N]: "


class ReleaseError(RuntimeError):
    """Raised when public release state fails the consumer contract."""


class InstallationCancelled(RuntimeError):
    """Raised when the operator declines to replace an installed Xpra."""


@dataclasses.dataclass(frozen=True, slots=True)
class ReleaseAsset:
    """One immutable GitHub release asset."""

    asset_id: int
    name: str
    size: int
    sha256: str
    url: str


def required_apt_packages(architecture: str) -> tuple[str, ...]:
    """Return the packages that one architecture's build needs."""
    return (*REQUIRED_APT_PACKAGES, *HARDWARE_VIDEO_PACKAGES[architecture])


def executable_name(version: str, distro: str, architecture: str) -> str:
    """Return the fork's name of one system's executable."""
    return f"xpra-{version}-{distro}-{architecture}"


def manifest_name(version: str, distro: str, architecture: str) -> str:
    return f"{executable_name(version, distro, architecture)}.manifest.json"


def asset_names(version: str) -> frozenset[str]:
    """Return every asset of one release that this installer knows."""
    return frozenset(
        {
            CHECKSUMS,
            DOCUMENT,
            *(
                name(version, distro, architecture)
                for name in (executable_name, manifest_name)
                for distro in DISTROS
                for architecture in ARCHITECTURES
            ),
        }
    )


@dataclasses.dataclass(frozen=True, slots=True)
class ForkRelease:
    """One canonical standalone release of the Xpra fork."""

    release_id: int
    tag: str
    version: str
    commit: str
    published_at: str
    run_id: str
    assets: tuple[ReleaseAsset, ...]

    def asset(self, name: str) -> ReleaseAsset:
        """Return one exact asset by name."""
        matches = tuple(asset for asset in self.assets if asset.name == name)
        if len(matches) != 1:
            raise ReleaseError(f"release does not contain one asset named {name}")
        return matches[0]

    def executable(self, distro: str, architecture: str) -> ReleaseAsset:
        """Return the executable for one supported system."""
        if distro not in DISTROS or architecture not in ARCHITECTURES:
            raise ReleaseError("release has no executable for this system")
        return self.asset(executable_name(self.version, distro, architecture))

    def descriptor(self) -> dict[str, Any]:
        """Return canonical serializable release provenance."""
        return {
            "assets": {
                asset.name: {
                    "id": asset.asset_id,
                    "sha256": asset.sha256,
                    "size": asset.size,
                    "url": asset.url,
                }
                for asset in self.assets
            },
            "commit": self.commit,
            "published_at": self.published_at,
            "release_id": self.release_id,
            "repository": REPOSITORY,
            "run_id": self.run_id,
            "schema": 2,
            "tag": self.tag,
            "version": self.version,
        }


@dataclasses.dataclass(frozen=True, slots=True)
class SystemTarget:
    """One exact supported host system."""

    os_id: str
    version_id: str
    distro: str
    architecture: str


@dataclasses.dataclass(frozen=True, slots=True)
class InstalledPackage:
    """One dpkg database entry owned by the Xpra source or namespace."""

    binary: str
    package: str
    source: str
    status: str
    version: str


@dataclasses.dataclass(frozen=True, slots=True)
class InstalledXpra:
    """Everything of an earlier Xpra that an installation replaces."""

    packages: tuple[InstalledPackage, ...]
    executable: Path | None


CommandRunner = Callable[[Sequence[str]], subprocess.CompletedProcess[str]]
Confirmation = Callable[[InstalledXpra], bool]


def _plain_int(value: Any, name: str, *, positive: bool = True) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise ReleaseError(f"{name} is not an integer")
    if (positive and value <= 0) or (not positive and value < 0):
        raise ReleaseError(f"{name} is outside its allowed range")
    return value


def _plain_string(value: Any, name: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or any(character in value for character in ("\x00", "\r", "\n"))
    ):
        raise ReleaseError(f"{name} is not a safe nonempty string")
    return value


def _sha256(value: Any, name: str, *, prefixed: bool = False) -> str:
    text = _plain_string(value, name)
    if prefixed:
        prefix = "sha256:"
        if not text.startswith(prefix):
            raise ReleaseError(f"{name} does not use sha256")
        text = text.removeprefix(prefix)
    if SHA256_PATTERN.fullmatch(text) is None:
        raise ReleaseError(f"{name} is not a lowercase SHA-256 digest")
    return text


def _commit(value: Any, name: str) -> str:
    text = _plain_string(value, name)
    if COMMIT_PATTERN.fullmatch(text) is None:
        raise ReleaseError(f"{name} is not a full lowercase Git commit")
    return text


def _mapping(value: Any, name: str) -> dict[str, Any]:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ReleaseError(f"{name} is not an object with string keys")
    return value


def _exact_keys(value: Mapping[str, Any], expected: frozenset[str], name: str) -> None:
    actual = frozenset(value)
    if actual != expected:
        missing = sorted(expected - actual)
        extra = sorted(actual - expected)
        raise ReleaseError(f"{name} keys differ: missing={missing}, extra={extra}")


def _timestamp(value: Any) -> tuple[str, dt.datetime]:
    text = _plain_string(value, "release published_at")
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError as error:
        raise ReleaseError("release published_at is invalid") from error
    if parsed.tzinfo is None:
        raise ReleaseError("release published_at lacks a timezone")
    return text, parsed.astimezone(dt.UTC)


def _safe_https_url(value: Any, name: str, hosts: frozenset[str]) -> str:
    text = _plain_string(value, name)
    parsed = urllib.parse.urlsplit(text)
    if (
        parsed.scheme != "https"
        or parsed.hostname not in hosts
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
    ):
        raise ReleaseError(f"{name} is outside the allowed HTTPS boundary")
    return text


def parse_release(value: Any) -> tuple[ForkRelease, dt.datetime] | None:
    """Parse one API release, ignoring only clearly unrelated releases."""
    release = _mapping(value, "release")
    body = release.get("body")
    if not isinstance(body, str):
        if body is None:
            return None
        raise ReleaseError("release body has the wrong type")
    markers = body.count(MARKER_PREFIX)
    # GitHub may return the body with CRLF line endings.
    matches = MARKER_PATTERN.findall(body.replace("\r\n", "\n"))
    if markers == 0:
        return None
    if markers != 1 or len(matches) != 1:
        raise ReleaseError("release has an ambiguous standalone marker")
    try:
        marker = _mapping(json.loads(matches[0]), "release marker")
    except json.JSONDecodeError as error:
        raise ReleaseError("release marker is invalid JSON") from error
    _exact_keys(marker, MARKER_KEYS, "release marker")
    if _plain_int(marker["schema"], "release marker schema") != 1:
        raise ReleaseError("release marker schema is unsupported")
    if _plain_string(marker["owner"], "release marker owner") != MARKER_OWNER:
        raise ReleaseError("release marker owner is not canonical")
    run_id = _plain_string(marker["run_id"], "release run id")
    if re.fullmatch(r"[1-9][0-9]*", run_id) is None:
        raise ReleaseError("release run id is invalid")
    commit = _commit(marker["commit"], "release commit")

    release_id = _plain_int(release.get("id"), "release id")
    tag = _plain_string(release.get("tag_name"), "release tag")
    version = tag.removeprefix(TAG_PREFIX)
    if (
        tag != _plain_string(marker["tag"], "release marker tag")
        or tag != f"{TAG_PREFIX}{version}"
        or VERSION_PATTERN.fullmatch(version) is None
    ):
        raise ReleaseError("release tag does not match its marker")
    if _plain_string(release.get("name"), "release name") != f"Xpra {version}":
        raise ReleaseError("release name does not match its version")
    if _commit(release.get("target_commitish"), "release target") != commit:
        raise ReleaseError("release target does not match its marker")
    published_at, published = _timestamp(release.get("published_at"))

    api_assets = release.get("assets")
    expected = asset_names(version)
    if not isinstance(api_assets, list):
        raise ReleaseError("release API has no asset list")
    parsed: list[ReleaseAsset] = []
    for index, raw_asset in enumerate(api_assets):
        asset = _mapping(raw_asset, f"release asset {index}")
        name = _plain_string(asset.get("name"), f"release asset {index} name")
        if name not in expected:
            continue  # a later release may also serve systems unknown here
        if any(item.name == name for item in parsed):
            raise ReleaseError("release API contains a duplicate asset")
        asset_id = _plain_int(asset.get("id"), f"release asset {name} id")
        if any(item.asset_id == asset_id for item in parsed):
            raise ReleaseError("release API contains a duplicate asset id")
        size = _plain_int(asset.get("size"), f"release asset {name} size")
        if size > MAX_ASSET_BYTES:
            raise ReleaseError(f"release asset {name} is too large")
        digest = _sha256(
            asset.get("digest"), f"release asset {name} digest", prefixed=True
        )
        url = _safe_https_url(
            asset.get("browser_download_url"),
            f"release asset {name} URL",
            frozenset({"github.com"}),
        )
        parsed.append(ReleaseAsset(asset_id, name, size, digest, url))
    # Releases before the first arm64 build have only amd64 files. The files of
    # the selected system are required when they are used.
    if not {CHECKSUMS, DOCUMENT} <= {item.name for item in parsed}:
        raise ReleaseError("release API lacks a required asset")
    parsed.sort(key=lambda item: item.name)
    return (
        ForkRelease(
            release_id, tag, version, commit, published_at, run_id, tuple(parsed)
        ),
        published,
    )


class _RestrictedRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        request: urllib.request.Request,
        file_pointer: BinaryIO,
        code: int,
        message: str,
        headers: Mapping[str, str],
        new_url: str,
    ) -> urllib.request.Request | None:
        _safe_https_url(new_url, "release redirect URL", ALLOWED_DOWNLOAD_HOSTS)
        return super().redirect_request(
            request, file_pointer, code, message, headers, new_url
        )


def default_opener() -> urllib.request.OpenerDirector:
    """Build the strict HTTPS opener used for public GitHub data."""
    context = ssl.create_default_context()
    return urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=context), _RestrictedRedirect()
    )


def is_transient(error: Exception) -> bool:
    """Tell a failure of the network from a refusal or a local fault."""
    if isinstance(error, urllib.error.HTTPError):
        return error.code in TRANSIENT_STATUSES
    if isinstance(error, urllib.error.URLError) and isinstance(error.reason, Exception):
        error = error.reason
    if isinstance(error, ssl.SSLCertVerificationError):
        return False
    return isinstance(
        error,
        (
            urllib.error.URLError,
            http.client.HTTPException,
            ConnectionError,
            TimeoutError,
            socket.gaierror,
            ssl.SSLError,
        ),
    )


def retry_transient[Result](operation: Callable[[], Result]) -> Result:
    """Repeat one read-only request a few times while only the network fails."""
    for attempt in range(1, HTTP_ATTEMPTS):
        try:
            return operation()
        except (OSError, http.client.HTTPException) as error:
            if not is_transient(error):
                raise
        time.sleep(HTTP_RETRY_SECONDS * attempt)
    return operation()


class GitHubApi:
    """Bounded standard-library GitHub API reader."""

    def __init__(
        self,
        *,
        token: str | None = None,
        opener: urllib.request.OpenerDirector | None = None,
    ) -> None:
        self._token = token
        self._opener = opener or default_opener()

    def get_json(self, url: str) -> Any:
        _safe_https_url(url, "GitHub API URL", frozenset({"api.github.com"}))
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "elsewindow-release/1",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        request = urllib.request.Request(url, headers=headers)

        def read() -> bytes:
            with self._opener.open(request, timeout=HTTP_TIMEOUT) as response:
                content_length = response.headers.get("Content-Length")
                if content_length is not None and int(content_length) > MAX_JSON_BYTES:
                    raise ReleaseError("GitHub API response is too large")
                payload: bytes = response.read(MAX_JSON_BYTES + 1)
                return payload

        try:
            payload = retry_transient(read)
        except urllib.error.HTTPError as error:
            hint = {
                401: "; the token in GITHUB_TOKEN is not valid",
                403: "; the request limit may be exhausted, try again later",
                429: "; the request limit is exhausted, try again later",
            }.get(error.code, "")
            raise ReleaseError(
                f"GitHub API request failed with status {error.code}{hint}"
            ) from error
        except (OSError, ValueError, http.client.HTTPException) as error:
            raise ReleaseError(f"cannot reach the GitHub API: {error}") from error
        if len(payload) > MAX_JSON_BYTES:
            raise ReleaseError("GitHub API response exceeded its byte limit")
        try:
            return json.loads(payload)
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ReleaseError("GitHub API returned invalid JSON") from error

    def releases(self) -> tuple[Any, ...]:
        values: list[Any] = []
        for page in range(1, MAX_RELEASE_PAGES + 1):
            query = urllib.parse.urlencode(
                {"page": page, "per_page": RELEASES_PER_PAGE}
            )
            payload = self.get_json(f"{RELEASES_API}?{query}")
            if not isinstance(payload, list):
                raise ReleaseError("GitHub release collection is not a list")
            values.extend(payload)
            if len(payload) < RELEASES_PER_PAGE:
                return tuple(values)
        raise ReleaseError("GitHub release pagination exceeded its page limit")

    def verify_develop_commit(self, commit: str) -> None:
        selected = _commit(commit, "selected release commit")
        suffix = (
            f"{urllib.parse.quote(selected)}...{urllib.parse.quote(DEVELOP_BRANCH)}"
        )
        payload = _mapping(
            self.get_json(f"{COMPARE_API}/{suffix}"), "GitHub compare response"
        )
        merge_base = _mapping(payload.get("merge_base_commit"), "compare merge base")
        if _commit(merge_base.get("sha"), "compare merge base commit") != selected:
            raise ReleaseError("release commit is not in current develop history")
        status_value = _plain_string(payload.get("status"), "compare status")
        if status_value not in {"ahead", "identical"}:
            raise ReleaseError("release commit is not an ancestor of current develop")

    def verify_tag_commit(self, tag: str, commit: str) -> None:
        selected = _commit(commit, "selected release commit")
        payload = _mapping(
            self.get_json(f"{TAG_REF_API}/{urllib.parse.quote(tag, safe='')}"),
            "GitHub tag reference",
        )
        if (
            _plain_string(payload.get("ref"), "tag reference name")
            != f"refs/tags/{tag}"
        ):
            raise ReleaseError("release tag reference is not exact")
        target = _mapping(payload.get("object"), "tag reference target")
        if _plain_string(target.get("type"), "tag reference target type") != "commit":
            raise ReleaseError("release tag does not point directly at a commit")
        if _commit(target.get("sha"), "tag reference commit") != selected:
            raise ReleaseError("release tag does not point at its release commit")


def release_selector(value: str) -> str:
    """Validate a release name or exact tag supplied by the operator."""
    if (
        len(value.encode("utf-8")) > MAX_RELEASE_SELECTOR_BYTES
        or RELEASE_SELECTOR_PATTERN.fullmatch(value) is None
    ):
        raise ReleaseError("release selector is not a valid release name or tag")
    return value


def resolve_latest_release(
    api: GitHubApi, *, release_name: str | None = None
) -> ForkRelease:
    """Resolve and verify the unique newest canonical standalone fork release.

    With ``release_name``, only the release whose version or exact tag equals the
    selector is a candidate. The fork rebases
    ``develop``, so a deliberately named release is bound to its immutable tag
    instead of current develop ancestry.
    """
    selector = None if release_name is None else release_selector(release_name)
    # Only the selected release has to be canonical: a release that this
    # installer does not understand must not hide the others.
    candidates: list[Mapping[str, Any]] = []
    seen_ids: set[int] = set()
    seen_tags: set[str] = set()
    for value in api.releases():
        release = _mapping(value, "release collection entry")
        release_id = _plain_int(release.get("id"), "release collection id")
        tag = _plain_string(release.get("tag_name"), "release collection tag")
        if release_id in seen_ids or tag in seen_tags:
            raise ReleaseError(
                "GitHub release collection contains duplicate identities"
            )
        seen_ids.add(release_id)
        seen_tags.add(tag)
        body = release.get("body")
        if (
            release.get("draft") is False
            and release.get("prerelease") is False
            and isinstance(body, str)
            and MARKER_PREFIX in body
            and (selector is None or tag in {selector, f"{TAG_PREFIX}{selector}"})
        ):
            candidates.append(release)
    if not candidates:
        if selector is not None:
            raise ReleaseError(
                f"no canonical Xpra standalone fork release is named {selector}"
            )
        raise ReleaseError("no canonical Xpra standalone fork release exists")
    # GitHub's UTC timestamps sort as text.
    selected = parse_release(
        max(
            candidates,
            key=lambda item: (str(item.get("published_at") or ""), item["id"]),
        )
    )
    if selected is None:
        raise ReleaseError("the selected release has no standalone marker")
    newest = selected[0]
    if selector is None:
        api.verify_develop_commit(newest.commit)
    else:
        api.verify_tag_commit(newest.tag, newest.commit)
    return newest


def verify_release_is_current(
    selected: ForkRelease, api: GitHubApi, *, release_name: str | None = None
) -> None:
    """Fail if fresh discovery no longer resolves to the selected release."""
    current = resolve_latest_release(api, release_name=release_name)
    if current != selected:
        raise ReleaseError(
            "a newer or changed canonical standalone release is available"
        )


def image_release_labels(
    release: ForkRelease, asset: ReleaseAsset, distro: str, architecture: str
) -> dict[str, str]:
    """Return the complete immutable image-cache binding for one asset."""
    if release.executable(distro, architecture) != asset:
        raise ReleaseError("release asset does not match the selected system")
    prefix = IMAGE_LABEL_PREFIX
    return {
        f"{prefix}.architecture": architecture,
        f"{prefix}.asset-id": str(asset.asset_id),
        f"{prefix}.asset-name": asset.name,
        f"{prefix}.asset-sha256": asset.sha256,
        f"{prefix}.asset-size": str(asset.size),
        f"{prefix}.commit": release.commit,
        f"{prefix}.distro": distro,
        f"{prefix}.release-id": str(release.release_id),
        f"{prefix}.tag": release.tag,
        f"{prefix}.version": release.version,
    }


def verify_image_release_labels(
    labels: Mapping[str, Any],
    release: ForkRelease,
    asset: ReleaseAsset,
    distro: str,
    architecture: str,
) -> None:
    """Reject a cached image unless every release label is exact."""
    expected = image_release_labels(release, asset, distro, architecture)
    for key, value in expected.items():
        if labels.get(key) != value:
            raise ReleaseError(f"cached image release label differs: {key}")


def canonical_json(value: Any) -> str:
    """Render stable JSON for descriptors and tests."""
    return json.dumps(value, indent=2, sort_keys=True, ensure_ascii=True) + "\n"


def verify_file(path: Path, *, size: int, sha256: str) -> None:
    """Verify one owned regular file against immutable public metadata."""
    expected_sha = _sha256(sha256, "expected file digest")
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as error:
        raise ReleaseError(f"cannot open release file: {path}") from error
    try:
        details = os.fstat(descriptor)
        if (
            not stat.S_ISREG(details.st_mode)
            or details.st_uid != os.getuid()
            or details.st_nlink != 1
            or stat.S_IMODE(details.st_mode) & 0o077
            or details.st_size != size
        ):
            raise ReleaseError("release file identity or size is invalid")
        digest = hashlib.sha256()
        with os.fdopen(os.dup(descriptor), "rb") as stream:
            while block := stream.read(1024 * 1024):
                digest.update(block)
        if digest.hexdigest() != expected_sha:
            raise ReleaseError("release file digest does not match")
    finally:
        os.close(descriptor)


def download_asset(
    asset: ReleaseAsset,
    destination: Path,
    *,
    opener: urllib.request.OpenerDirector | None = None,
) -> None:
    """Download one exact release asset into a new private file."""
    if destination.exists() or destination.is_symlink():
        raise ReleaseError(f"release destination already exists: {destination}")
    if destination.parent.is_symlink() or not destination.parent.is_dir():
        raise ReleaseError("release destination parent is unsafe")
    _safe_https_url(asset.url, "release asset URL", frozenset({"github.com"}))
    selected_opener = opener or default_opener()
    request = urllib.request.Request(
        asset.url,
        headers={
            "Accept": "application/octet-stream",
            "User-Agent": "elsewindow-release/1",
        },
    )
    try:
        retry_transient(
            lambda: _receive_asset(asset, destination, selected_opener, request)
        )
    except (OSError, ValueError, http.client.HTTPException) as error:
        raise ReleaseError(
            f"release asset download failed: {asset.name}: {error}"
        ) from error


def _receive_asset(
    asset: ReleaseAsset,
    destination: Path,
    opener: urllib.request.OpenerDirector,
    request: urllib.request.Request,
) -> None:
    """Receive one verified asset, or leave no file behind."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(destination, flags, 0o600)
    complete = False
    try:
        os.fchmod(descriptor, 0o600)
        with opener.open(request, timeout=HTTP_TIMEOUT) as response:
            final_url = response.geturl()
            _safe_https_url(final_url, "release download URL", ALLOWED_DOWNLOAD_HOSTS)
            header_size = response.headers.get("Content-Length")
            if header_size is not None and int(header_size) != asset.size:
                raise ReleaseError("release download Content-Length is inconsistent")
            digest = hashlib.sha256()
            received = 0
            with os.fdopen(os.dup(descriptor), "wb") as output:
                while block := response.read(1024 * 1024):
                    received += len(block)
                    if received > asset.size or received > MAX_ASSET_BYTES:
                        raise ReleaseError("release download exceeded its size")
                    digest.update(block)
                    output.write(block)
                output.flush()
                os.fsync(output.fileno())
            if received < asset.size:
                raise ConnectionError(
                    f"the connection ended after {received} of {asset.size} bytes"
                )
            if digest.hexdigest() != asset.sha256:
                raise ReleaseError("release download does not match its metadata")
        complete = True
    finally:
        os.close(descriptor)
        if not complete:
            destination.unlink(missing_ok=True)


def parse_checksums(value: bytes) -> dict[str, str]:
    """Parse the exact ``sha256sum`` lines of one release."""
    try:
        text = value.decode("ascii")
    except UnicodeDecodeError as error:
        raise ReleaseError("SHA256SUMS is not ASCII") from error
    parsed: dict[str, str] = {}
    for line in text.splitlines():
        digest, separator, name = line.partition("  ")
        if (
            not separator
            or SHA256_PATTERN.fullmatch(digest) is None
            or not name
            or "/" in name
            or name in parsed
        ):
            raise ReleaseError("SHA256SUMS contains an invalid line")
        parsed[name] = digest
    if not parsed or not text.endswith("\n"):
        raise ReleaseError("SHA256SUMS is incomplete")
    return parsed


def build_assets(
    release: ForkRelease, distro: str, architecture: str
) -> tuple[ReleaseAsset, ...]:
    """Return the files that prove and hold one system's executable."""
    return (
        release.asset(CHECKSUMS),
        release.asset(manifest_name(release.version, distro, architecture)),
        release.executable(distro, architecture),
    )


def validate_build(
    directory: Path, *, release: ForkRelease, distro: str, architecture: str
) -> Path:
    """Verify one downloaded build against every record of its release."""
    for asset in build_assets(release, distro, architecture):
        verify_file(directory / asset.name, size=asset.size, sha256=asset.sha256)
    sums = parse_checksums((directory / CHECKSUMS).read_bytes())
    recorded = {item.name: item.sha256 for item in release.assets}
    del recorded[CHECKSUMS]
    if {name: sums.get(name) for name in recorded} != recorded:
        raise ReleaseError("SHA256SUMS differs from the release assets")
    try:
        document = json.loads(
            (
                directory / manifest_name(release.version, distro, architecture)
            ).read_bytes()
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ReleaseError("build manifest is invalid JSON") from error
    manifest = _mapping(document, "build manifest")
    executable = executable_name(release.version, distro, architecture)
    for name, expected in (
        ("schema", 1),
        ("distro", distro),
        ("architecture", architecture),
        ("version", release.version),
        ("commit", release.commit),
        ("executable", executable),
    ):
        if manifest.get(name) != expected:
            raise ReleaseError(f"build manifest has the wrong {name}")
    packages = _mapping(manifest.get("python_packages"), "build Python packages")
    if not REQUIRED_PYTHON_PACKAGES <= set(packages):
        raise ReleaseError("the build lacks a required Python package")
    return directory / executable


def download_build(
    release: ForkRelease, distro: str, architecture: str, directory: Path
) -> Path:
    """Download and verify one system's executable into a private stage."""
    for asset in build_assets(release, distro, architecture):
        download_asset(asset, directory / asset.name)
    return validate_build(
        directory, release=release, distro=distro, architecture=architecture
    )


def run_command(arguments: Sequence[str]) -> subprocess.CompletedProcess[str]:
    """Run one fixed system command with deterministic noninteractive text I/O."""
    if not arguments or any(
        not isinstance(item, str)
        or not item
        or any(character in item for character in ("\x00", "\r", "\n"))
        for item in arguments
    ):
        raise ReleaseError("system command contains an unsafe argument")
    environment = os.environ.copy()
    environment.update(
        {
            "DEBIAN_FRONTEND": "noninteractive",
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
        }
    )
    try:
        return subprocess.run(
            tuple(arguments),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="strict",
            env=environment,
            check=False,
        )
    except (OSError, UnicodeError) as error:
        raise ReleaseError("cannot execute a required system command") from error


def run_sudo_command(arguments: Sequence[str]) -> subprocess.CompletedProcess[str]:
    """Run one fixed command through sudo while keeping its terminal prompt."""
    return run_command(
        (
            SUDO,
            "--",
            ENV,
            "DEBIAN_FRONTEND=noninteractive",
            "LANG=C.UTF-8",
            "LC_ALL=C.UTF-8",
            *arguments,
        )
    )


def require_sudo() -> None:
    """Require one immutable root-owned sudo executable before network access."""
    try:
        details = Path(SUDO).stat()
    except OSError as error:
        raise ReleaseError("installation requires /usr/bin/sudo") from error
    if (
        not stat.S_ISREG(details.st_mode)
        or details.st_uid != 0
        or details.st_mode & 0o022
        or not os.access(SUDO, os.X_OK)
    ):
        raise ReleaseError("installation requires a trusted /usr/bin/sudo")


def _checked(
    runner: CommandRunner, arguments: Sequence[str], purpose: str
) -> subprocess.CompletedProcess[str]:
    completed = runner(tuple(arguments))
    if not isinstance(completed, subprocess.CompletedProcess):
        raise ReleaseError(f"{purpose} returned an invalid command result")
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip().replace("\x00", "?")
        suffix = f": {detail[-4096:]}" if detail else ""
        raise ReleaseError(
            f"{purpose} failed with status {completed.returncode}{suffix}"
        )
    if not isinstance(completed.stdout, str) or not isinstance(completed.stderr, str):
        raise ReleaseError(f"{purpose} returned non-text output")
    return completed


def parse_os_release(value: str) -> dict[str, str]:
    """Parse the strict KEY=VALUE subset required from /etc/os-release."""
    parsed: dict[str, str] = {}
    for line_number, line in enumerate(value.splitlines(), 1):
        if not line or line.startswith("#"):
            continue
        key, separator, raw = line.partition("=")
        if (
            separator != "="
            or re.fullmatch(r"[A-Z][A-Z0-9_]*", key) is None
            or key in parsed
        ):
            raise ReleaseError(f"os-release line {line_number} is invalid")
        try:
            tokens = shlex.split(raw, comments=False, posix=True)
        except ValueError as error:
            raise ReleaseError(f"os-release line {line_number} is invalid") from error
        if len(tokens) != 1 or any(character in tokens[0] for character in "\r\n\x00"):
            raise ReleaseError(f"os-release line {line_number} is invalid")
        parsed[key] = tokens[0]
    return parsed


def detect_architecture(*, runner: CommandRunner = run_command) -> str:
    """Return Debian's name of the native architecture, if the fork builds for it."""
    architecture = _checked(
        runner, (DPKG, "--print-architecture"), "architecture detection"
    ).stdout.strip()
    if architecture not in ARCHITECTURES:
        raise ReleaseError("installation supports only amd64 and arm64")
    return architecture


def detect_system(
    *,
    os_release_path: Path = Path("/etc/os-release"),
    runner: CommandRunner = run_command,
) -> SystemTarget:
    """Refuse unsupported hosts before network access."""
    try:
        details = os_release_path.stat()
        if not stat.S_ISREG(details.st_mode):
            raise ReleaseError("/etc/os-release is not a regular file")
        os_release = parse_os_release(os_release_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError) as error:
        raise ReleaseError("cannot read /etc/os-release") from error
    os_id = os_release.get("ID", "")
    version_id = os_release.get("VERSION_ID", "")
    distro = SUPPORTED_SYSTEMS.get((os_id, version_id))
    if distro is None:
        raise ReleaseError("installation supports only Debian 13 or Ubuntu 26.04")
    return SystemTarget(os_id, version_id, distro, detect_architecture(runner=runner))


def list_xpra_packages(
    *, runner: CommandRunner = run_command
) -> tuple[InstalledPackage, ...]:
    """Return every installed or config-retaining Xpra-owned binary package."""
    output = _checked(
        runner,
        (
            DPKG_QUERY,
            "--show",
            (
                "--showformat=${binary:Package}\\t${Package}\\t"
                "${source:Package}\\t${db:Status-Abbrev}\\t${Version}\\n"
            ),
        ),
        "dpkg inventory",
    ).stdout
    selected: list[InstalledPackage] = []
    for line_number, line in enumerate(output.splitlines(), 1):
        fields = line.split("\t")
        if len(fields) != 5:
            raise ReleaseError(f"dpkg inventory line {line_number} is invalid")
        binary, package, source, status_value, version = fields
        if (
            BINARY_NAME_PATTERN.fullmatch(binary) is None
            or BINARY_NAME_PATTERN.fullmatch(package) is None
            or source
            and BINARY_NAME_PATTERN.fullmatch(source) is None
            or len(status_value) != 3
        ):
            raise ReleaseError(f"dpkg inventory line {line_number} is invalid")
        retained = status_value[1] != "n"
        namespace_owned = package == "xpra" or package.startswith("xpra-")
        if retained and (namespace_owned or source == "xpra"):
            selected.append(
                InstalledPackage(binary, package, source, status_value, version)
            )
    selected.sort(key=lambda item: (item.package, item.binary))
    if len({item.binary for item in selected}) != len(selected):
        raise ReleaseError("dpkg inventory contains duplicate Xpra packages")
    return tuple(selected)


def installed_xpra(home: Path, *, runner: CommandRunner = run_command) -> InstalledXpra:
    """Report the system packages and the account's executable, if any."""
    executable = home / EXECUTABLE
    return InstalledXpra(
        list_xpra_packages(runner=runner),
        executable if executable.exists() or executable.is_symlink() else None,
    )


def confirm_xpra_replacement(
    installed: InstalledXpra,
    *,
    input_stream: TextIO | None = None,
    output_stream: TextIO | None = None,
) -> bool:
    """Show the exact Xpra inventory and require an interactive affirmative.

    The answer comes from the controlling terminal; without one, only standard
    input that is itself a terminal can answer.
    """
    if not installed.packages and installed.executable is None:
        return True
    terminal_input: TextIO | None = None
    terminal_output: TextIO | None = None
    if input_stream is None and output_stream is None:
        try:
            terminal_input = open(  # noqa: SIM115 - closed in shared finally
                "/dev/tty",
                "r",
                encoding="utf-8",
                errors="strict",
            )
            try:
                terminal_output = open(  # noqa: SIM115 - closed in shared finally
                    "/dev/tty",
                    "w",
                    encoding="utf-8",
                    errors="strict",
                    buffering=1,
                )
            except OSError:
                terminal_input.close()
                terminal_input = None
                raise
        except OSError:
            terminal_output = None
            if not sys.stdin.isatty():
                raise ReleaseError(
                    "Xpra is already installed and replacing it needs an answer "
                    "from a terminal; no changes were made"
                ) from None
    source = input_stream or terminal_input or sys.stdin
    destination = output_stream or terminal_output or sys.stderr
    try:
        print(
            "This Xpra is already installed. Its system packages will be purged and "
            "its executable replaced:",
            file=destination,
        )
        for package in installed.packages:
            print(
                f"  - {package.binary} {package.version} "
                f"(dpkg status: {package.status.strip()})",
                file=destination,
            )
        if installed.executable is not None:
            print(f"  - {installed.executable}", file=destination)
        print(PROMPT, end="", file=destination, flush=True)
        answer = source.readline()
    except (OSError, UnicodeError):
        return False
    finally:
        if terminal_output is not None:
            terminal_output.close()
        if terminal_input is not None:
            terminal_input.close()
    return answer.strip().casefold() in {"y", "yes"}


def refresh_apt_metadata(*, runner: CommandRunner = run_command) -> None:
    """Refresh configured distribution dependency metadata before simulation."""
    _checked(runner, (APT_GET, "update"), "APT metadata refresh")


def _refuse_unrelated_removals(plan: str, confirmed: set[str]) -> None:
    removed = sorted(
        name
        for name in APT_REMOVE_PATTERN.findall(plan)
        if name.partition(":")[0] not in confirmed
    )
    if removed:
        raise ReleaseError(
            f"APT would remove other packages: {', '.join(removed)}; "
            "no packages were changed"
        )


def simulate_changes(
    packages: Sequence[InstalledPackage],
    architecture: str,
    *,
    runner: CommandRunner = run_command,
) -> None:
    """Refuse a purge or an installation that removes an unconfirmed package."""
    confirmed = {package.package for package in packages}
    required = required_apt_packages(architecture)
    plans = [("--no-install-recommends", "install", *required)]
    if packages:
        plans.append(("purge", *(package.binary for package in packages)))
    for plan in plans:
        completed = _checked(
            runner, (APT_GET, "--simulate", *plan), "APT change simulation"
        )
        _refuse_unrelated_removals(completed.stdout, confirmed)


def install_runtime_packages(
    architecture: str, *, runner: CommandRunner = run_command
) -> None:
    """Install the native libraries and helper packages through APT.

    The confirmed Xpra packages are already gone, so APT may remove nothing.
    """
    _checked(
        runner,
        (
            APT_GET,
            "install",
            "--yes",
            "--no-remove",
            "--no-install-recommends",
            *required_apt_packages(architecture),
        ),
        "APT runtime installation",
    )


def purge_xpra_packages(
    packages: Sequence[InstalledPackage], *, runner: CommandRunner = run_command
) -> None:
    """Purge only the exact preflight inventory and prove no residue remains."""
    names = tuple(package.binary for package in packages)
    if names:
        _checked(
            runner,
            (APT_GET, "purge", "--yes", *names),
            "APT Xpra purge",
        )
    remaining = list_xpra_packages(runner=runner)
    if remaining:
        raise ReleaseError("Xpra packages or configuration remain after purge")


def stage_executable(source: Path, home: Path) -> Path:
    """Copy the verified executable beside its destination, not yet in place."""
    destination = home / EXECUTABLE
    destination.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    if destination.is_dir() and not destination.is_symlink():
        raise ReleaseError(f"{destination} is a directory")
    descriptor, temporary = tempfile.mkstemp(prefix=".xpra-", dir=destination.parent)
    staged = Path(temporary)
    try:
        with os.fdopen(descriptor, "wb") as output, source.open("rb") as stream:
            shutil.copyfileobj(stream, output, 1024 * 1024)
            output.flush()
            os.fchmod(output.fileno(), 0o700)
            os.fsync(output.fileno())
    except BaseException:
        staged.unlink(missing_ok=True)
        raise
    return staged


def place_executable(staged: Path, home: Path) -> Path:
    """Publish the staged executable atomically; a running one keeps its file."""
    destination = home / EXECUTABLE
    staged.replace(destination)
    return destination


def verify_installed(
    executable: Path,
    version: str,
    sha256: str,
    *,
    runner: CommandRunner = run_command,
) -> None:
    """Verify the installed bytes, the package state and one real start."""
    if list_xpra_packages(runner=runner):
        raise ReleaseError("Xpra system packages remain installed")
    if executable.is_symlink() or not executable.is_file():
        raise ReleaseError("the installed Xpra executable is missing")
    if hashlib.sha256(executable.read_bytes()).hexdigest() != sha256:
        raise ReleaseError("the installed Xpra executable differs from its release")
    _checked(runner, (PYTHON, "-I", "-c", "import dbus, gi"), "helper module import")
    # The first start unpacks the release into the account's cache.
    reported = _checked(
        runner, (str(executable), "--version"), "Xpra version command"
    ).stdout
    # Xpra reports its upstream version and revision, not the fork's number.
    if version.rpartition("-")[0] not in reported:
        raise ReleaseError("the installed Xpra reports another version")


def account_home(euid: int, environment: Mapping[str, str]) -> Path:
    """Return the home that Elsewindow uses, never root's through sudo."""
    if euid == 0 and environment.get("SUDO_UID", "0") != "0":
        raise ReleaseError(
            "run the installer as the account that uses Xpra, without sudo; "
            "it calls sudo for APT itself"
        )
    home = Path(environment.get("HOME", ""))
    if not home.is_absolute() or not home.is_dir() or home.stat().st_uid != euid:
        raise ReleaseError("HOME is not this account's own directory")
    return home


def install_latest_release(
    *,
    release_name: str | None = None,
    confirmation: Confirmation | None = None,
    runner: CommandRunner = run_command,
    privileged_runner: CommandRunner | None = None,
    api: GitHubApi | None = None,
    os_release_path: Path = Path("/etc/os-release"),
    euid: int | None = None,
    environment: Mapping[str, str] | None = None,
    staging_parent: Path = Path("/var/tmp"),
) -> dict[str, Any]:
    """Install the newest or a named release for the calling account."""
    if release_name is not None:
        release_selector(release_name)
    selected_environment = os.environ if environment is None else environment
    effective_uid = os.geteuid() if euid is None else euid
    target = detect_system(os_release_path=os_release_path, runner=runner)
    home = account_home(effective_uid, selected_environment)
    replaced = installed_xpra(home, runner=runner)
    confirm = confirm_xpra_replacement if confirmation is None else confirmation
    if (replaced.packages or replaced.executable) and not confirm(replaced):
        raise InstallationCancelled("installation cancelled; no changes were made")
    if effective_uid == 0:
        root_runner = runner
    elif privileged_runner is not None:
        root_runner = privileged_runner
    else:
        require_sudo()
        root_runner = run_sudo_command
    selected_api = api or GitHubApi(token=os.environ.get("GITHUB_TOKEN") or None)
    release = resolve_latest_release(selected_api, release_name=release_name)
    asset = release.executable(target.distro, target.architecture)
    try:
        stage = Path(
            tempfile.mkdtemp(prefix="xpra-release-download-", dir=staging_parent)
        )
        stage.chmod(0o700)
    except OSError as error:
        raise ReleaseError("cannot create private installer staging") from error
    changing = False
    staged: Path | None = None
    try:
        source = download_build(release, target.distro, target.architecture, stage)
        refresh_apt_metadata(runner=root_runner)
        simulate_changes(replaced.packages, target.architecture, runner=root_runner)
        # A destination that cannot take the file must fail before the purge.
        staged = stage_executable(source, home)
        verify_release_is_current(release, selected_api, release_name=release_name)
        if installed_xpra(home, runner=runner) != replaced:
            raise ReleaseError("installed Xpra changed after confirmation")
        changing = True
        purge_xpra_packages(replaced.packages, runner=root_runner)
        install_runtime_packages(target.architecture, runner=root_runner)
        executable = place_executable(staged, home)
        verify_installed(executable, release.version, asset.sha256, runner=runner)
    except (OSError, ReleaseError) as error:
        detail = str(error) if isinstance(error, ReleaseError) else "file access failed"
        if changing:
            detail += "; the installation is incomplete, fix the cause and run it again"
        raise ReleaseError(detail) from error
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)
        shutil.rmtree(stage, ignore_errors=True)
    return {
        "architecture": target.architecture,
        "asset_id": asset.asset_id,
        "asset_name": asset.name,
        "asset_sha256": asset.sha256,
        "commit": release.commit,
        "distro": target.distro,
        "executable": str(executable),
        "purged_packages": [package.binary for package in replaced.packages],
        "release_id": release.release_id,
        "replaced_executable": replaced.executable is not None,
        "schema": 2,
        "tag": release.tag,
        "version": release.version,
    }


def release_from_environment(release_name: str | None = None) -> ForkRelease:
    """Resolve the public release using an optional non-logged API token."""
    token = os.environ.get("GITHUB_TOKEN") or None
    return resolve_latest_release(GitHubApi(token=token), release_name=release_name)


def _release_argument(value: str) -> str:
    try:
        return release_selector(value)
    except ReleaseError as error:
        raise argparse.ArgumentTypeError(str(error)) from error


def _add_release_option(
    value: argparse.ArgumentParser, *, default: object = None
) -> None:
    value.add_argument(
        "--release",
        dest="release_name",
        metavar="NAME",
        type=_release_argument,
        default=default,
        help=(
            "select the canonical release with this name (its version) or "
            "exact tag instead of the newest release"
        ),
    )


def parser() -> argparse.ArgumentParser:
    value = argparse.ArgumentParser(description=__doc__)
    _add_release_option(value)
    commands = value.add_subparsers(dest="command")
    value.set_defaults(command="install")
    resolve = commands.add_parser(
        "resolve", help="print the newest or selected release descriptor"
    )
    resolve.add_argument("--asset-for", choices=DISTROS)
    resolve.add_argument(
        "--architecture",
        choices=ARCHITECTURES,
        default="amd64",
        help="architecture of --asset-for (default: amd64)",
    )
    _add_release_option(resolve, default=argparse.SUPPRESS)
    install = commands.add_parser(
        "install",
        help="install the newest or selected release for this account",
    )
    _add_release_option(install, default=argparse.SUPPRESS)
    return value


def main(argv: Sequence[str] | None = None) -> int:
    arguments = parser().parse_args(argv)
    try:
        if arguments.command == "resolve":
            release = release_from_environment(arguments.release_name)
            descriptor = release.descriptor()
            if arguments.asset_for is not None:
                descriptor["selected_asset"] = release.executable(
                    arguments.asset_for, arguments.architecture
                ).name
            result = descriptor
        else:
            result = install_latest_release(release_name=arguments.release_name)
        sys.stdout.write(canonical_json(result))
    except InstallationCancelled as error:
        print(f"xpra release: {error}", file=sys.stderr)
        return 1
    except ReleaseError as error:
        print(f"xpra release: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
