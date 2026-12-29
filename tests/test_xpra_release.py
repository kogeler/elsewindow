from __future__ import annotations

import copy
import hashlib
import http.client
import io
import itertools
import json
import os
import ssl
import subprocess
import urllib.error
import urllib.request
from email.message import Message
from pathlib import Path
from typing import Any, Self

import pytest

from tools import install_xpra_release as releases

COMMIT = "1" * 40
VERSION = "7.0-r1-1"
TAG = f"{releases.TAG_PREFIX}{VERSION}"
DISTRO = "debian-13"
ARCHITECTURE = "amd64"
SYSTEM = (DISTRO, ARCHITECTURE)
EXECUTABLE = b"#!/bin/sh\necho xpra v7.0-r1\n"


def build_files(
    version: str = VERSION, *, manifest: dict[str, Any] | None = None
) -> dict[str, bytes]:
    """Return every asset of one complete fixture release."""
    files = {releases.DOCUMENT: b"packages\n"}
    for distro, architecture in itertools.product(
        releases.DISTROS, releases.ARCHITECTURES
    ):
        name = releases.executable_name(version, distro, architecture)
        files[name] = EXECUTABLE + f"{distro}-{architecture}".encode()
        files[releases.manifest_name(version, distro, architecture)] = json.dumps(
            {
                "schema": 1,
                "distro": distro,
                "architecture": architecture,
                "version": version,
                "commit": COMMIT,
                "executable": name,
                "python_packages": dict.fromkeys(
                    releases.REQUIRED_PYTHON_PACKAGES, "1.0"
                ),
            }
            | (manifest or {})
        ).encode()
    files[releases.CHECKSUMS] = "".join(
        f"{hashlib.sha256(value).hexdigest()}  {name}\n"
        for name, value in files.items()
    ).encode()
    return files


def release_value(
    *,
    files: dict[str, bytes] | None = None,
    release_id: int = 10,
    published_at: str = "2026-08-29T12:00:00Z",
    version: str = VERSION,
) -> dict[str, Any]:
    payloads = build_files(version) if files is None else files
    tag = f"{releases.TAG_PREFIX}{version}"
    marker = {
        "commit": COMMIT,
        "owner": releases.MARKER_OWNER,
        "run_id": "123",
        "schema": 1,
        "tag": tag,
    }
    return {
        "assets": [
            {
                "browser_download_url": (
                    f"https://github.com/{releases.REPOSITORY}/releases/download/"
                    f"{tag}/{name}"
                ),
                "digest": f"sha256:{hashlib.sha256(value).hexdigest()}",
                "id": index + 100,
                "name": name,
                "size": len(value),
            }
            for index, (name, value) in enumerate(payloads.items())
        ],
        "body": (
            f"Xpra.\n\n{releases.MARKER_PREFIX} "
            f"{json.dumps(marker, sort_keys=True)} -->\n"
        ),
        "draft": False,
        "id": release_id,
        "name": f"Xpra {version}",
        "prerelease": False,
        "published_at": published_at,
        "tag_name": tag,
        "target_commitish": COMMIT,
    }


def parsed_release(files: dict[str, bytes] | None = None) -> releases.ForkRelease:
    parsed = releases.parse_release(release_value(files=files))
    assert parsed is not None
    return parsed[0]


class StubApi:
    def __init__(self, values: list[dict[str, Any]]) -> None:
        self.values = values
        self.verified: list[str] = []
        self.tagged: list[tuple[str, str]] = []

    def releases(self) -> tuple[Any, ...]:
        return tuple(self.values)

    def verify_develop_commit(self, commit: str) -> None:
        self.verified.append(commit)

    def verify_tag_commit(self, tag: str, commit: str) -> None:
        self.tagged.append((tag, commit))


def write_private(path: Path, content: bytes) -> None:
    path.write_bytes(content)
    path.chmod(0o600)


def test_resolve_selects_newest_owned_release() -> None:
    older = release_value(
        release_id=9, published_at="2026-08-28T12:00:00Z", version="7.0-r1-0"
    )
    newer = release_value()
    # The fork keeps its retired DEB releases; they carry another marker.
    unrelated = {
        "body": '<!-- xpra-deb-transaction:{"schema":1} -->',
        "id": 11,
        "tag_name": "kogeler-deb-9.0-r1-1-run1-attempt1",
    }
    api = StubApi([older, unrelated, newer])

    selected = releases.resolve_latest_release(api)  # type: ignore[arg-type]

    assert selected.release_id == 10
    assert selected.version == VERSION
    assert selected.commit == COMMIT
    assert {asset.name for asset in selected.assets} == releases.asset_names(VERSION)
    assert api.verified == [COMMIT]


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        (lambda value: value.update(name="Xpra 9"), "name does not match"),
        (lambda value: value.update(tag_name="standalone-9.0-r1-1"), "its marker"),
        (lambda value: value.update(target_commitish="f" * 40), "target does not"),
        (lambda value: value.update(body=value["body"] * 2), "ambiguous"),
        (
            lambda value: value.update(body=value["body"].replace('"123"', '"x"')),
            "run id",
        ),
        (lambda value: value["assets"][0].update(name="other"), "lacks a required"),
        (lambda value: value["assets"].pop(), "lacks a required"),
        (
            lambda value: value["assets"][0].update(name=value["assets"][1]["name"]),
            "duplicate asset",
        ),
    ],
)
def test_owned_release_metadata_fails_closed(mutation: Any, message: str) -> None:
    value = release_value()
    mutation(value)

    with pytest.raises(releases.ReleaseError, match=message):
        releases.parse_release(value)


