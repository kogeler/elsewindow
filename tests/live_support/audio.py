# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Private sound servers of the live client, and exact playback from the target."""

from __future__ import annotations

import asyncio
import json
import os
import random
import shlex
import signal
import tempfile
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from typing import Protocol, Self

RATE = 44100
SAMPLE = ("--raw", "--format=s24le", f"--rate={RATE}", "--channels=2")
FRAME_BYTES = 6
PLAY_SECONDS = 2
# A monitor misses the first moments of any new stream, also of a local one, because
# the null sink rewinds what it has rendered ahead. Silence takes that place.
LEAD_IN = bytes(RATE * FRAME_BYTES)
START_TIMEOUT = 20.0
PLAY_TIMEOUT = 40.0
RECORD_TIMEOUT = 8.0
# Every one of these connections once had a small chance of "Access denied".
CONNECTIONS = 400
PARALLEL = 16
SINK = "elsewindow-live"

PIPEWIRE_FORMAT = """\
context.properties = {{
    default.clock.rate = {rate}
    default.clock.allowed-rates = [ {rate} ]
}}
"""


class Remote(Protocol):
    """Whatever runs a program beside the application: a session or a test."""

    async def _run_mux(
        self, remote_program: str, timeout: float = ..., data: bytes | None = ...
    ) -> tuple[int, bytes, bytes]: ...


def recorded_sound() -> bytes:
    """Return repeatable noise of 24 bits, below full scale and never silent."""
    source = random.Random(20261230)
    samples = (
        source.choice((-1, 1)) * source.randrange(1, 1 << 22)
        for _ in range(RATE * PLAY_SECONDS * 2)
    )
    return b"".join(value.to_bytes(3, "little", signed=True) for value in samples)


class SoundServer:
    """One disposable server with a null sink, and a recorder of what it plays."""

    def __init__(self, kind: str) -> None:
        self.kind = kind
        self._directory = tempfile.TemporaryDirectory(prefix="ew-sound-")
        self.root = Path(self._directory.name)
        self.processes: list[asyncio.subprocess.Process] = []
        self.socket = self.root / "pulse" / "native"
        self.environment = {
            "PATH": os.environ["PATH"],
            "HOME": str(self.root),
            "LANG": "C.UTF-8",
            "XDG_RUNTIME_DIR": str(self.root),
            "XDG_CONFIG_HOME": str(self.root / "config"),
            "PULSE_SERVER": f"unix:{self.socket}",
        }

    async def _spawn(self, *command: str) -> None:
        with (self.root / f"{Path(command[0]).name}.log").open("wb") as log:
            self.processes.append(
                await asyncio.create_subprocess_exec(
                    *command,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=log,
                    stderr=log,
                    env=self.environment,
                    start_new_session=True,
                )
            )

    async def _tool(self, *command: str) -> tuple[int, str]:
        process = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=self.environment,
        )
        output, _none = await asyncio.wait_for(process.communicate(), 10)
        return process.returncode or 0, output.decode(errors="replace")

    async def __aenter__(self) -> Self:
        try:
            await self._start()
        except BaseException:
            await self.__aexit__()
            raise
        return self

    async def _start(self) -> None:
        self.socket.parent.mkdir(mode=0o700)
        if self.kind == "pulseaudio":
            await self._spawn(
                "pulseaudio",
                "-n",
                "--daemonize=no",
                "--exit-idle-time=-1",
                "--use-pid-file=no",
                "--load=module-native-protocol-unix",
            )
        else:
            for name in ("pipewire", "pipewire-pulse"):
                place = self.root / "config/pipewire" / f"{name}.conf.d"
                place.mkdir(parents=True)
                (place / "rate.conf").write_text(PIPEWIRE_FORMAT.format(rate=RATE))
            await self._spawn("pipewire")
            await self._ready(self.root / "pipewire-0")
            await self._spawn("wireplumber")
            await self._spawn("pipewire-pulse")
        await self._ready(self.socket)
        deadline = asyncio.get_running_loop().time() + START_TIMEOUT
        while True:
            status, output = await self._tool(
                "pactl",
                "load-module",
                "module-null-sink",
                f"sink_name={SINK}",
                "format=s24le",
                f"rate={RATE}",
                "channels=2",
            )
            if status == 0:
                break
            if asyncio.get_running_loop().time() > deadline:
                raise RuntimeError(f"no null sink: {output}\n{self.logs()}")
            await asyncio.sleep(0.2)
        status, output = await self._tool("pactl", "set-default-sink", SINK)
        if status:
            raise RuntimeError(f"no default sink: {output}\n{self.logs()}")

    async def _ready(self, path: Path) -> None:
        deadline = asyncio.get_running_loop().time() + START_TIMEOUT
        while not path.is_socket():
            if asyncio.get_running_loop().time() > deadline:
                raise RuntimeError(f"{self.kind} did not start:\n{self.logs()}")
            await asyncio.sleep(0.1)

    def logs(self) -> str:
        return "\n".join(
            f"{path.name}: {path.read_text(errors='replace')[-2000:]}"
            for path in sorted(self.root.glob("*.log"))
        )

    async def record(self, path: Path) -> asyncio.subprocess.Process:
        with path.open("wb") as stream:
            return await asyncio.create_subprocess_exec(
                "pacat",
                "--record",
                f"--device={SINK}.monitor",
                "--latency-msec=50",
                *SAMPLE,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=stream,
                env=self.environment,
            )

    async def __aexit__(self, *_error: object) -> None:
        for process in reversed(self.processes):
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGTERM)
                try:
                    await asyncio.wait_for(process.wait(), 5)
                except TimeoutError:
                    os.killpg(process.pid, signal.SIGKILL)
                    await process.wait()
        self._directory.cleanup()


