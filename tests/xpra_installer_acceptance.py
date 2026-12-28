#!/usr/bin/env python3

# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Run destructive Xpra installer acceptance in two fresh Podman containers."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import pty
import re
import secrets
import selectors
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath
from typing import Any, Final, NoReturn

ROOT: Final = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import container_payload
from tools import install_xpra_release as installer
from tools.build_standalone import standalone_architecture
from tools.xpra_test_release import pinned_release_name

PODMAN: Final = os.environ.get("PODMAN", "podman")
OWNER_LABEL: Final = "io.elsewindow.owner"
OWNER_VALUE: Final = "xpra-installer-acceptance"
CONTAINERFILE: Final = ROOT / "containers/xpra-installer/Containerfile"
INSTALLER: Final = ROOT / "tools/install_xpra_release.py"
SYSTEMS: Final = (
    ("debian-13", ROOT / "containers/toolbox/Containerfile"),
    ("ubuntu-26.04", ROOT / "containers/live-target/Containerfile"),
)
BUILD_INPUTS: Final = (CONTAINERFILE, INSTALLER)
COMMAND_TIMEOUT: Final = 1800
INSTALLER_USER: Final = "xpra-installer"
PROMPT: Final = installer.PROMPT.encode()
INSTALLER_HOME: Final = f"/home/{INSTALLER_USER}"
EXECUTABLE: Final = f"{INSTALLER_HOME}/{installer.EXECUTABLE}"
MAX_TERMINAL_OUTPUT: Final = 2 * 1024 * 1024

OLD_XPRA_PACKAGES = ("xpra", "xpra-client", "xpra-common")
DEPENDENT_PACKAGE = "elsewindow-fixture-dependent"
# Local stand-ins for the system packages that earlier releases installed.
OLD_PACKAGES = r"""
work=$(mktemp -d)
package() {
    mkdir -p "$work/$1/DEBIAN" "$work/$1/usr/share/xpra-fixture" "$work/$1/etc/xpra"
    printf '%s\n' "Package: $1" 'Version: 1.0' 'Architecture: all' \
        'Maintainer: fixture <fixture@example.invalid>' "Depends: $2" \
        'Description: installer acceptance fixture' > "$work/$1/DEBIAN/control"
    test -n "$2" || sed -i '/^Depends:/d' "$work/$1/DEBIAN/control"
    echo fixture > "$work/$1/usr/share/xpra-fixture/$1"
    echo fixture > "$work/$1/etc/xpra/$1.conf"
    echo "/etc/xpra/$1.conf" > "$work/$1/DEBIAN/conffiles"
    dpkg-deb --root-owner-group --build "$work/$1" "$work/$1.deb" >/dev/null
}
package xpra-common ''
package xpra xpra-common
package xpra-client xpra-common
package elsewindow-fixture-dependent xpra
dpkg --install "$work"/*.deb >/dev/null
dpkg --remove xpra-client >/dev/null
rm -rf "$work"
"""


LEFTOVERS = (
    "dpkg-query --show --showformat='${Package}\\n' | grep '^xpra' || true; "
    "find /etc/xpra /usr/share/xpra-fixture 2>/dev/null || true"
)


class AcceptanceError(RuntimeError):
    """Raised when installer acceptance cannot prove its contract."""


def run(
    arguments: Sequence[str],
    *,
    input_value: bytes | None = None,
    timeout: int = COMMAND_TIMEOUT,
) -> subprocess.CompletedProcess[bytes]:
    """Run one bounded host command without a shell."""
    try:
        completed = subprocess.run(
            tuple(arguments),
            input=input_value,
            capture_output=True,
            check=False,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise AcceptanceError(f"cannot run required command: {arguments[0]}") from error
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout)[-8192:].decode(
            "utf-8", errors="replace"
        )
        raise AcceptanceError(
            f"command failed ({completed.returncode}): {arguments[0]}: {detail.strip()}"
        )
    return completed