def test_release_body_line_endings_do_not_hide_the_marker() -> None:
    value = release_value()
    value["body"] = value["body"].replace("\n", "\r\n")
    assert releases.parse_release(value) is not None


def test_duplicate_release_identity_is_rejected() -> None:
    value = release_value()

    with pytest.raises(releases.ReleaseError, match="duplicate identities"):
        releases.resolve_latest_release(  # type: ignore[arg-type]
            StubApi([value, copy.deepcopy(value)])
        )


def test_empty_release_collection_is_rejected() -> None:
    with pytest.raises(releases.ReleaseError, match="no canonical"):
        releases.resolve_latest_release(StubApi([]))  # type: ignore[arg-type]


def test_resolve_selects_named_release() -> None:
    older = release_value(
        release_id=8, published_at="2026-08-27T12:00:00Z", version="6.4-r1-1"
    )
    api = StubApi([older, release_value()])

    for selector in ("6.4-r1-1", older["tag_name"]):
        selected = releases.resolve_latest_release(  # type: ignore[arg-type]
            api, release_name=selector
        )
        assert (selected.release_id, selected.version) == (8, "6.4-r1-1")
        releases.verify_release_is_current(  # type: ignore[arg-type]
            selected, api, release_name=selector
        )
    assert api.verified == []
    assert set(api.tagged) == {(older["tag_name"], COMMIT)}


def test_other_releases_never_hide_the_selected_one() -> None:
    selected = release_value()
    malformed = release_value(
        release_id=8, published_at="2026-08-27T12:00:00Z", version="6.4-r1-1"
    )
    malformed["assets"].clear()
    draft = release_value(
        release_id=12, published_at="2026-09-27T12:00:00Z", version="9.0-r1-1"
    )
    draft.update(draft=True, published_at=None)
    api = StubApi([draft, malformed, selected])
    assert releases.resolve_latest_release(api).release_id == 10  # type: ignore[arg-type]
    named = releases.resolve_latest_release(  # type: ignore[arg-type]
        api, release_name=VERSION
    )
    assert named.release_id == 10
    # The selected release itself is still checked completely.
    with pytest.raises(releases.ReleaseError, match="lacks a required"):
        releases.resolve_latest_release(api, release_name="6.4-r1-1")  # type: ignore[arg-type]


def test_a_release_may_serve_systems_unknown_to_this_installer() -> None:
    value = release_value()
    value["assets"].append(
        value["assets"][0] | {"id": 999, "name": f"xpra-{VERSION}-debian-14-amd64"}
    )
    parsed = releases.parse_release(value)
    assert parsed is not None
    assert {item.name for item in parsed[0].assets} == releases.asset_names(VERSION)


def test_a_release_without_arm64_still_serves_amd64() -> None:
    files = {name: data for name, data in build_files().items() if "arm64" not in name}
    release = parsed_release(files)
    assert release.executable(DISTRO, "amd64").name.endswith("-amd64")
    with pytest.raises(releases.ReleaseError, match="one asset named .*-arm64"):
        release.executable(DISTRO, "arm64")
    with pytest.raises(releases.ReleaseError, match="no executable for this system"):
        release.executable(DISTRO, "riscv64")


@pytest.mark.parametrize(
    ("status", "reason"),
    ((401, "GITHUB_TOKEN"), (403, "limit"), (429, "limit"), (500, "status 500")),
)
def test_api_failures_name_their_reason(
    status: int, reason: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Failing:
        def open(self, request: Any, *, timeout: float) -> Any:
            raise urllib.error.HTTPError(request.full_url, status, "x", Message(), None)

    monkeypatch.setattr(releases.time, "sleep", lambda _seconds: None)
    api = releases.GitHubApi(opener=Failing())  # type: ignore[arg-type]
    with pytest.raises(releases.ReleaseError, match=reason):
        api.releases()


def test_redirects_leave_neither_https_nor_the_known_hosts() -> None:
    handler = releases._RestrictedRedirect()
    request = urllib.request.Request("https://github.com/x")
    for url in ("http://github.com/x", "https://example.invalid/x"):
        with pytest.raises(releases.ReleaseError):
            handler.redirect_request(request, io.BytesIO(), 302, "x", {}, url)


def test_unknown_or_invalid_release_name_is_rejected() -> None:
    api = StubApi([release_value()])

    with pytest.raises(releases.ReleaseError, match="is named 9.9.9"):
        releases.resolve_latest_release(api, release_name="9.9.9")  # type: ignore[arg-type]
    for invalid in ("", "../x", "a b", "x" * 300):
        with pytest.raises(releases.ReleaseError, match="release selector"):
            releases.resolve_latest_release(api, release_name=invalid)  # type: ignore[arg-type]
    assert api.verified == []
    assert api.tagged == []


def test_fresh_resolution_detects_release_race() -> None:
    old_value = release_value(
        release_id=9, published_at="2026-08-28T12:00:00Z", version="7.0-r1-0"
    )
    selected = releases.resolve_latest_release(StubApi([old_value]))  # type: ignore[arg-type]

    with pytest.raises(releases.ReleaseError, match="newer or changed"):
        releases.verify_release_is_current(  # type: ignore[arg-type]
            selected, StubApi([old_value, release_value()])
        )


def test_image_release_labels_reject_stale_cache() -> None:
    selected = parsed_release()
    asset = selected.executable(*SYSTEM)
    labels = releases.image_release_labels(selected, asset, *SYSTEM)
    releases.verify_image_release_labels(labels, selected, asset, *SYSTEM)
    labels[f"{releases.IMAGE_LABEL_PREFIX}.commit"] = "f" * 40

    with pytest.raises(releases.ReleaseError, match="label differs"):
        releases.verify_image_release_labels(labels, selected, asset, *SYSTEM)
    with pytest.raises(releases.ReleaseError, match="does not match"):
        releases.image_release_labels(selected, asset, DISTRO, "arm64")


def test_verify_develop_commit_requires_selected_merge_base() -> None:
    api = releases.GitHubApi()
    api.get_json = lambda _url: {  # type: ignore[method-assign]
        "merge_base_commit": {"sha": "f" * 40},
        "status": "ahead",
    }

    with pytest.raises(releases.ReleaseError, match="not in current develop"):
        api.verify_develop_commit(COMMIT)


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        (
            {"ref": f"refs/tags/{TAG}", "object": {"sha": COMMIT, "type": "commit"}},
            None,
        ),
        (
            {"ref": f"refs/tags/{TAG}", "object": {"sha": "f" * 40, "type": "commit"}},
            "not point at its release commit",
        ),
        (
            {"ref": f"refs/tags/{TAG}", "object": {"sha": COMMIT, "type": "tag"}},
            "directly at a commit",
        ),
        (
            {"ref": f"refs/tags/{TAG}-x", "object": {"sha": COMMIT, "type": "commit"}},
            "not exact",
        ),
    ],
)
def test_verify_tag_commit_requires_exact_lightweight_tag(
    payload: dict[str, Any], message: str | None
) -> None:
    api = releases.GitHubApi()
    urls: list[str] = []

    def get_json(url: str) -> Any:
        urls.append(url)
        return payload

    api.get_json = get_json  # type: ignore[method-assign]

    if message is None:
        api.verify_tag_commit(TAG, COMMIT)
    else:
        with pytest.raises(releases.ReleaseError, match=message):
            api.verify_tag_commit(TAG, COMMIT)
    assert urls == [f"{releases.TAG_REF_API}/{TAG}"]


