# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Selection and verification of the Xpra fork's releases."""

from __future__ import annotations

import hashlib
import io
import json
import urllib.error
from email.message import Message
from typing import Any

import pytest

from elsewindow import xpra_host
from elsewindow import xpra_release as releases

VERSION = "8.0-r1-1"
COMMIT = "a" * 40


def release_value(
    version: str = VERSION, published_at: str = "2026-08-29T12:00:00Z", **changes: Any
) -> dict[str, Any]:
    """Return one release as the GitHub API describes it."""
    tag = f"{releases.TAG_PREFIX}{version}"
    marker = {
        "commit": COMMIT,
        "owner": releases.MARKER_OWNER,
        "run_id": "123",
        "schema": 1,
        "tag": tag,
    }
    names = (
        "SHA256SUMS",
        *(
            f"xpra-{version}-{system}-{architecture}{suffix}"
            for system in ("debian-13", "ubuntu-26.04", "fedora-44")
            for architecture in ("amd64", "arm64")
            for suffix in ("", ".manifest.json")
        ),
    )
    return {
        "assets": [
            {
                "browser_download_url": (
                    f"https://github.com/kogeler/xpra/releases/download/{tag}/{name}"
                ),
                "digest": f"sha256:{hashlib.sha256(name.encode()).hexdigest()}",
                "id": index,
                "name": name,
                "size": 100 + index,
            }
            for index, name in enumerate(names, 1)
        ],
        "body": f"Xpra.\n\n{releases.MARKER_PREFIX} {json.dumps(marker)} -->\n",
        "draft": False,
        "id": 10,
        "prerelease": False,
        "published_at": published_at,
        "tag_name": tag,
        "target_commitish": COMMIT,
        **changes,
    }


class Api(releases.GitHubApi):
    """Answer API requests from fixtures."""

    def __init__(self, *values: Any, tag_commit: str = COMMIT, kind: str = "commit"):
        self.values = values
        self.tag_commit = tag_commit
        self.kind = kind

    def get_json(self, url: str) -> Any:
        if url.startswith(releases.TAG_REF_API):
            return {
                "ref": f"refs/tags/{url.rpartition('/')[2]}",
                "object": {"type": self.kind, "sha": self.tag_commit},
            }
        return list(self.values)


def test_the_newest_release_or_the_named_one_is_selected() -> None:
    api = Api(
        release_value("8.0-r1-1", "2026-08-01T00:00:00Z"),
        release_value("8.0-r1-3", "2026-08-03T00:00:00Z"),
        release_value("8.0-r1-2", "2026-08-02T00:00:00Z"),
    )
    assert releases.resolve_release(api).version == "8.0-r1-3"
    assert releases.resolve_release(api, "8.0-r1-2").version == "8.0-r1-2"
    with pytest.raises(releases.ReleaseError, match="no standalone release 8.0-r1-9"):
        releases.resolve_release(api, "8.0-r1-9")
    with pytest.raises(releases.ReleaseError, match="no standalone release;"):
        releases.resolve_release(Api())


def test_the_version_decides_and_not_the_date() -> None:
    api = Api(
        release_value("8.0-r44374-10", "2026-08-01T00:00:00Z"),
        release_value("8.0-r44374-9", "2026-08-02T00:00:00Z"),
        release_value("7.12-r50000-1", "2026-08-03T00:00:00Z"),
        release_value("8.0-r44374-11", "2026-08-04T00:00:00Z")
        | {"tag_name": "standalone-next"},
    )
    assert releases.resolve_release(api).version == "8.0-r44374-10"


def test_other_releases_never_hide_the_selected_one() -> None:
    later = "2026-09-01T00:00:00Z"
    api = Api(
        release_value(),
        release_value("9.0-r1-1", later, draft=True),
        release_value("9.0-r1-2", later, prerelease=True),
        release_value("9.0-r1-3", later, body=None),
    )
    assert releases.resolve_release(api).version == VERSION


def test_a_release_names_exactly_one_file_for_each_system() -> None:
    value = release_value()
    release = releases.parse_release(value)
    asset = release.executable("ubuntu-26.04", "arm64")
    raw = next(item for item in value["assets"] if item["name"] == asset.name)
    assert asset.request() == {
        "url": raw["browser_download_url"],
        "size": raw["size"],
        "sha256": raw["digest"].removeprefix("sha256:"),
    }
    with pytest.raises(releases.ReleaseError, match="no build for debian-14 amd64"):
        release.executable("debian-14", "amd64")