def text(
    arguments: Sequence[str],
    *,
    input_value: bytes | None = None,
    timeout: int = COMMAND_TIMEOUT,
) -> str:
    value = run(arguments, input_value=input_value, timeout=timeout).stdout
    try:
        return value.decode("utf-8", errors="strict").strip()
    except UnicodeDecodeError as error:
        raise AcceptanceError("command returned non-UTF-8 output") from error


def interactive_installer_command(container: str, release_name: str) -> tuple[str, ...]:
    """Run the exact local installer source through a human-style terminal."""
    pipeline = (
        "/usr/bin/cat /usr/local/libexec/install_xpra_release.py | /usr/bin/python3 - "
        f"--release {shlex.quote(installer.release_selector(release_name))}"
    )
    return (
        PODMAN,
        "exec",
        "--interactive",
        "--tty",
        "--user",
        INSTALLER_USER,
        "--env",
        f"HOME={INSTALLER_HOME}",
        container,
        "/bin/bash",
        "-o",
        "pipefail",
        "-c",
        pipeline,
    )


def terminal_text(completed: subprocess.CompletedProcess[bytes]) -> str:
    """Decode the bounded merged output returned through the pseudoterminal."""
    try:
        return (
            (completed.stdout + completed.stderr)
            .decode("utf-8", errors="strict")
            .replace("\r\n", "\n")
        )
    except UnicodeDecodeError as error:
        raise AcceptanceError(
            "interactive installer returned non-UTF-8 output"
        ) from error


def run_terminal_installer(
    arguments: Sequence[str], *, answer: bytes | None
) -> subprocess.CompletedProcess[bytes]:
    """Drive one pseudoterminal and answer only after its exact prompt."""
    master, slave = pty.openpty()
    try:
        process = subprocess.Popen(
            tuple(arguments),
            stdin=slave,
            stdout=slave,
            stderr=slave,
            close_fds=True,
        )
    except OSError as error:
        os.close(master)
        os.close(slave)
        raise AcceptanceError("cannot start interactive installer") from error
    os.close(slave)
    output = bytearray()
    answered = False
    prompt_seen = False
    deadline = time.monotonic() + COMMAND_TIMEOUT
    selector = selectors.DefaultSelector()
    selector.register(master, selectors.EVENT_READ)
    try:
        while selector.get_map() or process.poll() is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(arguments, COMMAND_TIMEOUT)
            for key, _mask in selector.select(min(remaining, 1.0)):
                try:
                    block = os.read(key.fd, 65536)
                except OSError as error:
                    if error.errno != errno.EIO:
                        raise
                    block = b""
                if not block:
                    selector.unregister(key.fileobj)
                    continue
                output.extend(block)
                if len(output) > MAX_TERMINAL_OUTPUT:
                    raise AcceptanceError(
                        "interactive installer output exceeded its bound"
                    )
                if not prompt_seen and PROMPT in output:
                    prompt_seen = True
                    if answer is None:
                        raise AcceptanceError(
                            "fresh installer unexpectedly requested confirmation"
                        )
                    os.write(master, answer)
                    answered = True
        returncode = process.wait(timeout=max(0.0, deadline - time.monotonic()))
    except (OSError, subprocess.TimeoutExpired, AcceptanceError) as error:
        process.kill()
        process.wait()
        if isinstance(error, AcceptanceError):
            raise
        raise AcceptanceError("interactive installer did not complete") from error
    finally:
        selector.close()
        os.close(master)
    if answer is not None and not answered:
        raise AcceptanceError("interactive installer exited before its prompt")
    return subprocess.CompletedProcess(tuple(arguments), returncode, bytes(output), b"")


def terminal_json_output(
    arguments: Sequence[str], *, answer: bytes | None
) -> dict[str, Any]:
    """Run one terminal-backed installer and extract its final JSON object."""
    completed = run_terminal_installer(arguments, answer=answer)
    output = terminal_text(completed)
    if completed.returncode != 0:
        raise AcceptanceError(
            f"interactive installer failed ({completed.returncode}): {output[-8192:].strip()}"
        )
    decoder = json.JSONDecoder()
    for offset, character in reversed(tuple(enumerate(output))):
        if character != "{":
            continue
        try:
            value, end = decoder.raw_decode(output[offset:])
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict) and not output[offset + end :].strip():
            return value
    raise AcceptanceError("interactive installer returned no final JSON object")


