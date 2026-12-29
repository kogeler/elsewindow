#!/usr/bin/env python3

# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Build and verify both Xpra images from the pinned fork release."""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import os
import secrets
import stat
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath
from typing import Any, Final, NoReturn

ROOT: Final = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from elsewindow import xpra_host, xpra_release
from tools import container_payload
from tools.build_standalone import standalone_architecture
from tools.xpra_test_release import pinned_release_name

PODMAN: Final = os.environ.get("PODMAN", "podman")
DESCRIPTOR: Final = ROOT / ".artifacts/xpra-images/current.json"
OWNER_LABEL: Final = "io.elsewindow.owner"
OWNER_VALUE: Final = "xpra-image-verification"
COMMAND_TIMEOUT: Final = 1800
LABEL_PREFIX: Final = "io.elsewindow.xpra-release"
VERIFY_PROGRAM: Final = r"""
import json
import subprocess
import sys

sys.path.insert(0, '/usr/local/libexec')
import xpra_host

state = xpra_host.state(sys.argv[1], '/usr/local/share/elsewindow')
subprocess.run((state['path'], '--version'), check=True, stdout=sys.stderr)
print(json.dumps(state))
"""


class ImageError(RuntimeError):
    """Raised when release-backed image preparation cannot prove its result."""


@dataclasses.dataclass(frozen=True, slots=True)
class ImageSpec:
    name: str
    role: str
    system: str
    stage: str
    containerfile: Path
    inputs: tuple[Path, ...]


COMMON_INPUTS: Final = (
    ROOT / "containers/xpra/install-release.py",
    ROOT / "elsewindow/xpra_host.py",
)
SPECS: Final = (
    ImageSpec(
        "target",
        "server",
        "ubuntu-26.04",
        "xpra-target",
        ROOT / "containers/live-target/Containerfile",
        (
            ROOT / "containers/live-target/Containerfile",
            ROOT / "containers/live-target/install-base.sh",
            ROOT / "containers/live-target/entrypoint.sh",
            ROOT / "containers/live-target/sshd.conf",
            ROOT / "containers/live-target/sshd.service",
            *COMMON_INPUTS,
        ),
    ),
    ImageSpec(
        "client",
        "client",
        "debian-13",
        "xpra-client",
        ROOT / "containers/toolbox/Containerfile",
        (
            ROOT / "containers/toolbox/Containerfile",
            ROOT / "containers/toolbox/entrypoint.sh",
            ROOT / "containers/toolbox/journald.conf",
            ROOT / "tools/container_payload.py",
            *COMMON_INPUTS,
        ),
    ),
)


def run(
    arguments: Sequence[str], *, timeout: int = COMMAND_TIMEOUT
) -> subprocess.CompletedProcess[bytes]:
    try:
        completed = subprocess.run(
            tuple(arguments),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ImageError(f"cannot run required command: {arguments[0]}") from error
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout)[-8192:].decode(
            "utf-8", errors="replace"
        )
        raise ImageError(
            f"command failed ({completed.returncode}): {arguments[0]}: {detail.strip()}"
        )
    return completed


def text(arguments: Sequence[str], *, timeout: int = COMMAND_TIMEOUT) -> str:
    try:
        return (
            run(arguments, timeout=timeout)
            .stdout.decode("utf-8", errors="strict")
            .strip()
        )
    except UnicodeDecodeError as error:
        raise ImageError("command returned non-UTF-8 output") from error


def require_image_id(value: str) -> str:
    if len(value) != 64 or any(
        character not in "0123456789abcdef" for character in value
    ):
        raise ImageError("Podman returned an invalid image ID")
    return value


def assert_no_runtime(label: str) -> None:
    names = text(
        (PODMAN, "ps", "--all", "--filter", f"label={label}", "--format", "{{.Names}}")
    )
    if names:
        raise ImageError(f"existing runtime objects use label {label}: {names}")


