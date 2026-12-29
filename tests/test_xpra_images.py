from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

from elsewindow import xpra_release
from tests.test_xpra_release import release_value
from tools import prepare_xpra_images as images


def test_image_input_binds_role_files_and_executable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(images, "ROOT", tmp_path)
    source = tmp_path / "input"
    source.write_text("first", encoding="utf-8")
    asset = xpra_release.parse_release(release_value()).executable("debian-13", "arm64")
    spec = images.ImageSpec("client", "client", "debian-13", "x", source, (source,))

    first = images.image_input_digest(spec, asset)
    assert first == images.image_input_digest(spec, asset)
    others = [
        images.image_input_digest(spec, dataclasses.replace(asset, sha256="c" * 64)),
        images.image_input_digest(dataclasses.replace(spec, role="server"), asset),
    ]
    source.write_text("second", encoding="utf-8")
    others.append(images.image_input_digest(spec, asset))
    assert len({first, *others}) == 4


@pytest.mark.parametrize("value", ("", "a" * 63, "A" * 64, "z" * 64))
def test_image_id_must_be_exact_lowercase_hex(value: str) -> None:
    with pytest.raises(images.ImageError, match="invalid image ID"):
        images.require_image_id(value)


def test_private_descriptor_is_atomic_and_role_addressable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    descriptor = tmp_path / ".artifacts/xpra-images/current.json"
    monkeypatch.setattr(images, "DESCRIPTOR", descriptor)
    value = {
        "images": {
            "target": {"image_id": "a" * 64},
            "client": {"image_id": "b" * 64},
        },
        "version": "8.0-r1-1",
    }

    images.publish(value)

    assert descriptor.stat().st_mode & 0o777 == 0o600
    assert images.read_image("target") == "a" * 64
    assert images.read_image("client") == "b" * 64
    assert not (descriptor.parent / ".current.json.new").exists()
