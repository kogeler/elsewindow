# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Start-up of the Python inside the standalone executable.

The launcher unpacks each release once into its own cache directory, named by
the release's digest. Every running process holds a shared kernel lock on its
release, so a start can remove the releases that nothing has used for a while.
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
# Only Elsewindow's releases have this entry: SCIE_BASE may name one cache for
# several products.
PAYLOAD = "elsewindow.tar.gz"
# Between the launcher's look at a release and the lock of its process nothing
# protects it, so only a release without any recent start is removed.
UNUSED_SECONDS = 7 * 24 * 3600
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
    os.utime(_lock(directory, fcntl.LOCK_SH))


def recently_used(directory: Path) -> bool:
    """Whether the release was unpacked or started lately."""
    times = [directory.lstat().st_mtime]
    try:
        times.append((directory / LOCK).lstat().st_mtime)
    except FileNotFoundError:
        pass
    return time.time() - max(times) < UNUSED_SECONDS


def discard(directory: Path) -> None:
    """Remove one unpacked release unless it is recent or a process holds it."""
    if recently_used(directory):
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
        elif (
            RELEASE.fullmatch(entry.name)
            and entry != current
            and (entry / PAYLOAD).is_dir()
        ):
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
