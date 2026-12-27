# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Exercise the cache clean-up inside the standalone's own Python."""

from __future__ import annotations

import fcntl
import importlib.util
import os
import time
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import pytest

SOURCE = Path(__file__).resolve().parents[1] / "tools/standalone/sitecustomize.py"
CURRENT, OTHER = "a" * 64, "b" * 64


@pytest.fixture
def startup() -> Iterator[ModuleType]:
    spec = importlib.util.spec_from_file_location("standalone_startup", SOURCE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    yield module


def _release(cache: Path, name: str, payload: str, *, days: float) -> Path:
    release = cache / name
    (release / payload).mkdir(parents=True)
    used = time.time() - days * 24 * 3600
    os.utime(release, (used, used))
    return release


def test_a_long_unused_release_is_removed(startup: ModuleType, tmp_path: Path) -> None:
    current = _release(tmp_path, CURRENT, startup.PAYLOAD, days=0)
    _release(tmp_path, OTHER, startup.PAYLOAD, days=30)
    leftover = tmp_path / f".discarded-{OTHER}-1"
    leftover.mkdir()
    startup.discard_unused(current)
    assert [path.name for path in tmp_path.iterdir()] == [CURRENT]


def test_recent_running_and_foreign_entries_stay(
    startup: ModuleType, tmp_path: Path
) -> None:
    current = _release(tmp_path, CURRENT, startup.PAYLOAD, days=30)
    unpacked = _release(tmp_path, "c" * 64, startup.PAYLOAD, days=1)
    # Another product may use the same SCIE_BASE.
    foreign = _release(tmp_path, "d" * 64, "xpra.tar.gz", days=30)
    unrelated = _release(tmp_path, "notes", startup.PAYLOAD, days=30)
    running = _release(tmp_path, OTHER, startup.PAYLOAD, days=30)
    lock = os.open(running / startup.LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_SH)
        old = time.time() - 30 * 24 * 3600
        os.utime(lock, (old, old))
        os.utime(running, (old, old))
        startup.discard_unused(current)
        assert all(
            path.is_dir() for path in (current, unpacked, foreign, unrelated, running)
        )
    finally:
        os.close(lock)
    startup.discard_unused(current)
    assert not running.exists()


def test_a_start_keeps_an_old_release(startup: ModuleType, tmp_path: Path) -> None:
    current = _release(tmp_path, CURRENT, startup.PAYLOAD, days=0)
    started = _release(tmp_path, OTHER, startup.PAYLOAD, days=30)
    startup.hold(started)
    old = time.time() - 30 * 24 * 3600
    os.utime(started, (old, old))
    assert startup.recently_used(started)
    startup.discard_unused(current)
    assert started.is_dir()