def image_input_digest(spec: ImageSpec, asset: xpra_release.ReleaseAsset) -> str:
    """Bind an image to its executable and to every file it is built from."""
    digest = hashlib.sha256(b"elsewindow-image-v3\0")
    for value in (spec.name, spec.role, asset.name, asset.sha256):
        digest.update(value.encode("ascii") + b"\0")
    for path in sorted(spec.inputs, key=lambda item: item.as_posix()):
        digest.update(path.relative_to(ROOT).as_posix().encode("utf-8") + b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def stream_failed(
    process: subprocess.Popen[bytes], purpose: str, error: BaseException
) -> NoReturn:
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
    raise ImageError(f"{purpose}{suffix}") from error


def build_context(
    process: subprocess.Popen[bytes],
    spec: ImageSpec,
    executable: Path,
) -> None:
    if process.stdin is None:
        raise ImageError("Podman build stdin is unavailable")
    entries = [
        container_payload.PayloadEntry(
            path, PurePosixPath(path.relative_to(ROOT).as_posix())
        )
        for path in spec.inputs
    ]
    entries.append(
        container_payload.PayloadEntry(executable, PurePosixPath("xpra-release/xpra"))
    )
    try:
        container_payload.write_archive(
            process.stdin,
            entries,
            max_members=len(entries),
            max_bytes=sum(entry.source.stat().st_size for entry in entries)
            + 1024 * 1024,
        )
        process.stdin.close()
        process.stdin = None
        stdout, stderr = process.communicate(timeout=COMMAND_TIMEOUT)
    except (
        OSError,
        container_payload.PayloadError,
        subprocess.TimeoutExpired,
    ) as error:
        stream_failed(process, "cannot stream the Xpra image context", error)
    if process.returncode != 0:
        detail = (stderr or stdout)[-8192:].decode("utf-8", errors="replace")
        raise ImageError(f"Xpra image build failed: {detail.strip()}")


def inspect_labels(image: str) -> dict[str, str]:
    raw = text((PODMAN, "image", "inspect", "--format", "{{json .Labels}}", image))
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as error:
        raise ImageError("Podman returned invalid image labels") from error
    if not isinstance(value, dict) or not all(
        isinstance(key, str) and isinstance(item, str) for key, item in value.items()
    ):
        raise ImageError("Podman returned invalid image labels")
    return value


def expected_labels(
    spec: ImageSpec, release: xpra_release.ForkRelease, image_input: str
) -> dict[str, str]:
    return {
        f"{LABEL_PREFIX}.version": release.version,
        f"{LABEL_PREFIX}.input-sha256": image_input,
        f"{LABEL_PREFIX}.name": spec.name,
    }


def build_image(
    spec: ImageSpec,
    release: xpra_release.ForkRelease,
    asset: xpra_release.ReleaseAsset,
    image_input: str,
) -> tuple[str, str]:
    tag = f"localhost/elsewindow-{spec.name}:{release.version}-{image_input[:16]}"
    labels = expected_labels(spec, release, image_input)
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
    if not exists:
        print(f"xpra images: building {spec.name} image", file=sys.stderr)
        arguments = [
            PODMAN,
            "build",
            "--quiet",
            "--pull=missing",
            "--tag",
            tag,
            "--target",
            spec.stage,
            "--file",
            spec.containerfile.relative_to(ROOT).as_posix(),
        ]
        for name, value in labels.items():
            arguments.extend(("--label", f"{name}={value}"))
        arguments.append("-")
        with tempfile.TemporaryDirectory(prefix="elsewindow-images-") as stage:
            executable = Path(stage) / "xpra"
            xpra_host.download(asset.url, asset.size, asset.sha256, executable)
            try:
                process = subprocess.Popen(
                    arguments,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    cwd=ROOT,
                )
            except OSError as error:
                raise ImageError("cannot start the Xpra image build") from error
            build_context(process, spec, executable)
    actual_labels = inspect_labels(tag)
    if any(actual_labels.get(name) != value for name, value in labels.items()):
        raise ImageError("cached Xpra image build labels differ")
    image_id = require_image_id(
        text((PODMAN, "image", "inspect", "--format", "{{.Id}}", tag))
    )
    return tag, image_id


def verify_image(
    spec: ImageSpec, asset: xpra_release.ReleaseAsset, image_id: str
) -> None:
    """Require the exact build, every package of the role, and one real start."""
    name = f"elsewindow-verify-{spec.name}-{secrets.token_hex(5)}"
    arguments = (
        PODMAN,
        "run",
        "--name",
        name,
        "--label",
        f"{OWNER_LABEL}={OWNER_VALUE}",
        "--network=none",
        "--userns=auto:size=4096",
        "--security-opt=no-new-privileges",
        "--cap-drop=ALL",
        "--read-only",
        "--read-only-tmpfs=false",
        "--pids-limit=512",
        "--memory=2g",
        "--memory-swap=2g",
        "--pull=never",
        "--unsetenv-all",
        "--env",
        "HOME=/tmp/home",
        "--env",
        "PYTHONDONTWRITEBYTECODE=1",
        "--tmpfs=/tmp:rw,exec,nosuid,nodev,size=1g,mode=1777",
        "--user=0",
        "--entrypoint=/usr/bin/python3",
        image_id,
        "-c",
        VERIFY_PROGRAM,
        spec.role,
    )
    try:
        raw = text(arguments)
    finally:
        subprocess.run(
            (PODMAN, "rm", "--force", "--time", "0", name),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    try:
        state = json.loads(raw)
        sha256 = state["build"]["sha256"]
        missing = [*state["missing"], *state["optional"]]
    except (KeyError, TypeError, json.JSONDecodeError) as error:
        raise ImageError("image verification returned an invalid result") from error
    if sha256 != asset.sha256:
        raise ImageError("the image holds another Xpra")
    if missing:
        raise ImageError(f"the image lacks packages: {' '.join(missing)}")


def prepare_one(
    spec: ImageSpec, release: xpra_release.ForkRelease, architecture: str
) -> dict[str, str]:
    asset = release.executable(spec.system, architecture)
    image_input = image_input_digest(spec, asset)
    tag, image_id = build_image(spec, release, asset, image_input)
    verify_image(spec, asset, image_id)
    return {"asset": asset.name, "image_id": image_id, "tag": tag}


def publish(value: Mapping[str, Any]) -> None:
    artifact_root = DESCRIPTOR.parents[1]
    if artifact_root.exists():
        details = artifact_root.lstat()
        if not stat.S_ISDIR(details.st_mode) or artifact_root.is_symlink():
            raise ImageError("artifact root is unsafe")
    else:
        artifact_root.mkdir(mode=0o700)
    directory = DESCRIPTOR.parent
    if directory.exists():
        details = directory.lstat()
        if not stat.S_ISDIR(details.st_mode) or directory.is_symlink():
            raise ImageError("Xpra image descriptor directory is unsafe")
    else:
        directory.mkdir(mode=0o700)
    if DESCRIPTOR.is_symlink() or (DESCRIPTOR.exists() and not DESCRIPTOR.is_file()):
        raise ImageError("Xpra image descriptor path is unsafe")
    temporary = directory / ".current.json.new"
    if temporary.exists() or temporary.is_symlink():
        raise ImageError("Xpra image descriptor temporary path exists")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(temporary, flags, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            descriptor = -1
            output.write(json.dumps(value, indent=2, sort_keys=True) + "\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, DESCRIPTOR)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        if temporary.exists():
            temporary.unlink()


def prepare() -> dict[str, Any]:
    if os.geteuid() == 0:
        raise ImageError("Xpra image preparation requires rootless Podman")
    assert_no_runtime(OWNER_LABEL)
    api = xpra_release.GitHubApi(token=os.environ.get("GITHUB_TOKEN") or None)
    release = xpra_release.resolve_release(api, pinned_release_name())
    architecture = standalone_architecture()
    # Different base images: nothing of one build waits for the other.
    with ThreadPoolExecutor(max_workers=len(SPECS)) as executor:
        images = dict(
            zip(
                (spec.name for spec in SPECS),
                executor.map(
                    lambda spec: prepare_one(spec, release, architecture), SPECS
                ),
                strict=True,
            )
        )
    assert_no_runtime(OWNER_LABEL)
    result = {"images": images, "version": release.version}
    publish(result)
    return result


def read_image(role: str) -> str:
    try:
        details = DESCRIPTOR.lstat()
        if (
            not stat.S_ISREG(details.st_mode)
            or details.st_nlink != 1
            or stat.S_IMODE(details.st_mode) != 0o600
        ):
            raise ImageError("Xpra image descriptor identity or mode is unsafe")
        value = json.loads(DESCRIPTOR.read_text(encoding="utf-8"))
        image = value["images"][role]
        image_id = image["image_id"]
    except (OSError, KeyError, TypeError, json.JSONDecodeError) as error:
        raise ImageError("Xpra image descriptor is invalid") from error
    if not isinstance(image_id, str):
        raise ImageError("Xpra image descriptor has no image ID")
    return require_image_id(image_id)


def parser() -> argparse.ArgumentParser:
    value = argparse.ArgumentParser(description=__doc__)
    commands = value.add_subparsers(dest="command", required=True)
    commands.add_parser("prepare")
    image = commands.add_parser("image")
    image.add_argument(
        "--role", choices=tuple(spec.name for spec in SPECS), required=True
    )
    return value


def main(argv: Sequence[str] | None = None) -> int:
    arguments = parser().parse_args(argv)
    try:
        if arguments.command == "prepare":
            result: Any = prepare()
        else:
            result = read_image(arguments.role)
        if isinstance(result, str):
            print(result)
        else:
            sys.stdout.write(json.dumps(result, indent=2, sort_keys=True) + "\n")
    except (ImageError, xpra_release.ReleaseError, xpra_host.HostError) as error:
        print(f"xpra images: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
