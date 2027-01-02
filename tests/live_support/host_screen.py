# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""A private Xvfb whose pixels and pointer need nothing but the standard library."""

from __future__ import annotations

import ctypes
import mmap
import os
import struct
import subprocess
import tempfile
import time
from collections import Counter
from pathlib import Path
from types import TracebackType
from typing import Self

from .process import LiveFailure

WIDTH = 1024
HEIGHT = 768
XWD_HEADER = struct.Struct(">25I")
XWD_COLOUR_BYTES = 12


class HostScreen:
    """Run one X display and read its frame buffer from the file Xvfb maps."""

    def __init__(self) -> None:
        self._directory = tempfile.TemporaryDirectory(prefix="elsewindow-screen-")
        read, write = os.pipe()
        try:
            self._process = subprocess.Popen(
                (
                    "Xvfb",
                    "-displayfd",
                    str(write),
                    "-screen",
                    "0",
                    f"{WIDTH}x{HEIGHT}x24",
                    "-nolisten",
                    "tcp",
                    "-fbdir",
                    self._directory.name,
                ),
                pass_fds=(write,),
                stderr=subprocess.DEVNULL,
            )
        finally:
            os.close(write)
        with os.fdopen(read, "rb") as stream:
            number = stream.readline().strip()
        if not number:
            raise LiveFailure("Xvfb did not start")
        self.display = f":{number.decode()}"
        with (Path(self._directory.name) / "Xvfb_screen0").open("rb") as stream:
            self._pixels = mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ)
        header = XWD_HEADER.unpack_from(self._pixels)
        self._offset = header[0] + header[19] * XWD_COLOUR_BYTES
        self._stride = header[12]

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        _type: type[BaseException] | None,
        _error: BaseException | None,
        _trace: TracebackType | None,
    ) -> None:
        self._pixels.close()
        self._process.terminate()
        self._process.wait()
        self._directory.cleanup()

    def colour(self, x: int, y: int) -> tuple[int, int, int]:
        at = self._offset + y * self._stride + x * 4
        blue, green, red = self._pixels[at : at + 3]
        return red, green, blue

    def find(self, colour: tuple[int, int, int]) -> tuple[int, int] | None:
        """Return the middle of the area that has exactly this colour."""
        found = [
            (x, y)
            for y in range(0, HEIGHT, 16)
            for x in range(0, WIDTH, 16)
            if self.colour(x, y) == colour
        ]
        return found[len(found) // 2] if len(found) >= 16 else None

    def colours(self) -> dict[tuple[int, int, int], int]:
        """Return the most frequent colours of the screen with their frequency."""
        found = Counter(
            self.colour(x, y) for y in range(0, HEIGHT, 8) for x in range(0, WIDTH, 8)
        )
        return dict(found.most_common(6))

    def click(self, x: int, y: int) -> None:
        x11 = ctypes.CDLL("libX11.so.6")
        xtst = ctypes.CDLL("libXtst.so.6")
        x11.XOpenDisplay.restype = ctypes.c_void_p
        display = ctypes.c_void_p(x11.XOpenDisplay(self.display.encode()))
        if not display:
            raise LiveFailure("cannot open the private display")
        try:
            xtst.XTestFakeMotionEvent(display, -1, x, y, ctypes.c_ulong(0))
            x11.XSync(display, 0)
            time.sleep(0.2)
            for pressed in (1, 0):
                xtst.XTestFakeButtonEvent(display, 1, pressed, ctypes.c_ulong(0))
                x11.XSync(display, 0)
                time.sleep(0.1)
        finally:
            x11.XCloseDisplay(display)
