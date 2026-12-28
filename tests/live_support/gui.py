# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Observe real GUI defaults using public X11 and freedesktop interfaces."""

from __future__ import annotations

import asyncio
import ctypes
import hashlib
import json
import shlex
from pathlib import Path

from elsewindow.journal import XPRA_LOCATION
from elsewindow.session import (
    XpraSession,
    build_xpra_command_argv,
    owned_xpra_program,
)

from .xpra_target import OWNED_TITLE


class CursorImage(ctypes.Structure):
    _fields_ = [
        ("x", ctypes.c_short),
        ("y", ctypes.c_short),
        ("width", ctypes.c_ushort),
        ("height", ctypes.c_ushort),
        ("xhot", ctypes.c_ushort),
        ("yhot", ctypes.c_ushort),
        ("serial", ctypes.c_ulong),
        ("pixels", ctypes.POINTER(ctypes.c_ulong)),
        ("atom", ctypes.c_ulong),
        ("name", ctypes.c_char_p),
    ]


def cursor_pixels() -> tuple[int, int, int, int, str]:
    """Read the actual displayed cursor through XFixes, not Xpra internals."""
    x11 = ctypes.CDLL("libX11.so.6")
    x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x11.XOpenDisplay.restype = ctypes.c_void_p
    x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
    x11.XFree.argtypes = [ctypes.c_void_p]
    fixes = ctypes.CDLL("libXfixes.so.3")
    fixes.XFixesGetCursorImage.argtypes = [ctypes.c_void_p]
    fixes.XFixesGetCursorImage.restype = ctypes.POINTER(CursorImage)
    display = x11.XOpenDisplay(None)
    if not display:
        raise RuntimeError("cannot inspect the live client's X11 cursor")
    image = None
    try:
        image = fixes.XFixesGetCursorImage(display)
        if (
            not image
            or not 0 < image.contents.width * image.contents.height <= 1024 * 1024
        ):
            raise RuntimeError("the displayed cursor has invalid dimensions")
        value = image.contents
        pixels = b"".join(
            (value.pixels[index] & 0xFFFFFFFF).to_bytes(4, "little")
            for index in range(value.width * value.height)
        )
        return (
            value.width,
            value.height,
            value.xhot,
            value.yhot,
            hashlib.sha256(pixels).hexdigest(),
        )
    finally:
        if image:
            x11.XFree(image)
        x11.XCloseDisplay(display)


async def application_state(session: XpraSession, marker: str) -> dict:
    status, output, _stderr = await session._run_mux(
        shlex.join(("cat", marker + ".gui"))
    )
    if status or len(output) > 16384:
        raise RuntimeError("the live GUI observation is unavailable")
    value = json.loads(output)
    if not isinstance(value, dict):
        raise TypeError("the live GUI observation is invalid")
    return value


async def focus_dialog(session: XpraSession, marker: str) -> bool:
    """Wait for remote GTK focus, not just the local window's mapping."""
    status, output, _stderr = await session._run_local(
        [
            "xdotool",
            "search",
            "--onlyvisible",
            "--name",
            "^" + OWNED_TITLE + " Dialog$",
        ],
        5,
    )
    if status or len(output.split()) != 1:
        return False
    status, _stdout, _stderr = await session._run_local(
        ["xdotool", "windowfocus", "--sync", output.strip().decode()], 5
    )
    if status:
        raise RuntimeError("the public dialog focus request failed")
    state = await application_state(session, marker)
    return state.get("dialog") is True and state.get("dialog_active") is True


async def transport_backlog(session: XpraSession) -> str:
    """Summarize the transport's public send state for a failure message."""
    argv = build_xpra_command_argv(
        "server", "info", XPRA_LOCATION, display=session._remote_display
    )
    _status, output, _stderr = await session._run_mux(owned_xpra_program(argv))
    names = ("pending", "rtt", "congestion-window", "in-flight", "bitrate", "loss")
    return "; ".join(
        line
        for line in output.decode(errors="replace").splitlines()
        if ".connection." in line and any(name in line for name in names)
    )[:1500]