def input_digest(base_image_id: str, distro: str) -> str:
    digest = hashlib.sha256()
    digest.update(b"xpra-installer-acceptance-image-v1\0")
    digest.update(base_image_id.encode("ascii"))
    digest.update(b"\0")
    digest.update(distro.encode("ascii"))
    for path in sorted(BUILD_INPUTS, key=lambda item: item.as_posix()):
        relative = path.relative_to(ROOT).as_posix()
        content = path.read_bytes()
        digest.update(b"\0")
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(hashlib.sha256(content).digest())
    return digest.hexdigest()


def require_image_id(value: str) -> str:
    """Require Podman's immutable lowercase hexadecimal image identity."""
    if len(value) != 64 or any(
        character not in "0123456789abcdef" for character in value
    ):
        raise AcceptanceError("Podman returned an invalid image ID")
    return value


def stream_failed(
    process: subprocess.Popen[bytes], purpose: str, error: BaseException
) -> NoReturn:
    """Close a failed producer and retain the receiver's bounded diagnostic."""
    if process.stdin is not None:
        try:
            process.stdin.close()
        except OSError:
            pass
        process.stdin = None
    try:
        stdout, stderr = process.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        stdout, stderr = process.communicate()
    detail = (stderr or stdout)[-8192:].decode("utf-8", errors="replace").strip()
    suffix = f": {detail}" if detail else ""
    raise AcceptanceError(f"{purpose}{suffix}") from error


def build_context(process: subprocess.Popen[bytes]) -> None:
    if process.stdin is None:
        raise AcceptanceError("Podman build stdin is unavailable")
    try:
        container_payload.write_archive(
            process.stdin,
            (
                container_payload.PayloadEntry(
                    path, PurePosixPath(path.relative_to(ROOT).as_posix())
                )
                for path in BUILD_INPUTS
            ),
            max_members=len(BUILD_INPUTS),
            max_bytes=4 * 1024 * 1024,
        )
        process.stdin.close()
        process.stdin = None
        stdout, stderr = process.communicate(timeout=COMMAND_TIMEOUT)
    except (
        OSError,
        container_payload.PayloadError,
        subprocess.TimeoutExpired,
    ) as error:
        stream_failed(process, "cannot stream the installer image context", error)
    if process.returncode != 0:
        detail = (stderr or stdout)[-8192:].decode("utf-8", errors="replace")
        raise AcceptanceError(f"installer image build failed: {detail.strip()}")


def image_labels(image: str) -> dict[str, str]:
    raw = text((PODMAN, "image", "inspect", "--format", "{{json .Labels}}", image))
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as error:
        raise AcceptanceError("Podman returned invalid image labels") from error
    if not isinstance(value, dict) or not all(
        isinstance(key, str) and isinstance(item, str) for key, item in value.items()
    ):
        raise AcceptanceError("Podman returned invalid image labels")
    return value


