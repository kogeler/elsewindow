# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""The standalone Xpra and its system packages on one host.

Both hosts run this source in a short process of its own: the client starts it
directly, and sends it to the remote host as inert text over the owned mux. It
therefore imports only the standard library.
"""

from __future__ import annotations

import base64
import fcntl
import grp
import hashlib
import http.client
import json
import os
import re
import select
import signal
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import IO, Any, TypeVar

# Python 3.8 has to compile this source and run ``state``: an older system must
# still be able to say what it is.
Result = TypeVar("Result")
EXECUTABLE_NAME = "xpra"
STAGED_NAME = ".xpra.new"
# The systems and Debian's names of the architectures that the fork builds for.
SYSTEMS = {("debian", "13"): "debian-13", ("ubuntu", "26.04"): "ubuntu-26.04"}
MACHINES = {"x86_64": "amd64", "aarch64": "arm64"}
# The launcher keeps its manifest, and in it the name of the build, at the end.
MANIFEST_START = b'{"scie":'
MANIFEST_BYTES = 64 * 1024
BUILD_NAME = re.compile(
    r"xpra-(?P<version>[0-9]+(?:\.[0-9]+)+-r[0-9]+-[0-9]+)"
    r"-(?P<system>[a-z]+-[0-9]+(?:\.[0-9]+)*)-(?P<architecture>[a-z0-9]+)"
)
SHA256 = re.compile(r"[0-9a-f]{64}")
MAX_BUILD_BYTES = 1024 * 1024 * 1024
DOWNLOAD_HOSTS = frozenset(
    {
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
    }
)
USER_AGENT = "elsewindow-release/1"
# The interpreter of the standalone Elsewindow brings no certificates of its own.
SYSTEM_CERTIFICATES = "/etc/ssl/certs/ca-certificates.crt"
HTTP_TIMEOUT = 60.0
# Each pause is twice the one before, half a minute in all: GitHub can refuse
# connections for longer than a few seconds.
HTTP_ATTEMPTS = 5
HTTP_RETRY_SECONDS = 2.0
TRANSIENT_STATUSES = frozenset({500, 502, 503, 504})
LOCK_SECONDS = 1800.0
# Less than the client waits for a replacement, which must never happen after it.
COMMIT_LOCK_SECONDS = 30.0
DPKG_QUERY = "/usr/bin/dpkg-query"
APT_GET = "/usr/bin/apt-get"
SUDO = "/usr/bin/sudo"
SUDO_TIMEOUT = 20.0
# The default policies of Debian and Ubuntu let the members of these groups use sudo.
ADMINISTRATORS = frozenset({"admin", "sudo"})

# What the fork's document requires for a role, and the packages of the Wayland
# server that runs the remote application.
COMMON_PACKAGES = (
    "ca-certificates",
    "gir1.2-gtk-3.0",
    "libgirepository-2.0-0",
    "liblz4-1",
    "libturbojpeg0",
    "libwebpdemux2",
    "libwebpmux3",
    "libxkbfile1",
    "libxpresent1",
    "libxres1",
    "libxtst6",
)
# Many applications load it only when they play, and stay silent without it.
AUDIO_PACKAGE = "libpulse0"
REQUIRED_PACKAGES = {
    "client": (
        *COMMON_PACKAGES,
        "libegl1",
        "libgl1",
        "libgl1-mesa-dri",
        "libglx-mesa0",
        "openssh-client",
    ),
    "server": (
        *COMMON_PACKAGES,
        "dbus-x11",
        "libgles2",
        "libwayland-server0",
        "openssl",
        "x11-xkb-utils",
        "xauth",
        "xkb-data",
        "xserver-xorg-core",
        "xserver-xorg-video-dummy",
    ),
}
# Without these a session runs, but lacks H.264, notifications, the file dialogs
# of the desktop portal, sound, or the user manager of persistent sessions.
OPTIONAL_PACKAGES = {
    "client": (
        "gir1.2-ayatanaappindicator3-0.1",
        "gir1.2-notify-0.7",
        "libyuv0",
        "python3-dbus",
        "python3-gi",
    ),
    "server": (
        "dbus-daemon",
        "dbus-user-session",
        "libpam-systemd",
        AUDIO_PACKAGE,
        "libyuv0",
        "python3-dbus",
        "python3-gi",
        "xdg-desktop-portal",
        "xdg-desktop-portal-gtk",
    ),
}
# The fork's arm64 builds have no hardware video.
HARDWARE_VIDEO_PACKAGES = {
    "amd64": ("libva-drm2", "libvpl2", "mesa-va-drivers"),
    "arm64": (),
}
LOADER = (
    "import base64,sys,zlib;"
    "__source__=zlib.decompress(base64.b64decode(sys.argv[1])).decode();"
    "exec(compile(__source__,'<elsewindow-xpra>','exec'));"
    "raise SystemExit(main(sys.argv[2:]))"
)


class HostError(RuntimeError):
    """One host cannot provide its Xpra; the message is safe to show."""


# Packages --------------------------------------------------------------------


def packages(role: str, architecture: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return the required and the optional packages of one role."""
    return REQUIRED_PACKAGES[role], (
        *OPTIONAL_PACKAGES[role],
        *HARDWARE_VIDEO_PACKAGES[architecture],
    )