async def verify_gui_defaults(
    session: XpraSession, marker: str, notifications: Path
) -> dict:
    """Exercise ordinary GUI behaviour, including new dialog windows."""

    async def command(*argv: str) -> bytes:
        status, output, _stderr = await session._run_local(list(argv), 5)
        if status:
            raise RuntimeError(f"the public GUI probe failed: {argv[0]}")
        return output

    async def wait(description: str, predicate) -> None:
        deadline = asyncio.get_running_loop().time() + 10
        while asyncio.get_running_loop().time() < deadline:
            if await predicate():
                return
            await asyncio.sleep(0.1)
        state = await application_state(session, marker)
        diagnostics = ""
        if "notification" in description:
            argv = build_xpra_command_argv(
                "server", "info", XPRA_LOCATION, display=session._remote_display
            )
            _status, output, _stderr = await session._run_mux(owned_xpra_program(argv))
            selected = [
                line
                for line in output.decode(errors="replace").splitlines()
                if "notification" in line and "dbus-id" not in line
            ]
            diagnostics = f"; public notification properties={selected!r}"
        raise RuntimeError(
            f"timed out verifying {description}; fixture state={json.dumps(state)}"
            + diagnostics[:2048]
        )

    async def settled_cursor() -> tuple[int, int, int, int, str]:
        """Return the cursor once it stays the same: its update can arrive late."""
        loop = asyncio.get_running_loop()
        current, since = cursor_pixels(), loop.time()
        deadline = since + 10
        while loop.time() - since < 1:
            if loop.time() > deadline:
                raise RuntimeError("the forwarded cursor never settled")
            await asyncio.sleep(0.1)
            if (observed := cursor_pixels()) != current:
                current, since = observed, loop.time()
        return current

    ids = (
        await command(
            "xdotool", "search", "--onlyvisible", "--name", "^" + OWNED_TITLE + "$"
        )
    ).split()
    if len(ids) != 1:
        raise RuntimeError(
            "the GUI probe requires exactly one owned application window"
        )
    window = ids[0].decode()
    state = await application_state(session, marker)
    if state.get("portal_error") or len(state["bus"].get("services", [])) != 3:
        raise RuntimeError(
            f"owned portal services are unavailable: {state.get('portal_error', 'missing process identities')}"
        )
    if state.get("portal_open_uri_denied") is not True:
        raise RuntimeError("the private bus did not reject OpenURI")

    async def point(name: str, *, click: bool = False) -> None:
        x, y = (await application_state(session, marker))["positions"][name]
        await command("xdotool", "mousemove", "--window", window, str(x), str(y))
        if click:
            await command("xdotool", "click", "1")

    await command("xdotool", "windowfocus", "--sync", window)
    await point("entry", click=True)
    await command("xdotool", "key", "--clearmodifiers", "ctrl+a")
    await command("xdotool", "type", "--clearmodifiers", "Elsewindow GUI")

    async def text_received() -> bool:
        return (await application_state(session, marker))["text"] == "Elsewindow GUI"

    await wait("remote text input and modifier release", text_received)
    # Capture an ordinary widget cursor, then the remote application's custom one.
    await point("notify")
    ordinary = await settled_cursor()
    await point("scroll")

    async def custom_cursor() -> bool:
        return cursor_pixels() != ordinary

    await wait("remote cursor pixels", custom_cursor)
    before = await application_state(session, marker)
    await command("xdotool", "click", "--repeat", "3", "5")
    await command("xdotool", "click", "--repeat", "3", "7")

    async def scrolled() -> bool:
        current = await application_state(session, marker)
        return (
            current["scroll_y"] > before["scroll_y"]
            and current["scroll_x"] > before["scroll_x"]
        )

    await wait("vertical and horizontal wheel forwarding", scrolled)
    notification_count = len(json.loads(notifications.read_bytes()))
    await point("notify", click=True)

    async def submitted() -> bool:
        current = await application_state(session, marker)
        if error := current.get("notification_error"):
            raise RuntimeError(f"the remote notification request failed: {error}")
        return current.get("notification") is True

    await wait("the application's notification request", submitted)

    async def notified() -> bool:
        records = json.loads(notifications.read_bytes())[notification_count:]
        return any(
            record["summary"] == OWNED_TITLE + " Notification"
            and record["body"] == "Remote notification reached the local desktop"
            for record in records
        )

    await wait("a remote notification on the local desktop bus", notified)
    await point("portal_notify", click=True)

    async def portal_notified() -> bool:
        current = await application_state(session, marker)
        if current.get("portal_error"):
            raise RuntimeError(current["portal_error"])
        return any(
            record["summary"] == OWNED_TITLE + " Portal Notification"
            and record["body"] == "Portal notification reached the local desktop"
            for record in json.loads(notifications.read_bytes())[notification_count:]
        )

    await wait("a portal notification on the local desktop bus", portal_notified)

    async def picker() -> str | None:
        """Return the local window of the remote portal's file dialog, if any."""
        status, output, _stderr = await session._run_local(
            [
                "xdotool",
                "search",
                "--onlyvisible",
                "--name",
                "^" + OWNED_TITLE + " File Picker$",
            ],
            5,
        )
        found = output.decode().split()
        return found[0] if status == 0 and len(found) == 1 else None

    async def picker_open() -> bool:
        if error := (await application_state(session, marker)).get("portal_error"):
            raise RuntimeError(error)
        return await picker() is not None

    async def picker_gone() -> bool:
        # The remote state is ahead of the picture: until the local window is
        # unmapped, it still covers the button and would take the next click.
        return await picker() is None

    async def answered() -> bool:
        return "portal_response" in await application_state(session, marker)

    async def choose(path: Path) -> list[str] | None:
        """Type one path into a new file dialog and return what it selected."""
        await command("xdotool", "windowfocus", "--sync", window)
        await point("portal_dialog", click=True)
        await wait("the portal file dialog", picker_open)
        popup = await picker()
        if popup is None:
            raise RuntimeError("the portal file dialog closed by itself")
        await command(
            *("xdotool", "mousemove", "--sync", "--window", popup, "200", "150"),
            *("click", "1"),
        )
        await command(
            *("xdotool", "windowfocus", "--sync", popup),
            *("key", "--clearmodifiers", "ctrl+l"),
        )
        # GTK completes the name as soon as it has read the directory. A key that
        # arrives at that moment is lost, so let it finish before the name.
        for part in (f"{path.parent}/", path.name):
            await command("xdotool", "sleep", "0.5")
            await command("xdotool", "type", "--delay", "100", "--clearmodifiers", part)
            await command("xdotool", "sleep", "1")
        await command("xdotool", "key", "--clearmodifiers", "Return")
        loop = asyncio.get_running_loop()
        started = loop.time()
        # Return usually accepts the dialog. The button is for a completion that
        # took the key; an unneeded key would reach the application instead.
        while not await answered() and loop.time() - started < 3:
            await asyncio.sleep(0.1)
        if not await answered() and await picker() is not None:
            await command("xdotool", "key", "--clearmodifiers", "alt+s")
        await wait("an answer of the portal file dialog", answered)
        try:
            await wait("closing the portal file dialog locally", picker_gone)
        except RuntimeError as error:
            raise RuntimeError(
                f"{error}; {await transport_backlog(session)}"
            ) from error
        state = await application_state(session, marker)
        return state["portal_files"] if state["portal_response"] == 0 else None

    chosen = await choose(Path(marker))
    if chosen != [Path(marker).as_uri()]:
        raise RuntimeError(f"the portal file dialog selected other files: {chosen}")
    await command("xdotool", "windowfocus", "--sync", window)
    await point("dialog", click=True)

    async def dialog() -> bool:
        return await focus_dialog(session, marker)

    # GTK's Wayland modal grab is not an X11 window-manager hint. Check the
    # public dialog interaction, leaving compositor metadata to the fork.
    await wait("the application's modal dialog", dialog)
    await command("xdotool", "key", "--clearmodifiers", "Escape")

    async def dialog_closed() -> bool:
        return (await application_state(session, marker)).get("dialog") is False

    await wait("closing the dialog through the forwarded keyboard", dialog_closed)
    return state["bus"]
