# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""The stalled client of the container gate does not depend on the host's speed."""

from __future__ import annotations

import signal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests import container_acceptance as gate

CLIENT = 4242


@pytest.mark.parametrize("first", [gate.COLOUR, gate.OTHER])
@pytest.mark.parametrize("stall", [True, False])
@pytest.mark.parametrize("delay", [0.0, 30.0])
def test_the_last_picture_comes_while_the_client_is_stopped(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    first: tuple[int, int, int],
    stall: bool,
    delay: float,
) -> None:
    now = 0.0
    events: list[str] = []

    def sleep(seconds: float) -> None:
        nonlocal now
        now += seconds

    def root(script: str, *, check: bool = True) -> str:
        if script.startswith("touch "):
            events.append("last picture")
        return "300" if "last picture" in events and script.startswith("cat ") else ""

    def find(colour: tuple[int, int, int]) -> tuple[int, int] | None:
        return (512, 384) if now >= delay and colour == first else None

    def background(log: Path, *_application: str, **_options: Any) -> SimpleNamespace:
        log.write_text(gate.SHARED, encoding="utf-8")
        return SimpleNamespace(poll=lambda: 0 if "killed" in events else None)

    monkeypatch.setattr(gate.time, "sleep", sleep)
    monkeypatch.setattr(gate.time, "monotonic", lambda: now)
    monkeypatch.setattr(
        gate.os, "kill", lambda _pid, number: events.append(signal.Signals(number).name)
    )
    monkeypatch.setattr(gate, "kill", lambda _process: events.append("killed"))
    box = SimpleNamespace(runtime=gate.DOCKER, system="debian-13", root=root)
    screen = SimpleNamespace(
        display=":1", find=find, colours=lambda: {gate.FINAL: 12288}
    )
    acceptance = gate.Acceptance(box, tmp_path / "elsewindow", screen, tmp_path)
    monkeypatch.setattr(acceptance, "background", background)
    monkeypatch.setattr(acceptance, "xpra_client", lambda _process: [CLIENT])
    monkeypatch.setattr(acceptance, "nothing_left", lambda: None)

    assert acceptance.large_window(tmp_path / "log", stall=stall, shared=True)

    seen = events[: events.index("killed")]
    assert seen == (
        ["SIGSTOP", "last picture", "SIGCONT"] if stall else ["last picture"]
    )
