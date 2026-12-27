from __future__ import annotations

from typing import Any

import pytest

from tests import xpra_installer_acceptance as acceptance
from tests.test_xpra_release import parsed_release
from tools import install_xpra_release as installer


def test_acceptance_streams_the_installer_with_the_exact_release() -> None:
    command = acceptance.interactive_installer_command("guest", "7.0-r1-1")
    assert command[-1].endswith("/usr/bin/python3 - --release 7.0-r1-1")
    with pytest.raises(installer.ReleaseError):
        acceptance.interactive_installer_command("guest", "../x")


def test_acceptance_binds_the_result_to_the_release_and_account() -> None:
    release = parsed_release()
    asset = release.executable("debian-13")
    result: dict[str, Any] = {
        "asset_id": asset.asset_id,
        "asset_name": asset.name,
        "asset_sha256": asset.sha256,
        "commit": release.commit,
        "distro": "debian-13",
        "executable": acceptance.EXECUTABLE,
        "purged_packages": [],
        "release_id": release.release_id,
        "tag": release.tag,
        "version": release.version,
    }
    acceptance.expected_result(result, release, "debian-13")
    for name in result:
        with pytest.raises(acceptance.AcceptanceError, match="differs"):
            acceptance.expected_result(result | {name: "other"}, release, "debian-13")
    migrated = result | {"purged_packages": ["xpra"]}
    acceptance.expected_result(migrated, release, "debian-13", ("xpra",))
