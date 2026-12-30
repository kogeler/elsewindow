# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Exercise a standalone executable outside the source tree."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from elsewindow import xpra_host
from tools.runtime_dependency import runtime_version


class StandaloneSmokeError(RuntimeError):
    """A standalone command behavior differs from the public contract."""


def _run(
    command: list[str], *, cwd: Path, environment: dict[str, str], expected: int
) -> subprocess.CompletedProcess[str]:
    completed = subprocess.run(
        command,
        cwd=cwd,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    if completed.returncode != expected:
        detail = completed.stderr.strip() or completed.stdout.strip() or "no diagnostic"
        raise StandaloneSmokeError(
            f"command returned {completed.returncode}, expected {expected}: {detail}"
        )
    return completed


def smoke(artifact: Path, *, root: Path) -> None:
    """Run public standalone routes with hostile cwd and import state."""
    artifact = artifact.resolve()
    if not artifact.is_file() or not os.access(artifact, os.X_OK):
        raise StandaloneSmokeError(f"standalone is not executable: {artifact}")
    version = (root / ".version").read_text(encoding="utf-8").strip()
    wrapper_version = runtime_version(root)
    with tempfile.TemporaryDirectory(prefix="elsewindow-standalone-smoke-") as raw:
        temporary = Path(raw)
        hostile = temporary / "hostile"
        hostile.mkdir()
        (hostile / "elsewindow.py").write_text(
            "raise RuntimeError('hostile module imported')\n", encoding="utf-8"
        )
        home = temporary / "home"
        home.mkdir()
        environment = os.environ.copy()
        environment.pop("LD_LIBRARY_PATH", None)
        environment.update(
            {
                "HOME": str(home),
                "PYTHONHASHSEED": "0",
                "PYTHONPATH": str(hostile),
                "PYTHONDONTWRITEBYTECODE": "1",
            }
        )
        reported = _run(
            [str(artifact), "--version"],
            cwd=temporary,
            environment=environment,
            expected=0,
        )
        if reported.stdout.strip() != f"elsewindow {version}":
            raise StandaloneSmokeError("standalone reports the wrong version")
        help_output = _run(
            [str(artifact), "--help"],
            cwd=temporary,
            environment=environment,
            expected=0,
        )
        for option in (
            "--ssh-alias",
            "--host",
            "--encoding-profile",
            "--network-profile",
            "--persistent",
            "--log-level",
            "--diagnose",
        ):
            if option not in help_output.stdout:
                raise StandaloneSmokeError(f"standalone help is missing {option}")
        invalid = _run(
            [str(artifact), "--encoding-profile", "unreviewed"],
            cwd=temporary,
            environment=environment,
            expected=2,
        )
        if "elsewindow: error:" not in invalid.stderr:
            raise StandaloneSmokeError("standalone error prefix differs")
        missing = temporary / "missing-path"
        missing.mkdir()
        missing_environment = environment.copy()
        missing_environment["PATH"] = str(missing)
        diagnosis = _run(
            [str(artifact), "--diagnose"],
            cwd=temporary,
            environment=missing_environment,
            expected=1,
        )
        if f"ssh-wrapper: {wrapper_version}" not in diagnosis.stdout.splitlines():
            raise StandaloneSmokeError("bundled ssh-wrapper identity differs")
        for resource in (
            "live-cli.yml",
            "profiles.yml",
            "_persistent_agent.py",
            "desktop.py",
            "journal.py",
            "session_bus.py",
            "log_transport.py",
            "quic.py",
            "audio.py",
            "xpra_host.py",
        ):
            digest = hashlib.sha256(
                (root / "elsewindow" / resource).read_bytes()
            ).hexdigest()
            if f"{resource}: sha256:{digest}" not in diagnosis.stdout:
                raise StandaloneSmokeError(f"bundled {resource} differs")
        for command in ("ssh", "false"):
            expected_error = (
                "elsewindow: missing_dependency: "
                f"required command not found on PATH: {command}"
            )
            if expected_error not in diagnosis.stderr:
                raise StandaloneSmokeError(f"missing {command} diagnostic differs")
        if "xpra: not installed; the next session installs it" not in (
            diagnosis.stdout
        ):
            raise StandaloneSmokeError("missing Xpra diagnostic differs")
        _smoke_children(artifact, temporary, environment)


def _smoke_children(
    artifact: Path, temporary: Path, environment: dict[str, str]
) -> None:
    """Start a fixture Xpra and prove that it inherits a clean environment."""
    home = Path(environment["HOME"])
    observed = temporary / "observed"
    xpra = home / ".local/bin/xpra"
    xpra.parent.mkdir(parents=True)
    # The launcher manifest at its end makes the script a build for this host.
    system = xpra_host.host_system() or "debian-13"
    architecture = xpra_host.MACHINES[os.uname().machine]
    name = f"xpra-1.0-r1-1-{system}-{architecture}"
    manifest = json.dumps({"scie": {"lift": {"name": name}}}, separators=(",", ":"))
    xpra.write_text(
        f"#!/bin/sh\nenv > {observed}\necho xpra v1.0-fixture\nexit\n{manifest}",
        encoding="utf-8",
    )
    xpra.chmod(0o755)
    cache = home / ".cache/elsewindow"
    unused, foreign = cache / ("0" * 64), cache / ("1" * 64)
    (unused / "elsewindow.tar.gz").mkdir(parents=True)
    (foreign / "xpra.tar.gz").mkdir(parents=True)
    long_ago = time.time() - 365 * 24 * 3600
    for release in (unused, foreign):
        os.utime(release, (long_ago, long_ago))
    # The machine of this test may lack system packages of Xpra, which alone is a
    # reason to fail; an unsupported one has no list of them.
    missing = xpra_host.state("client", str(xpra.parent))["missing"]
    diagnosis = _run(
        [str(artifact), "--diagnose"],
        cwd=temporary,
        environment=environment,
        expected=int(bool(missing)),
    )
    if "xpra-version: xpra v1.0-fixture" not in diagnosis.stdout.splitlines():
        raise StandaloneSmokeError("diagnosis did not start the installed Xpra")
    leaked = [
        line.partition("=")[0]
        for line in observed.read_text(encoding="utf-8").splitlines()
        if line.startswith(("SCIE", "PYTHONHOME=", "PYTHONPATH=", "LD_LIBRARY_PATH="))
    ]
    if leaked:
        raise StandaloneSmokeError(f"Xpra inherited launcher variables: {leaked}")
    releases = {path.name for path in cache.glob("[0-9a-f]*")}
    if len(releases) != 2 or unused.name in releases or foreign.name not in releases:
        raise StandaloneSmokeError(
            "the standalone cache keeps an unused release or lost a foreign one"
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("artifact", type=Path)
    parser.add_argument("--root", type=Path, default=ROOT)
    arguments = parser.parse_args()
    try:
        smoke(
            arguments.artifact,
            root=arguments.root.resolve(),
        )
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"standalone smoke failed: {error}", file=sys.stderr)
        return 1
    print(f"Standalone smoke passed: {arguments.artifact.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
