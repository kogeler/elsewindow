# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Start-up of the Python inside the standalone executable.

The launcher unpacks each release once into its own cache directory, named by
the release's digest. Every running process holds a shared kernel lock on its
release, so a start can remove the releases that nothing uses any more.
"""

from __future__ import annotations

import fcntl
import os
import re
import shutil
import sys
import time
from pathlib import Path

RELEASE = re.compile(r"[0-9a-f]{64}")
DISCARDED = re.compile(r"\.discarded-[0-9a-f]{64}-[0-9]+")
LOCK = "in-use.lock"
# Another release may have been unpacked just now, before its process locks it.
UNPACK_SECONDS = 60
LAUNCHER_VARIABLES = ("SCIE", "SCIE_ARGV0", "SCIE_BOOT")


def _lock(directory: Path, mode: int) -> int:
    descriptor = os.open(
        directory / LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600
    )
    try:
        fcntl.flock(descriptor, mode | fcntl.LOCK_NB)
    except OSError:
        os.close(descriptor)
        raise
    return descriptor


def hold(directory: Path) -> None:
    """Keep this release for the life of the process; its children do not hold it."""
    _lock(directory, fcntl.LOCK_SH)


def discard(directory: Path) -> None:
    """Remove one unpacked release unless it is new or a process holds it."""
    if time.time() - directory.lstat().st_mtime < UNPACK_SECONDS:
        return
    descriptor = _lock(directory, fcntl.LOCK_EX)
    try:
        # A rename first: nothing can start from a half-removed release.
        doomed = directory.with_name(f".discarded-{directory.name}-{os.getpid()}")
        directory.rename(doomed)
    finally:
        os.close(descriptor)
    shutil.rmtree(doomed, ignore_errors=True)


def discard_unused(current: Path) -> None:
    for entry in current.parent.iterdir():
        if DISCARDED.fullmatch(entry.name):
            shutil.rmtree(entry, ignore_errors=True)
        elif RELEASE.fullmatch(entry.name) and entry != current:
            try:
                discard(entry)
            except OSError:
                continue  # in use; a later start tries again


def start() -> None:
    launched = "SCIE" in os.environ
    # These describe this executable only: ssh, Xpra and every other child must
    # not inherit them.
    for variable in LAUNCHER_VARIABLES:
        os.environ.pop(variable, None)
    # <cache>/<release>/elsewindow.tar.gz/python/bin/python3.14
    parents = Path(sys.executable).resolve().parents
    if len(parents) < 4 or RELEASE.fullmatch(parents[3].name) is None:
        return
    try:
        hold(parents[3])
        if launched:
            discard_unused(parents[3])
    except OSError:
        pass  # a read-only cache works without the lock


start()
