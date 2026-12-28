#!/usr/bin/env python3

# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Install the one validated Xpra release build supplied in an image context.

The image keeps the executable outside every home directory; an account gets
its own copy at the place where Elsewindow expects it.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

INSTALLER = Path("/usr/local/libexec/install_xpra_release.py")
RELEASE = Path("/tmp/xpra-release")
EXECUTABLE = Path("/usr/local/share/elsewindow/xpra")
INSTALLED_DESCRIPTOR = Path("/usr/share/elsewindow/xpra-release.json")


def load_installer() -> ModuleType:
    spec = importlib.util.spec_from_file_location("xpra_release_installer", INSTALLER)
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load the Xpra release installer")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def main() -> int:
    installer = load_installer()
    try:
        target = installer.detect_system()
        raw: Any = json.loads((RELEASE / "release.json").read_text(encoding="utf-8"))
        parsed = installer.parse_release(raw)
        if parsed is None:
            raise installer.ReleaseError("image release descriptor is not canonical")
        release, _published = parsed
        source = installer.validate_build(
            RELEASE,
            release=release,
            distro=target.distro,
            architecture=target.architecture,
        )
        if installer.list_xpra_packages():
            raise installer.ReleaseError("base image contains Xpra packages")
        installer.refresh_apt_metadata()
        installer.install_runtime_packages(target.architecture)
        EXECUTABLE.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        shutil.copyfile(source, EXECUTABLE)
        EXECUTABLE.chmod(0o755)
        asset = release.executable(target.distro, target.architecture)
        result = {
            "asset": {
                "id": asset.asset_id,
                "name": asset.name,
                "sha256": asset.sha256,
                "size": asset.size,
            },
            "distro": target.distro,
            "release": release.descriptor(),
            "schema": 2,
        }
        INSTALLED_DESCRIPTOR.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        INSTALLED_DESCRIPTOR.write_text(
            installer.canonical_json(result), encoding="utf-8"
        )
        INSTALLED_DESCRIPTOR.chmod(0o644)
    except (
        OSError,
        UnicodeError,
        json.JSONDecodeError,
        installer.ReleaseError,
    ) as error:
        print(f"xpra image install: {error}", file=sys.stderr)
        return 2
    finally:
        shutil.rmtree(RELEASE, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
