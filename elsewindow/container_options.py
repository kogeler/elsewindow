# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""What a new container is made of: its image, the operator's options, and our own."""

from __future__ import annotations

import re
import secrets
from collections.abc import Mapping, Sequence

from .container_guard import LXC, MAIN_PROCESS, MARK

NAME_PREFIX = "elsewindow-"
MAX_IMAGE = 1024
OPTION = re.compile(r"--([a-z][a-z0-9-]*)(?:=(.*))?", re.DOTALL)
# What Elsewindow decides itself, by the option that the operator has instead. A name
# that one of the runtimes does not know is refused there anyway.
OWN_OPTIONS: Mapping[str, frozenset[str]] = {
    "the name follows --podman, --docker or --lxc": frozenset(
        {"name", "replace", "pod", "pod-id-file"}
    ),
    "--rm decides about the removal, and Elsewindow starts and stops the container": (
        frozenset({"rm", "rmi", "restart", "ephemeral"})
    ),
    "the image follows --image": frozenset({"rootfs", "empty", "vm"}),
    "--user selects the account": frozenset({"user"}),
    "the application starts in the home of its account": frozenset({"workdir"}),
    "the main process of the container belongs to Elsewindow": frozenset(
        {
            *("entrypoint", "init", "init-path", "init-ctr", "systemd", "sdnotify"),
            *("interactive", "tty", "attach", "console", "sig-proxy", "detach-keys"),
            *("stop-signal", "stop-timeout", "timeout"),
        }
    ),
    "only the local container system of this account is supported": frozenset(
        {
            *("remote", "url", "connection", "context", "host", "identity", "ssh"),
            *("target", "project", "root", "runroot", "imagestore", "module"),
            *("transient-store", "out", "noout", "storage-driver", "tmpdir"),
            *("volumepath", "cgroup-manager"),
        }
    ),
    "nobody would stop the other container": frozenset({"requires"}),
    "it creates nothing": frozenset({"help", "version"}),
}
OWN_MARKS = "the marks of Elsewindow are its own"


def validate_image(value: str) -> str:
    """Accept one word that no runtime can take for an option."""
    if (
        not value
        or len(value) > MAX_IMAGE
        or value.startswith("-")
        or any(item.isspace() or not item.isprintable() for item in value)
    ):
        raise ValueError("must be the name of one image")
    return value


def option_name(value: str) -> str:
    """Return the name of an option, which a message may show; a value may be secret."""
    return value.partition("=")[0]


def validate_option(value: str) -> str:
    """Accept one long option, unless Elsewindow itself decides about it."""
    found = OPTION.fullmatch(value)
    if found is None or "\0" in value:
        raise ValueError(
            "must be one long option of the container system, such as --memory=4g; its "
            "value follows after '='"
        )
    name, setting = found.group(1), found.group(2) or ""
    for reason, names in OWN_OPTIONS.items():
        if name in names:
            raise ValueError(f"--{name} is not possible: {reason}")
    key = setting.partition("=")[0].strip()
    if name == "label-file" or name == "label" and key.startswith(MARK):
        raise ValueError(f"--{name} is not possible: {OWN_MARKS}")
    if name == "config":
        if key.startswith(f"user.{MARK}"):
            raise ValueError(f"--config={key} is not possible: {OWN_MARKS}")
        if key.startswith("boot.autostart"):
            raise ValueError(
                f"--config={key} is not possible: Elsewindow starts the container"
            )
    return value


def random_name() -> str:
    """Return a name that every runtime accepts."""
    return f"{NAME_PREFIX}{secrets.token_hex(5)}"


def new_marks(name: str, owner: int, *, temporary: bool) -> dict[str, str]:
    """Return what proves later that this session created the container."""
    token = secrets.token_hex(16)
    return {
        "name": name,
        "session": token,
        "owner": str(owner),
        "temporary": "yes" if temporary else "no",
        "check": token,
    }


def create_argv(
    runtime: str,
    program: str,
    image: str,
    options: Sequence[str],
    marks: Mapping[str, str],
) -> list[str]:
    """Return the command that creates, but does not start, a container.

    An option of the operator without its value takes the next word. That is our last
    mark then, whose absence is noticed, and never the image.
    """
    lxc = runtime == LXC
    mark = f"--config=user.{MARK}" if lxc else f"--label={MARK}"
    names = ("name", "session", "owner", "temporary")
    ours = [f"{mark}{name}={marks[name]}" for name in names]
    temporary = marks["temporary"] == "yes"
    check = f"{mark}check={marks['check']}"
    if lxc:
        # LXD would otherwise start at boot what ran when the machine failed.
        ours.append("--config=boot.autostart=false")
        return [
            *(program, "init", *(("--ephemeral",) if temporary else ())),
            *(*ours, *options, check, "--", image, marks["name"]),
        ]
    entry, *arguments = MAIN_PROCESS
    return [
        *(program, "create", f"--name={marks['name']}", "--init"),
        *(f"--entrypoint={entry}", *(("--rm",) if temporary else ())),
        *(*ours, *options, check, "--", image, *arguments),
    ]