def installed_packages() -> frozenset[str]:
    """Return every installed package name, with the names that they provide."""
    try:
        completed = subprocess.run(
            (
                DPKG_QUERY,
                "--show",
                "--showformat=${db:Status-Status}\\t${Package}\\t${Provides}\\n",
            ),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
            env=os.environ | {"LC_ALL": "C.UTF-8"},
        )
    except OSError as error:
        raise HostError(f"cannot read the package database: {error}") from error
    if completed.returncode:
        raise HostError("cannot read the package database")
    names: set[str] = set()
    for line in completed.stdout.decode("utf-8", errors="replace").splitlines():
        status, _separator, rest = line.partition("\t")
        package, _separator, provided = rest.partition("\t")
        if status == "installed":
            names.add(package)
            names.update(
                item.split()[0].partition(":")[0]
                for item in provided.split(",")
                if item.strip()
            )
    return frozenset(names)


def package_commands(
    names: tuple[str, ...], *, root: bool
) -> tuple[tuple[str, ...], ...]:
    """Return the commands that install packages and can remove none."""
    prefix = () if root else (SUDO, "--")
    apt = (*prefix, "/usr/bin/env", "DEBIAN_FRONTEND=noninteractive", APT_GET)
    return (
        (*apt, "update"),
        (*apt, "install", "--yes", "--no-remove", "--no-install-recommends", *names),
    )


def privilege() -> str:
    """Tell how this account can install packages, before anybody is asked to agree.

    ``sudo`` of Ubuntu refuses an account without rights at once. The one of Debian
    first asks any account for its password, so there only the groups tell.
    """
    if os.geteuid() == 0:
        return "root"
    if not os.access(SUDO, os.X_OK):
        return "none"
    install = package_commands((), root=False)[1]
    try:
        # It lists the rule for this command, and neither runs it nor asks anything.
        answer = subprocess.run(
            (SUDO, "--non-interactive", "--list", *install[1:]),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
            timeout=SUDO_TIMEOUT,
            env={**os.environ, "LC_ALL": "C"},
        )
        allowed, detail = answer.returncode == 0, answer.stderr
    except (OSError, subprocess.SubprocessError):
        allowed, detail = False, b""
    if allowed or b"authentication is required" in detail:
        return "sudo"
    if b"may not run sudo" in detail:
        return "denied"
    return "sudo" if ADMINISTRATORS & _groups() else "denied"


def _groups() -> frozenset[str]:
    names = set()
    for number in {os.getegid(), *os.getgroups()}:
        with suppress(KeyError):
            names.add(grp.getgrgid(number).gr_name)
    return frozenset(names)


# The executable --------------------------------------------------------------


def expand(directory: str) -> Path:
    """Resolve one ``~/`` or absolute directory in the account of this host."""
    path = Path(os.path.expanduser(directory))
    if not path.is_absolute():
        raise HostError(f"cannot resolve the directory {directory}")
    return path


def file_sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return _stream_sha256(stream, None)


