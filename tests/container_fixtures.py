# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Stand-ins for the three container runtimes, and the containers in them."""

from __future__ import annotations

import json
import os
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from elsewindow.container import (
    DOCKER,
    ENTERED,
    GREETING,
    LXC,
    NO_ACCOUNT,
    PODMAN,
    ROOT_ACCOUNT,
)

RUNTIMES = (PODMAN, DOCKER, LXC)
STAND_IN = Path(__file__).with_name("container_stand_in.py")


class Runtimes:
    """What the stand-ins hold, and how they were called."""

    def __init__(self, home: Path) -> None:
        self.home = home
        self.programs = home / "programs"

    def calls(self) -> list[str]:
        return (self.home / "calls").read_text(encoding="utf-8").splitlines()

    def mark(self, name: str, text: str = "") -> None:
        """Let the stand-ins behave in a special way."""
        (self.home / "marks" / name).write_text(text)

    def unmark(self, name: str) -> None:
        (self.home / "marks" / name).unlink()

    def _path(self, runtime: str, name: str) -> Path:
        return self.home / "boxes" / f"{runtime}-{name}.json"

    def put(self, runtime: str, name: str, **fields: Any) -> None:
        entry = {
            "name": name,
            "id": os.urandom(32).hex(),
            "status": "running",
            "started": "0",
            "temporary": False,
            "marks": {},
            "user": "1000:1000",
            "options": [],
            "entry": ["sleep"],
            "mounts": [],
        } | fields
        self._path(runtime, name).write_text(json.dumps(entry))

    def get(self, runtime: str, name: str) -> dict[str, Any] | None:
        try:
            return dict(json.loads(self._path(runtime, name).read_text()))
        except FileNotFoundError:
            return None

    def names(self, runtime: str) -> list[str]:
        return [
            path.stem.removeprefix(f"{runtime}-")
            for path in (self.home / "boxes").glob(f"{runtime}-*.json")
        ]


def install_runtimes(home: Path, monkeypatch: pytest.MonkeyPatch) -> Runtimes:
    """Put the stand-ins on PATH, with one running container ``box`` in each."""
    runtimes = Runtimes(home)
    for name in ("programs", "boxes", "marks"):
        (home / name).mkdir()
    (home / "runtime").mkdir(mode=0o700)
    (home / "calls").touch()
    # Like a snap, one program behind links, which finds its task by its name.
    program = home / "snap"
    program.write_text(
        f"#!{sys.executable} -IS\n{STAND_IN.read_text(encoding='utf-8')}",
        encoding="utf-8",
    )
    program.chmod(0o755)
    for runtime in RUNTIMES:
        (runtimes.programs / runtime).symlink_to(program)
        runtimes.put(runtime, "box")
    for name, value in {
        "PATH": f"{runtimes.programs}:{os.environ['PATH']}",
        "XDG_RUNTIME_DIR": str(home / "runtime"),
        # Of programs that a test kills.
        "TMPDIR": str(home),
        "FAKE_LOG": str(home / "calls"),
        "FAKE_HOME": str(home),
        "FAKE_KEEPER": json.dumps([ENTERED, GREETING, NO_ACCOUNT, ROOT_ACCOUNT]),
        "FAKE_GREETING": (
            f"{GREETING} yes debian-13 app:x:1000:1001:An App:{home}:/bin/bash"
        ),
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    return runtimes


def eventually(condition: Callable[[], bool], seconds: float = 15) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.02)