async def application_sound(session: Remote, marker: str) -> dict[str, str]:
    """Read the sound variables of the running application itself."""
    program = (
        "import json,sys;pid=open(sys.argv[1]).read().split()[0];"
        "e=dict(x.split('=',1) for x in "
        "open(f'/proc/{pid}/environ').read().split('\\0') if '=' in x);"
        "print(json.dumps({k:v for k,v in e.items() if k.startswith('PULSE_')}))"
    )
    status, output, _errors = await session._run_mux(
        shlex.join(("python3", "-c", program, marker))
    )
    if status:
        raise RuntimeError("cannot read the application's sound variables")
    value = json.loads(output)
    assert isinstance(value, dict)
    return value


async def verify_connections(session: Remote, sound: Mapping[str, str]) -> None:
    """Every connection must be let in, however fast its first message arrives."""
    count = (
        f"seq {CONNECTIONS} | xargs -P {PARALLEL} -I_ sh -c "
        "'pactl info >/dev/null 2>&1 && echo ok || echo failed' | sort | uniq -c"
    )
    status, output, _errors = await session._run_mux(
        shlex.join(("env", *(f"{k}={v}" for k, v in sound.items()), "sh", "-c", count)),
        PLAY_TIMEOUT,
    )
    if status or output.split() != [str(CONNECTIONS).encode(), b"ok"]:
        raise RuntimeError(f"some sound connections failed: {output!r}")


async def verify_playback(
    session: Remote, server: SoundServer, sound: Mapping[str, str]
) -> None:
    """Play from the target and find exactly the same bytes in the local sink."""
    pcm = recorded_sound()
    path = server.root / "recorded"
    recorder = await server.record(path)
    try:
        deadline = asyncio.get_running_loop().time() + START_TIMEOUT
        while path.stat().st_size == 0:
            if asyncio.get_running_loop().time() > deadline:
                raise RuntimeError(f"nothing is recorded:\n{server.logs()}")
            await asyncio.sleep(0.05)
        status, output, errors = await session._run_mux(
            shlex.join(
                (
                    "env",
                    *(f"{name}={value}" for name, value in sound.items()),
                    "pacat",
                    "--playback",
                    *SAMPLE,
                )
            ),
            PLAY_TIMEOUT,
            LEAD_IN + pcm,
        )
        if status:
            raise RuntimeError(f"playback failed: {output!r} {errors[-1000:]!r}")
        # The sink still plays what it buffered after the player has gone.
        deadline = asyncio.get_running_loop().time() + RECORD_TIMEOUT
        while (
            pcm not in path.read_bytes()
            and asyncio.get_running_loop().time() < deadline
        ):
            await asyncio.sleep(0.2)
    finally:
        if recorder.returncode is None:
            recorder.terminate()
        await recorder.wait()
    recorded = path.read_bytes()
    path.unlink()
    if pcm not in recorded:
        raise RuntimeError(
            f"{server.kind} did not play the exact bytes: {difference(pcm, recorded)}"
        )


def difference(pcm: bytes, recorded: bytes) -> str:
    """Name the first gap, its length, and where the sound goes on."""
    start = recorded.find(pcm[: 64 * FRAME_BYTES])
    if start < 0:
        return f"the beginning is missing in {len(recorded)} recorded bytes"
    same = next(
        (
            index
            for index, (sent, heard) in enumerate(
                zip(pcm, recorded[start:], strict=False)
            )
            if sent != heard
        ),
        min(len(pcm), len(recorded) - start),
    )
    after = recorded[start + same :]
    silence = len(after) - len(after.lstrip(b"\0"))
    resumed = pcm.find(after[silence:][: 64 * FRAME_BYTES]) if silence else -1
    return (
        f"equal for {same} of {len(pcm)} bytes, then {silence} bytes of silence, "
        f"going on at byte {resumed}"
    )