def _stream_sha256(stream: IO[bytes], size: int | None) -> str:
    """Digest the next bytes of a stream, or all that follow."""
    digest = hashlib.sha256()
    while size is None or size > 0:
        block = stream.read(1024 * 1024 if size is None else min(size, 1024 * 1024))
        if not block:
            break
        digest.update(block)
        if size is not None:
            size -= len(block)
    return digest.hexdigest()


def _intact(path: Path, scie: Mapping[str, Any]) -> bool:
    """Compare the parts of a build with the digests in its own manifest."""
    with path.open("rb") as stream:
        for part in (scie.get("jump", {}), *scie["lift"].get("files", ())):
            # A part without a size of its own lies inside another one.
            if (
                "size" in part
                and "hash" in part
                and _stream_sha256(stream, part["size"]) != part["hash"]
            ):
                return False
    return True


def read_build(path: Path) -> dict[str, str] | None:
    """Identify an executable of the fork by its own bytes, without starting it."""
    try:
        if not path.is_file() or not os.access(path, os.R_OK | os.X_OK):
            return None
        with path.open("rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            stream.seek(max(0, size - MANIFEST_BYTES))
            tail = stream.read()
        scie = json.loads(tail[tail.rindex(MANIFEST_START) :])["scie"]
        match = BUILD_NAME.fullmatch(scie["lift"]["name"])
        if match is None or not _intact(path, scie):
            return None
        return {**match.groupdict(), "sha256": file_sha256(path)}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def host_system(os_release: Path = Path("/etc/os-release")) -> str | None:
    """Return the fork's name of this system, or None when it has no build."""
    values: dict[str, str] = {}
    try:
        for line in os_release.read_text(encoding="utf-8").splitlines():
            key, _separator, value = line.partition("=")
            values[key] = value.strip().strip("\"'")
    except (OSError, UnicodeError):
        return None
    return SYSTEMS.get((values.get("ID", ""), values.get("VERSION_ID", "")))


def state(role: str, directory: str) -> dict[str, Any]:
    """Describe this host: its system, its Xpra and the packages it lacks."""
    path = expand(directory) / EXECUTABLE_NAME
    system = host_system()
    architecture = MACHINES.get(os.uname().machine)
    missing: tuple[str, ...] = ()
    optional: tuple[str, ...] = ()
    if system is not None and architecture is not None:
        installed = installed_packages()
        missing, optional = (
            tuple(name for name in names if name not in installed)
            for names in packages(role, architecture)
        )
    return {
        "system": system,
        "architecture": architecture,
        "path": str(path),
        "present": os.path.lexists(path),
        "build": read_build(path),
        "missing": list(missing),
        "optional": list(optional),
    }


# Downloads -------------------------------------------------------------------


def safe_url(value: Any, hosts: frozenset[str]) -> str:
    """Accept only a plain HTTPS address on one of the named hosts."""
    parsed = urllib.parse.urlsplit(value) if isinstance(value, str) else None
    if (
        parsed is None
        or parsed.scheme != "https"
        or parsed.hostname not in hosts
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
    ):
        raise HostError("a release address is outside the allowed HTTPS hosts")
    return str(value)


class _RestrictedRedirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, hosts: frozenset[str]) -> None:
        self.hosts = hosts

    def redirect_request(
        self,
        request: urllib.request.Request,
        file_pointer: IO[bytes],
        code: int,
        message: str,
        headers: http.client.HTTPMessage,
        new_url: str,
    ) -> urllib.request.Request | None:
        safe_url(new_url, self.hosts)
        return super().redirect_request(
            request, file_pointer, code, message, headers, new_url
        )


def default_opener(
    hosts: frozenset[str] = DOWNLOAD_HOSTS,
) -> urllib.request.OpenerDirector:
    """Build a strict HTTPS opener whose redirects stay on the named hosts."""
    context = ssl.create_default_context()
    if os.path.isfile(SYSTEM_CERTIFICATES):
        context.load_verify_locations(SYSTEM_CERTIFICATES)
    return urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=context), _RestrictedRedirect(hosts)
    )