def stage_build(directory: Path, files: dict[str, bytes]) -> None:
    directory.mkdir(exist_ok=True)
    for name, value in files.items():
        write_private(directory / name, value)


@pytest.mark.parametrize("architecture", releases.ARCHITECTURES)
def test_a_complete_build_is_accepted(tmp_path: Path, architecture: str) -> None:
    files = build_files()
    stage_build(tmp_path / "stage", files)
    path = releases.validate_build(
        tmp_path / "stage",
        release=parsed_release(files),
        distro=DISTRO,
        architecture=architecture,
    )
    assert path.name == releases.executable_name(VERSION, DISTRO, architecture)


@pytest.mark.parametrize(
    ("manifest", "message"),
    (
        ({"commit": "f" * 40}, "wrong commit"),
        ({"version": "7.0-r1-2"}, "wrong version"),
        ({"distro": "debian-12"}, "wrong distro"),
        ({"architecture": "arm64"}, "wrong architecture"),
        ({"schema": 2}, "wrong schema"),
        ({"python_packages": {"aioquic": "1.0"}}, "lacks a required"),
    ),
)
def test_a_build_with_another_identity_is_rejected(
    tmp_path: Path, manifest: dict[str, Any], message: str
) -> None:
    files = build_files(manifest=manifest)
    stage_build(tmp_path / "stage", files)
    with pytest.raises(releases.ReleaseError, match=message):
        releases.validate_build(
            tmp_path / "stage",
            release=parsed_release(files),
            distro=DISTRO,
            architecture=ARCHITECTURE,
        )


def test_build_bytes_and_checksums_must_match_the_release(tmp_path: Path) -> None:
    files = build_files()
    stage = tmp_path / "stage"
    stage_build(stage, files)
    executable = stage / releases.executable_name(VERSION, *SYSTEM)
    write_private(executable, b"x" * executable.stat().st_size)
    with pytest.raises(releases.ReleaseError, match="digest does not match"):
        releases.validate_build(
            stage,
            release=parsed_release(files),
            distro=DISTRO,
            architecture=ARCHITECTURE,
        )

    files[releases.CHECKSUMS] = f"{'a' * 64}  other\n".encode()
    stage_build(stage, files)
    with pytest.raises(releases.ReleaseError, match="SHA256SUMS differs"):
        releases.validate_build(
            stage,
            release=parsed_release(files),
            distro=DISTRO,
            architecture=ARCHITECTURE,
        )


@pytest.mark.parametrize(
    "content", (b"", b"short  name\n", b"a" * 64 + b"  ../name\n", b"a" * 64 + b"  x")
)
def test_malformed_checksums_are_rejected(content: bytes) -> None:
    with pytest.raises(releases.ReleaseError, match="SHA256SUMS"):
        releases.parse_checksums(content)


class Response(io.BytesIO):
    def __init__(self, value: bytes, url: str) -> None:
        super().__init__(value)
        self.headers = {"Content-Length": str(len(value))}
        self._url = url

    def geturl(self) -> str:
        return self._url

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_arguments: object) -> None:
        self.close()


class Opener:
    def __init__(self, value: bytes, url: str) -> None:
        self.value = value
        self.url = url

    def open(self, _request: object, *, timeout: float) -> Response:
        assert timeout == releases.HTTP_TIMEOUT
        return Response(self.value, self.url)