def base_image(containerfile: Path, distro: str) -> str:
    """Return the digest-pinned base that the live image of a system owns."""
    name, _separator, version = distro.partition("-")
    pinned = re.findall(
        rf"^FROM (docker\.io/library/{name}:{re.escape(version)}@sha256:[0-9a-f]{{64}})\b",
        containerfile.read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    if len(pinned) != 1:
        raise AcceptanceError(f"no single pinned base image for {distro}")
    return pinned[0]


def prepare_image(distro: str, base: str) -> tuple[str, str, str]:
    print(f"xpra installer: refreshing {base}", file=sys.stderr)
    run((PODMAN, "pull", "--quiet", base))
    base_id = text((PODMAN, "image", "inspect", "--format", "{{.Id}}", base))
    base_id = require_image_id(base_id)
    key = input_digest(base_id, distro)
    tag = f"localhost/elsewindow-installer:{distro}-{key[:16]}"
    exists = (
        subprocess.run(
            (PODMAN, "image", "exists", tag),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        ).returncode
        == 0
    )
    expected = {
        "io.elsewindow.installer.base-image-id": base_id,
        "io.elsewindow.installer.distro": distro,
        "io.elsewindow.installer.input-sha256": key,
    }
    if not exists:
        print(f"xpra installer: building {tag}", file=sys.stderr)
        arguments = [
            PODMAN,
            "build",
            "--quiet",
            "--pull=never",
            "--build-arg",
            f"BASE_IMAGE={base_id}",
            "--tag",
            tag,
            "--file",
            "containers/xpra-installer/Containerfile",
        ]
        for name, value in expected.items():
            arguments.extend(("--label", f"{name}={value}"))
        arguments.append("-")
        try:
            process = subprocess.Popen(
                arguments,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except OSError as error:
            raise AcceptanceError("cannot start the installer image build") from error
        build_context(process)
    labels = image_labels(tag)
    if any(labels.get(name) != value for name, value in expected.items()):
        raise AcceptanceError("cached installer image labels differ")
    image_id = text((PODMAN, "image", "inspect", "--format", "{{.Id}}", tag))
    image_id = require_image_id(image_id)
    return base_id, image_id, key


def expected_result(
    result: Mapping[str, Any],
    release: installer.ForkRelease,
    distro: str,
    architecture: str,
    purged: Sequence[str] = (),
) -> None:
    asset = release.executable(distro, architecture)
    expected = {
        "asset_id": asset.asset_id,
        "asset_name": asset.name,
        "asset_sha256": asset.sha256,
        "commit": release.commit,
        "architecture": architecture,
        "distro": distro,
        "executable": EXECUTABLE,
        "purged_packages": list(purged),
        "release_id": release.release_id,
        "tag": release.tag,
        "version": release.version,
    }
    if any(result.get(name) != value for name, value in expected.items()):
        raise AcceptanceError("installer result differs from the selected release")


def assert_no_owned_containers(label: str) -> None:
    names = text(
        (PODMAN, "ps", "--all", "--filter", f"label={label}", "--format", "{{.Names}}")
    )
    if names:
        raise AcceptanceError(f"existing runtime objects use label {label}: {names}")


def run_system(
    *,
    distro: str,
    base: str,
    pinned: installer.ForkRelease,
    run_id: str,
) -> dict[str, Any]:
    architecture = standalone_architecture()
    base_id, image_id, image_input = prepare_image(distro, base)
    name = f"elsewindow-installer-{distro}-{run_id}"
    arguments = [
        PODMAN,
        "run",
        "--detach",
        "--name",
        name,
        "--label",
        f"{OWNER_LABEL}={OWNER_VALUE}",
        "--label",
        f"io.elsewindow.run={run_id}",
        "--label",
        f"io.elsewindow.distro={distro}",
        "--userns=auto:size=4096",
        "--network=slirp4netns",
        "--pids-limit=2048",
        "--memory=6g",
        "--memory-swap=6g",
        "--log-driver=k8s-file",
        "--pull=never",
        "--unsetenv-all",
        "--env",
        "HOME=/root",
        "--env",
        "LANG=C.UTF-8",
        "--env",
        "LC_ALL=C.UTF-8",
        "--env",
        "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    ]
    if os.environ.get("GITHUB_TOKEN"):
        arguments.extend(("--env", "GITHUB_TOKEN"))
    arguments.append(image_id)
    print(f"xpra installer: starting fresh {distro} container", file=sys.stderr)
    run(arguments)
    try:
        install_command = interactive_installer_command(name, pinned.tag)
        initial = terminal_json_output(install_command, answer=None)
        expected_result(initial, pinned, distro, architecture)
        if initial.get("replaced_executable") is not False:
            raise AcceptanceError("fresh container unexpectedly contained Xpra")

        inventory_command = (
            PODMAN,
            "exec",
            name,
            "/bin/sh",
            "-ceu",
            "dpkg-query --show; stat --format='%n %i %s %Y' \"$1\"",
            "inventory",
            EXECUTABLE,
        )
        inventory_before_decline = text(inventory_command)
        cancelled = run_terminal_installer(install_command, answer=b"n\n")
        cancelled_output = terminal_text(cancelled)
        if cancelled.returncode != 1 or "no changes were made" not in cancelled_output:
            raise AcceptanceError("declined installer confirmation did not cancel")
        if re.findall(r"^  - (\S+)", cancelled_output, re.MULTILINE) != [EXECUTABLE]:
            raise AcceptanceError("installer prompt differs from the installed Xpra")
        if text(inventory_command) != inventory_before_decline:
            raise AcceptanceError("declined installer confirmation changed the system")

        # The earlier installation: real packages that own files, one of them
        # removed with its configuration kept, and a package that needs Xpra.
        run((PODMAN, "exec", name, "/bin/sh", "-ceu", OLD_PACKAGES))
        inventory_before_refusal = text(inventory_command)
        refused = run_terminal_installer(install_command, answer=b"yes\n")
        refused_output = terminal_text(refused)
        if (
            refused.returncode != 2
            or f"would remove other packages: {DEPENDENT_PACKAGE};"
            not in refused_output
        ):
            raise AcceptanceError(
                "installer did not refuse to remove a dependent package: "
                + refused_output[-2048:].strip()
            )
        if text(inventory_command) != inventory_before_refusal:
            raise AcceptanceError("the refused installation changed the system")
        run(
            (PODMAN, "exec", name, "/usr/bin/dpkg", "--purge", DEPENDENT_PACKAGE),
        )

        replacement = terminal_json_output(install_command, answer=b"yes\n")
        expected_result(replacement, pinned, distro, architecture, OLD_XPRA_PACKAGES)
        leftover = run(
            (
                PODMAN,
                "exec",
                name,
                "/bin/sh",
                "-ceu",
                LEFTOVERS,
            )
        ).stdout
        if leftover.strip():
            raise AcceptanceError("the purge left Xpra packages or files behind")
        if replacement.get("replaced_executable") is not True:
            raise AcceptanceError("the replacement did not report the old executable")
        return {
            "base_image_id": base_id,
            "distro": distro,
            "image_id": image_id,
            "image_input_sha256": image_input,
            "initial_install": initial,
            "replacement_install": replacement,
        }
    finally:
        print(f"xpra installer: removing {name}", file=sys.stderr)
        run((PODMAN, "rm", "--force", "--time", "0", name))


def main() -> int:
    if os.geteuid() == 0:
        print("xpra installer acceptance must run as a rootless user", file=sys.stderr)
        return 2
    if shutil.which(PODMAN) is None:
        print("xpra installer acceptance requires Podman", file=sys.stderr)
        return 2
    try:
        assert_no_owned_containers(OWNER_LABEL)
        api = installer.GitHubApi(token=os.environ.get("GITHUB_TOKEN") or None)
        pinned = installer.resolve_latest_release(
            api, release_name=pinned_release_name()
        )
        run_id = secrets.token_hex(6)
        # The guests share nothing, so both distributions run at the same time.
        with ThreadPoolExecutor(max_workers=len(SYSTEMS)) as executor:
            systems = list(
                executor.map(
                    lambda system: run_system(
                        distro=system[0],
                        base=base_image(system[1], system[0]),
                        pinned=pinned,
                        run_id=run_id,
                    ),
                    SYSTEMS,
                )
            )
        assert_no_owned_containers(OWNER_LABEL)
        result = {
            "pinned_release": pinned.descriptor(),
            "schema": 4,
            "systems": systems,
        }
        sys.stdout.write(installer.canonical_json(result))
    except (AcceptanceError, installer.ReleaseError) as error:
        print(f"xpra installer acceptance: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