def is_transient(error: Exception) -> bool:
    """Tell a failure of the network from a refusal or a local fault."""
    if isinstance(error, urllib.error.HTTPError):
        return error.code in TRANSIENT_STATUSES
    if isinstance(error, urllib.error.URLError) and isinstance(error.reason, Exception):
        error = error.reason
    if isinstance(error, ssl.SSLCertVerificationError):
        return False
    return isinstance(
        error,
        (
            urllib.error.URLError,
            http.client.HTTPException,
            ConnectionError,
            TimeoutError,
            socket.gaierror,
            ssl.SSLError,
        ),
    )


def retry_transient(operation: Callable[[], Result]) -> Result:  # noqa: UP047
    """Repeat one read-only request a few times while only the network fails."""
    for attempt in range(1, HTTP_ATTEMPTS):
        try:
            return operation()
        except (OSError, http.client.HTTPException) as error:
            if not is_transient(error):
                raise
        time.sleep(HTTP_RETRY_SECONDS * 2 ** (attempt - 1))
    return operation()


def _nobody_waits() -> None:
    """Default check of a download: its caller is this process itself."""


def download(
    url: str,
    size: int,
    sha256: str,
    destination: Path,
    *,
    opener: urllib.request.OpenerDirector | None = None,
    check_caller: Callable[[], None] = _nobody_waits,
) -> None:
    """Download one exact file into a new private one, or leave nothing behind."""
    safe_url(url, DOWNLOAD_HOSTS)
    if (
        type(size) is not int
        or not 0 < size <= MAX_BUILD_BYTES
        or SHA256.fullmatch(sha256) is None
    ):
        raise HostError("the release file has an invalid size or digest")
    selected = opener or default_opener()
    request = urllib.request.Request(
        url, headers={"Accept": "application/octet-stream", "User-Agent": USER_AGENT}
    )
    name = url.rpartition("/")[2]
    try:
        retry_transient(
            lambda: _receive(
                request, size, sha256, destination, selected, check_caller, name
            )
        )
    except (OSError, ValueError, http.client.HTTPException) as error:
        raise HostError(f"cannot download {name}: {error}") from error


def _receive(
    request: urllib.request.Request,
    size: int,
    sha256: str,
    destination: Path,
    opener: urllib.request.OpenerDirector,
    check_caller: Callable[[], None],
    name: str,
) -> None:
    descriptor = os.open(
        destination,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o600,
    )
    complete = False
    try:
        output = os.fdopen(descriptor, "wb")
        with output, opener.open(request, timeout=HTTP_TIMEOUT) as response:
            safe_url(response.geturl(), DOWNLOAD_HOSTS)
            digest = hashlib.sha256()
            received = 0
            while block := response.read(1024 * 1024):
                check_caller()
                received += len(block)
                if received > size:
                    raise HostError(f"{name} is larger than its release says")
                digest.update(block)
                output.write(block)
            if received < size:
                raise ConnectionError(
                    f"the connection ended after {received} of {size} bytes"
                )
            if digest.hexdigest() != sha256:
                raise HostError(f"{name} does not match the digest of its release")
            output.flush()
            os.fsync(output.fileno())
        complete = True
    finally:
        if not complete:
            destination.unlink(missing_ok=True)


# Replacement -----------------------------------------------------------------


def caller_check() -> Callable[[], None]:
    """Return a check that fails once nobody reads this process's answer.

    A closed SSH channel does not signal a command without a terminal, so an
    interrupted session would otherwise leave its download running.
    """
    poller = select.poll()
    poller.register(sys.stdout.fileno(), 0)

    def check() -> None:
        if any(
            event & (select.POLLERR | select.POLLHUP) for _fd, event in poller.poll(0)
        ):
            raise HostError("the session that needed this Xpra ended")

    return check


@contextmanager
def locked(
    directory: Path, check_caller: Callable[[], None], seconds: float | None = None
) -> Iterator[None]:
    """Let one Elsewindow at a time change this directory's Xpra."""
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        deadline = time.monotonic() + (LOCK_SECONDS if seconds is None else seconds)
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                check_caller()
                if time.monotonic() >= deadline:
                    raise HostError(
                        "another Elsewindow is still installing Xpra; retry later"
                    ) from None
                time.sleep(0.2)
            except OSError:
                break  # a network file system without locks for directories
        # The caller may have given up while this process waited.
        check_caller()
        yield
    finally:
        os.close(descriptor)