def test_download_asset_creates_verified_private_file(tmp_path: Path) -> None:
    value = b"release-asset"
    asset = releases.ReleaseAsset(
        1,
        releases.CHECKSUMS,
        len(value),
        hashlib.sha256(value).hexdigest(),
        "https://github.com/kogeler/xpra/releases/download/tag/asset",
    )
    destination = tmp_path / "asset"

    releases.download_asset(  # type: ignore[arg-type]
        asset,
        destination,
        opener=Opener(
            value,
            "https://release-assets.githubusercontent.com/github-production-release-asset",
        ),
    )

    assert destination.read_bytes() == value
    assert destination.stat().st_mode & 0o777 == 0o600


def test_download_failure_removes_partial_file(tmp_path: Path) -> None:
    value = b"release-asset"
    asset = releases.ReleaseAsset(
        1,
        releases.CHECKSUMS,
        len(value) + 1,
        hashlib.sha256(value).hexdigest(),
        "https://github.com/kogeler/xpra/releases/download/tag/asset",
    )
    destination = tmp_path / "asset"

    with pytest.raises(releases.ReleaseError, match="Content-Length"):
        releases.download_asset(  # type: ignore[arg-type]
            asset,
            destination,
            opener=Opener(
                value,
                "https://release-assets.githubusercontent.com/github-production-release-asset",
            ),
        )

    assert not destination.exists()


