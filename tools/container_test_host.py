#!/usr/bin/env python3

# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Turn a disposable GitHub runner into a client for ``make container-test``.

It installs the client packages of Xpra, Xvfb, PulseAudio and, for LXD, its snap. It changes
the machine, so it refuses to run anywhere else.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path
from typing import Final

ROOT: Final = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from elsewindow import xpra_host

LXD_CHANNEL: Final = "6/stable"
LXD_SOCKET: Final = "/var/snap/lxd/common/lxd/unix.socket"
# A mirror may fail for a moment.
APT_RETRIES: Final = ("-o", "Acquire::Retries=3")


def commands(runtime: str, architecture: str, *, docker: bool) -> list[tuple[str, ...]]:
    """Return every command, each of which runs as root."""
    required, optional = xpra_host.packages("client", architecture)
    found: list[tuple[str, ...]] = [
        ("apt-get", *APT_RETRIES, "update"),
        (
            "env",
            "DEBIAN_FRONTEND=noninteractive",
            "apt-get",
            *APT_RETRIES,
            "install",
            "--yes",
            "--no-install-recommends",
            *required,
            *optional,
            *(("catatonit",) if runtime == "podman" else ()),
            "pulseaudio",
            "pulseaudio-utils",
            "xvfb",
        ),
    ]
    if runtime == "lxc":
        found += [
            ("snap", "install", "lxd", f"--channel={LXD_CHANNEL}"),
            ("/snap/bin/lxd", "waitready", "--timeout=60"),
            ("/snap/bin/lxd", "init", "--auto"),
            # The job's own account would get the group only at its next login.
            ("chmod", "0666", LXD_SOCKET),
        ]
        if docker:
            # Docker drops what other bridges forward.
            found.append(("iptables", "-I", "DOCKER-USER", "-j", "ACCEPT"))
    return found


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", choices=("podman", "docker", "lxc"), required=True)
    arguments = parser.parse_args()
    # A self-hosted runner is somebody's machine, too.
    if (
        os.environ.get("GITHUB_ACTIONS") != "true"
        or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"
    ):
        print(
            "container-test-host: this changes the machine and runs only on a "
            "runner that GitHub hosts",
            file=sys.stderr,
        )
        return 2
    architecture = xpra_host.MACHINES[os.uname().machine]
    docker = (
        subprocess.run(
            ("sudo", "iptables", "-n", "-L", "DOCKER-USER"),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        ).returncode
        == 0
    )
    for command in commands(arguments.runtime, architecture, docker=docker):
        subprocess.run(("sudo", *command), check=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