def is_current(path: Path, sha256: str) -> bool:
    build = read_build(path)
    return build is not None and build["sha256"] == sha256


def stage(
    directory: str,
    asset: Mapping[str, Any],
    *,
    opener: urllib.request.OpenerDirector | None = None,
    check_caller: Callable[[], None] = _nobody_waits,
) -> dict[str, bool]:
    """Put the verified build beside its destination, which stays unchanged."""
    root = expand(directory)
    root.mkdir(mode=0o755, parents=True, exist_ok=True)
    destination, staged = root / EXECUTABLE_NAME, root / STAGED_NAME
    if destination.is_dir() and not destination.is_symlink():
        raise HostError(f"{destination} is a directory")
    with locked(root, check_caller):
        if is_current(destination, asset["sha256"]):
            return {"changed": False}
        if staged.is_symlink() or not is_current(staged, asset["sha256"]):
            staged.unlink(missing_ok=True)
            download(
                asset["url"],
                asset["size"],
                asset["sha256"],
                staged,
                opener=opener,
                check_caller=check_caller,
            )
            staged.chmod(0o700)
    return {"changed": True}


def commit(
    directory: str, sha256: str, *, check_caller: Callable[[], None] = _nobody_waits
) -> dict[str, bool]:
    """Publish the staged build atomically; a running Xpra keeps its files."""
    root = expand(directory)
    destination, staged = root / EXECUTABLE_NAME, root / STAGED_NAME
    with locked(root, check_caller, COMMIT_LOCK_SECONDS):
        if is_current(destination, sha256):
            staged.unlink(missing_ok=True)
            return {"changed": False}
        if staged.is_symlink() or not is_current(staged, sha256):
            raise HostError("another Elsewindow replaced the prepared Xpra; retry")
        check_caller()
        staged.replace(destination)
        descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    return {"changed": True}


def discard(directory: str, sha256: str) -> dict[str, bool]:
    """Remove a prepared build that will not be used."""
    root = expand(directory)
    staged = root / STAGED_NAME
    with suppress(FileNotFoundError), locked(root, _nobody_waits, COMMIT_LOCK_SECONDS):
        if is_current(staged, sha256):
            staged.unlink()
    return {"changed": False}


# The command -----------------------------------------------------------------


def command(action: str, request: Mapping[str, Any]) -> tuple[str, ...]:
    """Return the interpreter arguments that run one action on either host."""
    from importlib.resources import files  # the remote Python may lack it

    source = files("elsewindow").joinpath("xpra_host.py").read_bytes()
    return (
        "-I",
        "-c",
        LOADER,
        base64.b64encode(zlib.compress(source)).decode(),
        action,
        base64.b64encode(json.dumps(request).encode()).decode(),
    )


def perform(action: str, request: Mapping[str, Any]) -> dict[str, Any]:
    directory = request["directory"]
    if action == "state":
        return state(request["role"], directory)
    if action == "privilege":
        return {"privilege": privilege()}
    if action == "stage":
        return stage(directory, request["asset"], check_caller=caller_check())
    if action == "commit":
        return commit(directory, request["sha256"], check_caller=caller_check())
    if action == "discard":
        return discard(directory, request["sha256"])
    raise ValueError("unknown action")


def describe(error: OSError) -> str:
    return f"{error.strerror or type(error).__name__}: {error.filename or ''}".strip(
        ": "
    )


def main(arguments: list[str]) -> int:
    action, encoded = arguments
    # An ended session must not leave half a download behind.
    for selected in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
        signal.signal(selected, lambda number, _frame: sys.exit(128 + number))
    try:
        result = perform(action, json.loads(base64.b64decode(encoded, validate=True)))
    except HostError as error:
        result = {"error": str(error)}
    except OSError as error:
        result = {"error": describe(error)}
    print(json.dumps(result), flush=True)
    return int("error" in result)
