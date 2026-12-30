#!/usr/bin/env python3

# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Install the system packages of one role and the supplied Xpra into an image.

The image keeps the executable outside every home directory; an account gets
its own copy at the place where Elsewindow expects it.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

HELPERS = Path("/usr/local/libexec")
SUPPLIED = Path("/tmp/xpra-release/xpra")
EXECUTABLE = Path("/usr/local/share/elsewindow/xpra")

sys.path.insert(0, str(HELPERS))


def main() -> int:
    import xpra_host

    role = sys.argv[1]
    state = xpra_host.state(role, str(SUPPLIED.parent))
    build = state["build"]
    if build is None or any(
        build[name] != state[name] for name in ("system", "architecture")
    ):
        print("xpra image install: the build is not for this image", file=sys.stderr)
        return 2
    names = (*state["missing"], *state["optional"])
    for command in xpra_host.package_commands(names, root=True):
        subprocess.run(command, check=True)
    EXECUTABLE.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    shutil.copyfile(SUPPLIED, EXECUTABLE)
    EXECUTABLE.chmod(0o755)
    shutil.rmtree(SUPPLIED.parent)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