def test_release_body_line_endings_do_not_hide_the_marker() -> None:
    value = release_value()
    value["body"] = value["body"].replace("\n", "\r\n")
    assert releases.parse_release(value).version == VERSION


def _asset(value: dict[str, Any], **changes: Any) -> None:
    build = next(item for item in value["assets"] if item["name"].endswith("13-amd64"))
    build.update(changes)


@pytest.mark.parametrize(
    ("mutate", "message"),
    (
        (lambda v: v.update(body=v["body"] * 2), "single standalone marker"),
        (lambda v: v.update(body=v["body"].replace("123", '1"')), "invalid JSON"),
        (lambda v: v.update(body=v["body"].replace(": 1,", ": 2,")), "not canonical"),
        (lambda v: v.update(tag_name="standalone-9.0-r1-1"), "does not match"),
        (lambda v: v.update(target_commitish="b" * 40), "target"),
        (lambda v: v.update(assets=None), "no asset list"),
        (lambda v: v["assets"].extend(v["assets"]), "duplicate"),
        (lambda v: _asset(v, digest="md5:1"), "SHA-256"),
        (lambda v: _asset(v, size=0), "positive integer"),
        (lambda v: _asset(v, size=2**40), "too large"),
        (lambda v: _asset(v, browser_download_url="https://x.invalid/"), "allowed"),
    ),
)
def test_release_metadata_fails_closed(mutate: Any, message: str) -> None:
    value = release_value()
    mutate(value)
    with pytest.raises(releases.ReleaseError, match=message):
        releases.parse_release(value)


def test_the_tag_must_point_directly_at_the_commit() -> None:
    for api in (
        Api(release_value(), tag_commit="b" * 40),
        Api(release_value(), kind="tag"),
    ):
        with pytest.raises(releases.ReleaseError, match="does not point"):
            releases.resolve_release(api)


@pytest.mark.parametrize("value", ("", "latest", "8.0", "../x", "8.0-r1-1\n", "a b"))
def test_only_a_release_version_is_a_version(value: str) -> None:
    with pytest.raises(ValueError, match="release version"):
        releases.release_version(value)
    assert releases.release_version(f"standalone-{VERSION}") == VERSION


class Opener:
    def __init__(self, result: bytes | Exception) -> None:
        self.result = result
        self.requests: list[Any] = []

    def open(self, request: Any, *, timeout: float) -> io.BytesIO:
        self.requests.append(request)
        if isinstance(self.result, Exception):
            raise self.result
        return io.BytesIO(self.result)


def test_the_token_goes_only_to_the_api() -> None:
    opener = Opener(b"[]")
    api = releases.GitHubApi(token="secret", opener=opener)  # type: ignore[arg-type]
    assert api.releases() == ()
    assert opener.requests[0].get_header("Authorization") == "Bearer secret"
    with pytest.raises(releases.ReleaseError, match="allowed HTTPS hosts"):
        api.get_json("https://github.com/x")
    assert len(opener.requests) == 1


def test_a_refused_redirect_is_a_release_error() -> None:
    class Redirecting:
        def open(self, _request: object, *, timeout: float) -> None:
            xpra_host.safe_url("https://github.com/x", releases.API_HOSTS)

    api = releases.GitHubApi(opener=Redirecting())  # type: ignore[arg-type]
    with pytest.raises(releases.ReleaseError, match="allowed HTTPS hosts"):
        api.releases()


@pytest.mark.parametrize(
    ("result", "message"),
    (
        (b"{", "invalid JSON"),
        (b"{}", "not a list"),
        (b"[1]", "not an object"),
        (
            urllib.error.HTTPError("https://x", 403, "x", Message(), None),
            "request limit",
        ),
        (OSError(101, "Network is unreachable"), "Network is unreachable"),
    ),
)
def test_api_failures_name_their_reason(
    result: bytes | Exception, message: str
) -> None:
    api = releases.GitHubApi(opener=Opener(result))  # type: ignore[arg-type]
    with pytest.raises(releases.ReleaseError, match=message):
        api.releases()