def http_error(status: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://github.com/x", status, "x", Message(), None)


class Unsteady(Opener):
    """Fail with each given error, or cut the answer short, before succeeding."""

    def __init__(self, failures: list[Exception | int]) -> None:
        super().__init__(
            b"release-asset", "https://release-assets.githubusercontent.com/asset"
        )
        self.failures = failures
        self.requests = 0

    def open(self, _request: object, *, timeout: float) -> Response:
        self.requests += 1
        response = super().open(_request, timeout=timeout)
        if self.failures:
            failure = self.failures.pop(0)
            if isinstance(failure, Exception):
                raise failure
            response.truncate(failure)
        return response


def fetch(opener: Opener, destination: Path, *, sha256: str | None = None) -> None:
    asset = releases.ReleaseAsset(
        1,
        releases.CHECKSUMS,
        len(opener.value),
        sha256 or hashlib.sha256(opener.value).hexdigest(),
        "https://github.com/kogeler/xpra/releases/download/tag/asset",
    )
    releases.download_asset(asset, destination, opener=opener)  # type: ignore[arg-type]


def test_a_download_survives_a_failing_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pauses: list[float] = []
    monkeypatch.setattr(releases.time, "sleep", pauses.append)
    opener = Unsteady(
        [urllib.error.URLError(ConnectionResetError("reset")), http_error(503), 5]
    )

    fetch(opener, tmp_path / "asset")

    assert (tmp_path / "asset").read_bytes() == opener.value
    assert opener.requests == 4
    assert pauses == sorted(pauses) and len(pauses) == 3


@pytest.mark.parametrize(
    ("failure", "requests"),
    (
        (TimeoutError("timed out"), releases.HTTP_ATTEMPTS),
        (http.client.IncompleteRead(b""), releases.HTTP_ATTEMPTS),
        (http_error(404), 1),
        (OSError(28, "No space left on device"), 1),
        (urllib.error.URLError(ssl.SSLCertVerificationError("untrusted")), 1),
    ),
)
def test_only_network_failures_are_repeated_and_all_are_named(
    failure: Exception,
    requests: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(releases.time, "sleep", lambda _seconds: None)
    opener = Unsteady([failure] * 10)

    with pytest.raises(releases.ReleaseError) as raised:
        fetch(opener, tmp_path / "asset")

    assert str(failure) in str(raised.value)
    assert opener.requests == requests
    assert not (tmp_path / "asset").exists()


def test_wrong_content_is_refused_at_once(tmp_path: Path) -> None:
    opener = Unsteady([])
    with pytest.raises(releases.ReleaseError, match="does not match"):
        fetch(opener, tmp_path / "asset", sha256="0" * 64)
    assert opener.requests == 1
    assert not (tmp_path / "asset").exists()


def test_verify_file_rejects_hard_link(tmp_path: Path) -> None:
    value = b"archive"
    path = tmp_path / "file"
    write_private(path, value)
    os.link(path, tmp_path / "other")

    with pytest.raises(releases.ReleaseError, match="identity or size"):
        releases.verify_file(
            path, size=len(value), sha256=hashlib.sha256(value).hexdigest()
        )


def command_result(
    arguments: list[str] | tuple[str, ...],
    *,
    stdout: str = "",
    stderr: str = "",
    returncode: int = 0,
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(arguments, returncode, stdout, stderr)


def test_privileged_commands_use_the_fixed_sudo_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, ...]] = []

    def runner(arguments: releases.Sequence[str]) -> subprocess.CompletedProcess[str]:
        calls.append(tuple(arguments))
        return command_result(tuple(arguments), stdout="ok\n")

    monkeypatch.setattr(releases, "run_command", runner)

    completed = releases.run_sudo_command((releases.APT_GET, "update"))

    assert completed.stdout == "ok\n"
    assert calls == [
        (
            releases.SUDO,
            "--",
            releases.ENV,
            "DEBIAN_FRONTEND=noninteractive",
            "LANG=C.UTF-8",
            "LC_ALL=C.UTF-8",
            releases.APT_GET,
            "update",
        )
    ]


def test_detect_system_rejects_unreadable_state_before_command_or_network(
    tmp_path: Path,
) -> None:
    called = False

    def runner(arguments: releases.Sequence[str]) -> subprocess.CompletedProcess[str]:
        nonlocal called
        called = True
        return command_result(tuple(arguments))

    with pytest.raises(releases.ReleaseError, match="cannot read /etc/os-release"):
        releases.detect_system(
            os_release_path=tmp_path / "missing",
            runner=runner,
        )
    assert called is False


@pytest.mark.parametrize(
    ("content", "distro"),
    [
        ('ID=debian\nVERSION_ID="13"\n', "debian-13"),
        ('ID="ubuntu"\nVERSION_ID=26.04\n', "ubuntu-26.04"),
    ],
)
def test_detect_system_accepts_only_exact_supported_os(
    tmp_path: Path, content: str, distro: str
) -> None:
    os_release = tmp_path / "os-release"
    os_release.write_text(content, encoding="utf-8")

    def runner(arguments: releases.Sequence[str]) -> subprocess.CompletedProcess[str]:
        assert tuple(arguments) == (releases.DPKG, "--print-architecture")
        return command_result(tuple(arguments), stdout="amd64\n")

    target = releases.detect_system(
        os_release_path=os_release,
        runner=runner,
    )

    assert target.distro == distro
    assert target.architecture == "amd64"


def test_detect_system_rejects_derivative_and_architecture(tmp_path: Path) -> None:
    os_release = tmp_path / "os-release"
    os_release.write_text("ID=debian\nVERSION_ID=12\n", encoding="utf-8")

    with pytest.raises(releases.ReleaseError, match="only Debian 13"):
        releases.detect_system(
            os_release_path=os_release,
            runner=lambda arguments: command_result(tuple(arguments), stdout="amd64\n"),
        )

    os_release.write_text("ID=debian\nVERSION_ID=13\n", encoding="utf-8")
    with pytest.raises(releases.ReleaseError, match="only amd64 and arm64"):
        releases.detect_system(
            os_release_path=os_release,
            runner=lambda arguments: command_result(
                tuple(arguments), stdout="riscv64\n"
            ),
        )


def test_detect_system_accepts_standard_os_release_symlink(tmp_path: Path) -> None:
    canonical = tmp_path / "usr/lib/os-release"
    canonical.parent.mkdir(parents=True)
    canonical.write_text("ID=debian\nVERSION_ID=13\n", encoding="utf-8")
    link = tmp_path / "etc/os-release"
    link.parent.mkdir()
    link.symlink_to(canonical)

    target = releases.detect_system(
        os_release_path=link,
        runner=lambda arguments: command_result(tuple(arguments), stdout="amd64\n"),
    )

    assert target.distro == "debian-13"


class Host:
    """One fixture host whose only real effects stay inside its home."""

    def __init__(
        self,
        root: Path,
        *,
        packages: str = "",
        plan: str = "",
        architecture: str = ARCHITECTURE,
    ) -> None:
        self.architecture = architecture
        self.home = root / "home"
        self.home.mkdir()
        self.os_release = root / "os-release"
        self.os_release.write_text("ID=debian\nVERSION_ID=13\n", encoding="utf-8")
        self.packages = packages
        self.plan = plan
        self.calls: list[tuple[str, ...]] = []
        self.root_calls: list[tuple[str, ...]] = []

    def run(
        self, arguments: releases.Sequence[str]
    ) -> subprocess.CompletedProcess[str]:
        command = tuple(arguments)
        self.calls.append(command)
        output = ""
        if command == (releases.DPKG, "--print-architecture"):
            output = f"{self.architecture}\n"
        elif command[0] == releases.DPKG_QUERY:
            output = self.packages
        elif command == (str(self.home / releases.EXECUTABLE), "--version"):
            output = "xpra v7.0-r1\n"
        return command_result(command, stdout=output)

    def run_as_root(
        self, arguments: releases.Sequence[str]
    ) -> subprocess.CompletedProcess[str]:
        command = tuple(arguments)
        self.root_calls.append(command)
        if command[0] == releases.DPKG_QUERY:
            return command_result(command, stdout=self.packages)
        assert command[0] == releases.APT_GET
        if "purge" in command and "--simulate" not in command:
            self.packages = ""
        return command_result(
            command, stdout=self.plan if "--simulate" in command else ""
        )

    def install(self, api: Any, **options: Any) -> dict[str, Any]:
        return releases.install_latest_release(
            runner=self.run,
            privileged_runner=self.run_as_root,
            api=api,
            os_release_path=self.os_release,
            environment={"HOME": str(self.home)},
            staging_parent=self.home.parent,
            **options,
        )


@pytest.fixture
def downloads(monkeypatch: pytest.MonkeyPatch) -> dict[str, bytes]:
    files = build_files()

    def download(asset: releases.ReleaseAsset, destination: Path) -> None:
        write_private(destination, files[asset.name])

    monkeypatch.setattr(releases, "download_asset", download)
    return files


DEB = f"xpra:amd64\txpra\txpra\tii \t{VERSION}\n"


@pytest.mark.parametrize("architecture", releases.ARCHITECTURES)
def test_install_uses_root_only_for_apt(
    tmp_path: Path, downloads: dict[str, bytes], architecture: str
) -> None:
    host = Host(tmp_path, architecture=architecture)
    result = host.install(
        StubApi([release_value(files=downloads)]),
        confirmation=lambda _installed: pytest.fail("a fresh host needs no prompt"),
    )
    executable = host.home / releases.EXECUTABLE
    assert executable.read_bytes() == downloads[result["asset_name"]]
    assert executable.stat().st_mode & 0o777 == 0o700
    assert result["executable"] == str(executable)
    assert result["purged_packages"] == [] and result["replaced_executable"] is False
    apt = [call[1:] for call in host.root_calls if call[0] == releases.APT_GET]
    packages = releases.required_apt_packages(architecture)
    assert result["architecture"] == architecture
    # No distribution has libvpl2 for arm64, so asking for it would fail there.
    assert ("libvpl2" in packages) is (architecture == "amd64")
    assert apt == [
        ("update",),
        ("--simulate", "--no-install-recommends", "install", *packages),
        ("install", "--yes", "--no-remove", "--no-install-recommends", *packages),
    ]
    assert not list(tmp_path.glob("xpra-release-download-*"))
    assert not list(executable.parent.glob(".xpra-*"))


def test_install_replaces_old_packages_and_executable_after_consent(
    tmp_path: Path, downloads: dict[str, bytes]
) -> None:
    host = Host(tmp_path, packages=DEB, plan="Remv xpra [1]\nPurg xpra:amd64 [1]\n")
    executable = host.home / releases.EXECUTABLE
    executable.parent.mkdir(parents=True)
    executable.write_text("old", encoding="utf-8")
    asked: list[releases.InstalledXpra] = []

    def accept(installed: releases.InstalledXpra) -> bool:
        asked.append(installed)
        return True

    result = host.install(
        StubApi([release_value(files=downloads)]), confirmation=accept
    )
    assert [package.binary for package in asked[0].packages] == ["xpra:amd64"]
    assert asked[0].executable == executable
    assert result["purged_packages"] == ["xpra:amd64"]
    assert result["replaced_executable"] is True
    assert executable.read_bytes() == downloads[result["asset_name"]]
    assert host.root_calls.index(
        (releases.APT_GET, "--simulate", "purge", "xpra:amd64")
    ) < host.root_calls.index((releases.APT_GET, "purge", "--yes", "xpra:amd64"))


# A dependent package, and an Xpra package that the operator never confirmed.
@pytest.mark.parametrize("other", ("desktop-session", "xpra-common"))
@pytest.mark.parametrize("packages", ("", DEB))
def test_install_refuses_to_remove_unconfirmed_packages(
    tmp_path: Path, downloads: dict[str, bytes], packages: str, other: str
) -> None:
    host = Host(tmp_path, packages=packages, plan=f"Remv {other} [1]\n")
    with pytest.raises(releases.ReleaseError, match=f"{other}.*no packages"):
        host.install(
            StubApi([release_value(files=downloads)]),
            confirmation=lambda _installed: True,
        )
    assert not (host.home / releases.EXECUTABLE).exists()
    assert not any("--yes" in call for call in host.root_calls)


def test_an_unusable_destination_fails_before_the_first_change(
    tmp_path: Path, downloads: dict[str, bytes]
) -> None:
    host = Host(tmp_path, packages=DEB)
    (host.home / releases.EXECUTABLE).mkdir(parents=True)
    with pytest.raises(releases.ReleaseError, match="is a directory$"):
        host.install(
            StubApi([release_value(files=downloads)]),
            confirmation=lambda _installed: True,
        )
    assert host.packages == DEB
    assert not any("--yes" in call for call in host.root_calls)


def test_xpra_changed_after_the_confirmation_stops_the_installation(
    tmp_path: Path, downloads: dict[str, bytes]
) -> None:
    host = Host(tmp_path, packages=DEB)

    def accept(_installed: releases.InstalledXpra) -> bool:
        host.packages += DEB.replace("xpra", "xpra-late", 2)
        return True

    with pytest.raises(releases.ReleaseError, match="changed after confirmation"):
        host.install(StubApi([release_value(files=downloads)]), confirmation=accept)
    assert not any("--yes" in call for call in host.root_calls)
    assert not list((host.home / ".local/bin").iterdir())


def test_the_installed_executable_is_verified(tmp_path: Path) -> None:
    executable = tmp_path / "xpra"
    executable.write_bytes(b"xpra")
    digest = hashlib.sha256(b"xpra").hexdigest()

    def runner(
        packages: str = "", version: str = "xpra v7.0-r1"
    ) -> releases.CommandRunner:
        def run(
            arguments: releases.Sequence[str],
        ) -> subprocess.CompletedProcess[str]:
            command = tuple(arguments)
            output = packages if command[0] == releases.DPKG_QUERY else version
            return command_result(command, stdout=output)

        return run

    releases.verify_installed(executable, "7.0-r1-1", digest, runner=runner())
    for options, changed, reason in (
        ({"packages": DEB}, digest, "packages remain"),
        ({"version": "xpra v6.0-r1"}, digest, "another version"),
        ({}, "0" * 64, "differs from its release"),
    ):
        with pytest.raises(releases.ReleaseError, match=reason):
            releases.verify_installed(
                executable, "7.0-r1-1", changed, runner=runner(**options)
            )
    with pytest.raises(releases.ReleaseError, match="is missing"):
        releases.verify_installed(
            tmp_path / "missing", "7.0-r1-1", digest, runner=runner()
        )


def test_a_failed_change_says_that_the_installation_is_incomplete(
    tmp_path: Path, downloads: dict[str, bytes], monkeypatch: pytest.MonkeyPatch
) -> None:
    host = Host(tmp_path)

    def failing(_source: Path, _home: Path) -> Path:
        raise OSError("disk full")

    monkeypatch.setattr(releases, "place_executable", failing)
    with pytest.raises(releases.ReleaseError, match="installation is incomplete"):
        host.install(StubApi([release_value(files=downloads)]))


def test_declined_installation_stops_before_release_network(tmp_path: Path) -> None:
    host = Host(tmp_path, packages=DEB)

    class NoNetworkApi:
        def releases(self) -> tuple[Any, ...]:
            raise AssertionError("release API must not run after declined confirmation")

    with pytest.raises(releases.InstallationCancelled, match="no changes"):
        host.install(NoNetworkApi(), confirmation=lambda _installed: False)
    assert host.root_calls == []


def test_the_account_must_run_the_installer_itself(tmp_path: Path) -> None:
    own = {"HOME": str(tmp_path)}
    assert releases.account_home(os.getuid(), own) == tmp_path
    with pytest.raises(releases.ReleaseError, match="without sudo"):
        releases.account_home(0, own | {"SUDO_UID": "1000"})
    for home in ("", "relative", "/", str(tmp_path / "missing")):
        with pytest.raises(releases.ReleaseError, match="own directory"):
            releases.account_home(os.getuid(), {"HOME": home})


def test_placing_an_executable_never_writes_into_the_running_one(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.write_bytes(b"new")
    executable = tmp_path / releases.EXECUTABLE
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"old")
    with executable.open("rb") as running:
        staged = releases.stage_executable(source, tmp_path)
        assert staged.parent == executable.parent
        assert executable.read_bytes() == b"old"
        assert releases.place_executable(staged, tmp_path) == executable
        assert running.read() == b"old"
    assert executable.read_bytes() == b"new"
    # A link is replaced, not followed.
    target = tmp_path / "target"
    target.write_bytes(b"target")
    executable.unlink()
    executable.symlink_to(target)
    releases.place_executable(releases.stage_executable(source, tmp_path), tmp_path)
    assert not executable.is_symlink()
    assert target.read_bytes() == b"target"


def test_xpra_inventory_uses_namespace_and_source_metadata() -> None:
    output = "".join(
        (
            "ordinary:amd64\tordinary\tordinary\tii \t1\n",
            f"xpra:amd64\txpra\txpra\tii \t{VERSION}\n",
            f"xpra-client:amd64\txpra-client\txpra\trc \t{VERSION}\n",
            f"python3-xpra-helper:amd64\tpython3-xpra-helper\txpra\tii \t{VERSION}\n",
        )
    )

    packages = releases.list_xpra_packages(
        runner=lambda arguments: command_result(tuple(arguments), stdout=output)
    )

    assert [package.package for package in packages] == [
        "python3-xpra-helper",
        "xpra",
        "xpra-client",
    ]
    assert packages[-1].status == "rc "


def test_existing_xpra_inventory_requires_an_explicit_interactive_yes() -> None:
    packages = (
        releases.InstalledPackage("xpra:amd64", "xpra", "xpra", "ii ", VERSION),
        releases.InstalledPackage(
            "xpra-client:amd64", "xpra-client", "xpra", "rc ", VERSION
        ),
    )
    installed = releases.InstalledXpra(packages, Path("/home/x/.local/bin/xpra"))
    rejected_output = io.StringIO()

    assert not releases.confirm_xpra_replacement(
        installed,
        input_stream=io.StringIO("n\n"),
        output_stream=rejected_output,
    )
    prompt = rejected_output.getvalue()
    assert "xpra:amd64" in prompt
    assert "xpra-client:amd64" in prompt
    assert VERSION in prompt
    assert "dpkg status: ii" in prompt
    assert "dpkg status: rc" in prompt
    assert "  - /home/x/.local/bin/xpra\n" in prompt
    assert prompt.endswith("[y/N]: ")

    assert releases.confirm_xpra_replacement(
        installed,
        input_stream=io.StringIO("yes\n"),
        output_stream=io.StringIO(),
    )
    assert not releases.confirm_xpra_replacement(
        installed,
        input_stream=io.StringIO("\n"),
        output_stream=io.StringIO(),
    )


def test_default_confirmation_uses_the_controlling_terminal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    package = releases.InstalledPackage("xpra:amd64", "xpra", "xpra", "ii ", VERSION)

    class TerminalInput:
        def __init__(self) -> None:
            self.closed = False

        @staticmethod
        def readline() -> str:
            return "yes\n"

        def close(self) -> None:
            self.closed = True

    class TerminalOutput:
        def __init__(self) -> None:
            self.output = io.StringIO()
            self.closed = False

        def write(self, value: str) -> int:
            return self.output.write(value)

        def flush(self) -> None:
            self.output.flush()

        def close(self) -> None:
            self.closed = True

    terminal_input = TerminalInput()
    terminal_output = TerminalOutput()
    calls: list[tuple[object, ...]] = []

    def open_terminal(
        path: str, mode: str, **options: object
    ) -> TerminalInput | TerminalOutput:
        calls.append((path, mode, options))
        if mode == "r":
            return terminal_input
        if mode == "w":
            return terminal_output
        raise AssertionError(f"unexpected terminal mode: {mode}")

    monkeypatch.setattr("builtins.open", open_terminal)

    assert releases.confirm_xpra_replacement(releases.InstalledXpra((package,), None))
    assert calls == [
        (
            "/dev/tty",
            "r",
            {"encoding": "utf-8", "errors": "strict"},
        ),
        (
            "/dev/tty",
            "w",
            {"encoding": "utf-8", "errors": "strict", "buffering": 1},
        ),
    ]
    assert terminal_input.closed
    assert terminal_output.closed
    assert "xpra:amd64" in terminal_output.output.getvalue()
    assert terminal_output.output.getvalue().endswith("[y/N]: ")


class TerminalInputText(io.StringIO):
    """Standard input that is a terminal of its own."""

    def isatty(self) -> bool:
        return True


def test_a_piped_answer_never_confirms(monkeypatch: pytest.MonkeyPatch) -> None:
    package = releases.InstalledPackage("xpra:amd64", "xpra", "xpra", "ii ", VERSION)

    def no_terminal(*_arguments: object, **_options: object) -> None:
        raise OSError("no controlling terminal")

    monkeypatch.setattr("builtins.open", no_terminal)
    monkeypatch.setattr(releases.sys, "stdin", io.StringIO("y\n"))
    with pytest.raises(releases.ReleaseError, match="from a terminal; no changes"):
        releases.confirm_xpra_replacement(releases.InstalledXpra((package,), None))


def test_default_confirmation_falls_back_without_a_controlling_terminal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    package = releases.InstalledPackage("xpra:amd64", "xpra", "xpra", "ii ", VERSION)
    output = io.StringIO()

    def no_terminal(*_arguments: object, **_options: object) -> None:
        raise OSError("no controlling terminal")

    monkeypatch.setattr("builtins.open", no_terminal)
    monkeypatch.setattr(releases.sys, "stdin", TerminalInputText("y\n"))
    monkeypatch.setattr(releases.sys, "stderr", output)

    assert releases.confirm_xpra_replacement(releases.InstalledXpra((package,), None))
    assert "xpra:amd64" in output.getvalue()


def test_default_confirmation_closes_partial_terminal_before_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    package = releases.InstalledPackage("xpra:amd64", "xpra", "xpra", "ii ", VERSION)
    output = io.StringIO()

    class TerminalInput:
        closed = False

        def close(self) -> None:
            self.closed = True

    terminal_input = TerminalInput()

    def open_terminal(_path: str, mode: str, **_options: object) -> TerminalInput:
        if mode == "r":
            return terminal_input
        raise OSError("terminal output unavailable")

    monkeypatch.setattr("builtins.open", open_terminal)
    monkeypatch.setattr(releases.sys, "stdin", TerminalInputText("yes\n"))
    monkeypatch.setattr(releases.sys, "stderr", output)

    assert releases.confirm_xpra_replacement(releases.InstalledXpra((package,), None))
    assert terminal_input.closed
    assert output.getvalue().endswith("[y/N]: ")


def test_empty_xpra_inventory_needs_no_prompt() -> None:
    output = io.StringIO()

    assert releases.confirm_xpra_replacement(
        releases.InstalledXpra((), None),
        input_stream=io.StringIO(""),
        output_stream=output,
    )
    assert output.getvalue() == ""


def test_empty_purge_skips_apt_and_rechecks_inventory() -> None:
    calls: list[tuple[str, ...]] = []

    def runner(arguments: releases.Sequence[str]) -> subprocess.CompletedProcess[str]:
        calls.append(tuple(arguments))
        return command_result(tuple(arguments), stdout="")

    releases.purge_xpra_packages((), runner=runner)

    assert calls == [
        (
            releases.DPKG_QUERY,
            "--show",
            (
                "--showformat=${binary:Package}\\t${Package}\\t"
                "${source:Package}\\t${db:Status-Abbrev}\\t${Version}\\n"
            ),
        )
    ]


def test_cli_defaults_to_install_and_has_no_confirmation_bypass(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: list[str | None] = []

    def install(*, release_name: str | None) -> dict[str, Any]:
        calls.append(release_name)
        return {"schema": 1, "status": "installed"}

    monkeypatch.setattr(releases, "install_latest_release", install)

    assert releases.main([]) == 0
    assert calls == [None]
    assert json.loads(capsys.readouterr().out) == {
        "schema": 1,
        "status": "installed",
    }
    with pytest.raises(SystemExit):
        releases.parser().parse_args(("install", "--yes-purge-existing-xpra"))


@pytest.mark.parametrize(
    "argv",
    (
        ("--release", VERSION),
        ("install", "--release", VERSION),
        ("--release", VERSION, "install"),
    ),
)
def test_cli_installs_named_release(
    monkeypatch: pytest.MonkeyPatch, argv: tuple[str, ...]
) -> None:
    calls: list[str | None] = []

    def install(*, release_name: str | None) -> dict[str, Any]:
        calls.append(release_name)
        return {"schema": 1}

    monkeypatch.setattr(releases, "install_latest_release", install)

    assert releases.main(argv) == 0
    assert calls == [VERSION]


def test_cli_resolves_named_release_and_rejects_invalid_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    selected = parsed_release()
    calls: list[str | None] = []

    def resolve(release_name: str | None = None) -> releases.ForkRelease:
        calls.append(release_name)
        return selected

    monkeypatch.setattr(releases, "release_from_environment", resolve)

    assert releases.main(["resolve", "--release", VERSION]) == 0
    assert releases.main(["resolve"]) == 0
    assert calls == [VERSION, None]
    with pytest.raises(SystemExit):
        releases.parser().parse_args(("--release", "../x"))


def test_cli_declined_confirmation_exits_without_success(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def cancelled(*, release_name: str | None) -> dict[str, Any]:
        raise releases.InstallationCancelled(
            "installation cancelled; no changes were made"
        )

    monkeypatch.setattr(releases, "install_latest_release", cancelled)

    assert releases.main([]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "cancelled; no changes were made" in captured.err
