from __future__ import annotations

from pathlib import Path

import pytest

from tools import install_xpra_release as installer
from tools import prepare_xpra_images as images
from tools import xpra_test_release as pin


def test_pin_ignores_comments_and_blank_lines(tmp_path: Path) -> None:
    path = tmp_path / "XPRA_TEST_RELEASE"
    path.write_text("# comment\n\n  7.0-r1-1  \n# trailing\n", encoding="utf-8")

    assert pin.pinned_release_name(path) == "7.0-r1-1"


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("# only a comment\n", "exactly one"),
        ("7.0-r1-1\n8.0-r2-1\n", "exactly one"),
        ("../x\n", "release selector"),
    ],
)
def test_pin_fails_closed(tmp_path: Path, content: str, message: str) -> None:
    path = tmp_path / "XPRA_TEST_RELEASE"
    path.write_text(content, encoding="utf-8")

    with pytest.raises(installer.ReleaseError, match=message):
        pin.pinned_release_name(path)


def test_missing_pin_fails_closed(tmp_path: Path) -> None:
    with pytest.raises(installer.ReleaseError, match="cannot read"):
        pin.pinned_release_name(tmp_path / "XPRA_TEST_RELEASE")


def test_image_preparation_resolves_the_pinned_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str | None] = []

    class Api:
        def __init__(self, token: str | None = None) -> None:
            self.token = token

        def releases(self) -> tuple[object, ...]:
            return ({"id": 7},)

    class Release:
        release_id = 7

    def resolve(api: object, *, release_name: str | None = None) -> Release:
        calls.append(release_name)
        return Release()

    monkeypatch.setattr(installer, "GitHubApi", Api)
    monkeypatch.setattr(installer, "resolve_latest_release", resolve)

    _api, release, raw = images.resolve_release("7.0-r1-1")

    assert calls == ["7.0-r1-1"]
    assert release.release_id == 7
    assert raw == {"id": 7}


def published(version: str, day: int, **changes: object) -> dict[str, object]:
    return {
        "tag_name": f"{installer.TAG_PREFIX}{version}",
        "published_at": f"2026-01-{day:02}T00:00:00Z",
        "draft": False,
        "prerelease": False,
        "body": f"notes\n{installer.MARKER_PREFIX}",
        **changes,
    }


class Releases(installer.GitHubApi):
    def __init__(self, *values: dict[str, object]) -> None:
        self.values = values

    def releases(self) -> tuple[object, ...]:
        return self.values


def test_only_newer_standalone_releases_count_against_the_pin() -> None:
    values = (
        published("1", 1),
        published("2", 2),
        published("3", 3),
        published("4", 4, draft=True),
        published("5", 5, prerelease=True),
        published("6", 6, body=None),
    )

    assert pin.newer_releases(values, "2") == 1
    assert pin.newer_releases(values, f"{installer.TAG_PREFIX}1") == 2


def test_the_pin_check_fails_before_the_fork_deletes_the_release() -> None:
    values = [published(str(day), day) for day in range(1, 7)]

    assert "newer releases: 4" in pin.check_retention(Releases(*values), "2")
    with pytest.raises(installer.ReleaseError, match="move the pin"):
        pin.check_retention(Releases(*values), "1")
    with pytest.raises(installer.ReleaseError, match="no longer exists"):
        pin.check_retention(Releases(*values), "0")
