# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""One host's Xpra: identity, packages, downloads and replacement."""

from __future__ import annotations

import ast
import base64
import fcntl
import hashlib
import http.client
import io
import json
import os
import ssl
import subprocess
import sys
import urllib.error
import urllib.request
from email.message import Message
from pathlib import Path
from typing import Any, Self

import pytest

from elsewindow import xpra_host
from tests.session_fixtures import supported_host, write_build

URL = "https://github.com/kogeler/xpra/releases/download/tag/xpra"
SERVED = "https://release-assets.githubusercontent.com/asset"


class Response(io.BytesIO):
    def __init__(self, value: bytes, url: str) -> None:
        super().__init__(value)
        self._url = url

    def geturl(self) -> str:
        return self._url

    def __enter__(self) -> Self:
        return self


class Opener:
    """Fail with each given error, or cut the answer short, before succeeding."""

    def __init__(
        self,
        value: bytes,
        failures: tuple[Exception | int, ...] = (),
        url: str = SERVED,
    ) -> None:
        self.value = value
        self.failures = list(failures)
        self.url = url
        self.requests = 0

    def open(self, _request: object, *, timeout: float) -> Response:
        assert timeout == xpra_host.HTTP_TIMEOUT
        self.requests += 1
        value = self.value
        if self.failures:
            failure = self.failures.pop(0)
            if isinstance(failure, Exception):
                raise failure
            value = value[:failure]
        return Response(value, self.url)


def http_error(status: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(URL, status, "x", Message(), None)


def fetch(opener: Opener, destination: Path, sha256: str | None = None) -> None:
    xpra_host.download(
        URL,
        len(opener.value),
        sha256 or hashlib.sha256(opener.value).hexdigest(),
        destination,
        opener=opener,  # type: ignore[arg-type]
    )


def asset(content: bytes) -> dict[str, Any]:
    return {
        "url": URL,
        "size": len(content),
        "sha256": hashlib.sha256(content).hexdigest(),
    }


# Identity ----------------------------------------------------------------------


def test_a_build_is_identified_by_its_own_bytes(tmp_path: Path) -> None:
    path = tmp_path / "xpra"
    content = write_build(path, "8.0-r44374-7", "ubuntu-26.04", "arm64")
    assert xpra_host.read_build(path) == {
        "version": "8.0-r44374-7",
        "system": "ubuntu-26.04",
        "architecture": "arm64",
        "sha256": hashlib.sha256(content).hexdigest(),
    }


def test_a_build_with_damaged_parts_is_no_build(tmp_path: Path) -> None:
    path = tmp_path / "xpra"
    launcher, payload = b"launcher", b"payload" * 100
    scie = {
        "jump": {
            "size": len(launcher),
            "hash": hashlib.sha256(launcher).hexdigest(),
        },
        "lift": {
            "name": "xpra-8.0-r1-1-debian-13-amd64",
            "files": [
                {"name": "inner", "hash": "0" * 64},
                {
                    "name": "payload",
                    "size": len(payload),
                    "hash": hashlib.sha256(payload).hexdigest(),
                },
            ],
        },
    }
    manifest = json.dumps({"scie": scie}, separators=(",", ":")).encode()
    path.write_bytes(launcher + payload + manifest)
    path.chmod(0o700)
    build = xpra_host.read_build(path)
    assert build is not None and build["version"] == "8.0-r1-1"
    for damaged in (launcher + b"P" + payload[1:], b"L" + launcher[1:] + payload):
        path.write_bytes(damaged + manifest)
        assert xpra_host.read_build(path) is None


def test_an_old_python_can_compile_the_source() -> None:
    source = Path(xpra_host.__file__).read_text(encoding="utf-8")
    ast.parse(source, feature_version=(3, 8))


def test_other_files_are_no_build(tmp_path: Path) -> None:
    path = tmp_path / "xpra"
    assert xpra_host.read_build(path) is None
    path.mkdir()
    assert xpra_host.read_build(path) is None
    path.rmdir()
    for content in (
        b"",
        b"#!/bin/sh\nexec python3 -m xpra\n",
        b'x{"scie":',
        b'x{"scie":{"lift":{"name":"other-1.0"}}}',
        b'x{"scie":{"lift":{"name":7}}}',
        b'x{"scie":[]}',
    ):
        path.write_bytes(content)
        path.chmod(0o755)
        assert xpra_host.read_build(path) is None
    write_build(path)
    path.chmod(0o600)
    assert xpra_host.read_build(path) is None


@pytest.mark.parametrize(
    ("content", "system"),
    (
        ('ID=debian\nVERSION_ID="13"\n', "debian-13"),
        ("NAME='Ubuntu'\nID=ubuntu\nVERSION_ID=\"26.04\"\n", "ubuntu-26.04"),
        ('ID=ubuntu\nVERSION_ID="24.04"\n', None),
        ('ID=linuxmint\nID_LIKE=debian\nVERSION_ID="13"\n', None),
        ("ID=debian\n", None),
    ),
)
def test_only_systems_with_a_build_are_named(
    content: str, system: str | None, tmp_path: Path
) -> None:
    release = tmp_path / "os-release"
    release.write_text(content, encoding="utf-8")
    assert xpra_host.host_system(release) == system
    assert xpra_host.host_system(tmp_path / "missing") is None


# Packages ----------------------------------------------------------------------


def test_provided_names_count_as_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    output = (
        "installed\tlibegl1\t\n"
        "installed\tlibturbojpeg0t64\tlibturbojpeg0 (= 1:2), other:any\n"
        "config-files\tlibgl1\t\n"
    )
    monkeypatch.setattr(
        xpra_host.subprocess,
        "run",
        lambda *args, **_options: subprocess.CompletedProcess(
            args, 0, output.encode(), b""
        ),
    )
    installed = xpra_host.installed_packages()
    assert {"libegl1", "libturbojpeg0", "libturbojpeg0t64", "other"} == installed


def test_an_unreadable_package_database_is_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(xpra_host, "DPKG_QUERY", "/bin/false")
    with pytest.raises(xpra_host.HostError, match="package database"):
        xpra_host.installed_packages()
    monkeypatch.setattr(xpra_host, "DPKG_QUERY", "/nonexistent/dpkg-query")
    with pytest.raises(xpra_host.HostError, match="package database"):
        xpra_host.installed_packages()


def test_package_commands_never_remove_and_use_sudo_only_for_an_account() -> None:
    for root in (True, False):
        update, install = xpra_host.package_commands(("libgl1",), root=root)
        assert (update[0] == xpra_host.SUDO) is not root
        assert update[-1] == "update"
        assert {"--no-remove", "--yes"} <= set(install)
        assert install[-1] == "libgl1"


@pytest.mark.parametrize(
    ("answer", "groups", "expected"),
    [
        ("exit 0", (), "sudo"),
        # sudo-rs knows the rules of an account before it asks for a password.
        ("echo 'sudo: interactive authentication is required' >&2; exit 1", (), "sudo"),
        ("echo 'sudo: Sorry, user x may not run sudo on y.' >&2; exit 1", (), "denied"),
        # The original asks everybody first, so that only the groups can tell.
        ("echo 'sudo: a password is required' >&2; exit 1", ("sudo",), "sudo"),
        ("echo 'sudo: a password is required' >&2; exit 1", ("users",), "denied"),
        ("exec sleep 60", ("users",), "denied"),
        ("exec sleep 60", ("sudo",), "sudo"),
    ],
)
def test_the_right_to_use_sudo_is_known_before_a_question(
    answer: str,
    groups: tuple[str, ...],
    expected: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called = tmp_path / "called"
    sudo = tmp_path / "sudo"
    sudo.write_text(f'#!/bin/sh\necho "$@" > {called}\n{answer}\n', encoding="utf-8")
    sudo.chmod(0o755)
    monkeypatch.setattr(xpra_host, "SUDO", str(sudo))
    monkeypatch.setattr(xpra_host, "SUDO_TIMEOUT", 0.5)
    monkeypatch.setattr(xpra_host.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(xpra_host, "_groups", lambda: frozenset(groups))
    request = {"directory": "~/bin"}
    assert xpra_host.perform("privilege", request) == {"privilege": expected}
    # It only asks about the command, and can neither run it nor wait for a password.
    assert {"--non-interactive", "--list"} <= set(called.read_text().split())


def test_root_and_a_host_without_sudo_need_no_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(xpra_host, "SUDO", str(tmp_path / "absent"))
    for user, expected in ((0, "root"), (1000, "none")):
        monkeypatch.setattr(xpra_host.os, "geteuid", lambda user=user: user)
        assert xpra_host.privilege() == expected
    assert xpra_host._groups()


def test_the_state_describes_the_whole_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    supported_host(monkeypatch, missing=("libgles2", "libyuv0", "libgl1"))
    server = xpra_host.state("server", "~/bin")
    assert (server["system"], server["architecture"]) == ("debian-13", "amd64")
    assert server["path"] == str(tmp_path / "bin/xpra")
    assert (server["present"], server["build"]) == (False, None)
    # Each role names only its own packages.
    assert (server["missing"], server["optional"]) == (["libgles2"], ["libyuv0"])
    assert xpra_host.state("client", "~/bin")["missing"] == ["libgl1"]
    write_build(tmp_path / "bin/xpra", "9.0-r1-1")
    server = xpra_host.state("server", "~/bin")
    assert server["present"] and server["build"]["version"] == "9.0-r1-1"


def test_an_unknown_system_is_described_without_its_packages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    supported_host(monkeypatch)
    monkeypatch.setattr(xpra_host, "host_system", lambda: None)
    monkeypatch.setattr(
        xpra_host, "installed_packages", lambda: pytest.fail("not our system")
    )
    state = xpra_host.state("client", str(tmp_path))
    assert (state["system"], state["missing"], state["optional"]) == (None, [], [])


# Downloads ---------------------------------------------------------------------


def test_a_download_is_private_and_exact(tmp_path: Path) -> None:
    destination = tmp_path / "xpra"
    fetch(Opener(b"build"), destination)
    assert destination.read_bytes() == b"build"
    assert destination.stat().st_mode & 0o777 == 0o600


def test_a_download_survives_a_failing_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pauses: list[float] = []
    monkeypatch.setattr(xpra_host.time, "sleep", pauses.append)
    opener = Opener(
        b"build",
        (urllib.error.URLError(ConnectionResetError("reset")), http_error(503), 2),
    )
    fetch(opener, tmp_path / "xpra")
    assert (tmp_path / "xpra").read_bytes() == b"build"
    assert opener.requests == 4
    assert pauses == sorted(pauses) and len(pauses) == 3


@pytest.mark.parametrize(
    ("failure", "requests"),
    (
        (TimeoutError("timed out"), xpra_host.HTTP_ATTEMPTS),
        (http.client.IncompleteRead(b""), xpra_host.HTTP_ATTEMPTS),
        (http_error(404), 1),
        (OSError(28, "No space left on device"), 1),
        (urllib.error.URLError(ssl.SSLCertVerificationError("untrusted")), 1),
    ),
)
def test_only_network_failures_are_repeated_and_all_are_named(
    failure: Exception, requests: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(xpra_host.time, "sleep", lambda _seconds: None)
    opener = Opener(b"build", (failure,) * 10)
    with pytest.raises(xpra_host.HostError) as raised:
        fetch(opener, tmp_path / "xpra")
    assert str(failure) in str(raised.value)
    assert opener.requests == requests
    assert not (tmp_path / "xpra").exists()


def test_wrong_content_is_refused_at_once(tmp_path: Path) -> None:
    destination = tmp_path / "xpra"
    opener = Opener(b"build")
    with pytest.raises(xpra_host.HostError, match="digest"):
        fetch(opener, destination, "0" * 64)
    with pytest.raises(xpra_host.HostError, match="larger"):
        xpra_host.download(URL, 2, "0" * 64, destination, opener=opener)  # type: ignore[arg-type]
    with pytest.raises(xpra_host.HostError, match="invalid size or digest"):
        xpra_host.download(URL, 0, "0" * 64, destination)
    assert opener.requests == 2
    assert not destination.exists()


def test_addresses_never_leave_https_and_the_known_hosts(tmp_path: Path) -> None:
    for url in (
        "http://github.com/x",
        "https://example.invalid/x",
        "https://user@github.com/x",
        "https://github.com/x#part",
        None,
    ):
        with pytest.raises(xpra_host.HostError, match="allowed HTTPS hosts"):
            xpra_host.safe_url(url, xpra_host.DOWNLOAD_HOSTS)
    with pytest.raises(xpra_host.HostError, match="allowed HTTPS hosts"):
        fetch(Opener(b"build", url="https://example.invalid/x"), tmp_path / "xpra")
    handler = xpra_host._RestrictedRedirect(frozenset({"api.github.com"}))
    # A download host is no place for the token of an API request.
    for url in ("https://example.invalid/x", "https://github.com/x"):
        with pytest.raises(xpra_host.HostError):
            handler.redirect_request(None, None, 302, "", None, url)  # type: ignore[arg-type]
    request = urllib.request.Request("https://api.github.com/repos/a/b")
    moved = "https://api.github.com/repositories/1"
    followed = handler.redirect_request(request, None, 301, "", Message(), moved)  # type: ignore[arg-type]
    assert followed is not None and followed.full_url == moved


# Replacement -------------------------------------------------------------------


def test_a_build_is_prepared_first_and_replaces_the_file_only_on_commit(
    tmp_path: Path,
) -> None:
    root = tmp_path / "new/bin"
    old = write_build(root / "xpra", "7.0-r1-1")
    new = write_build(tmp_path / "source", "8.0-r1-1")
    request = asset(new)
    opener = Opener(new)

    assert xpra_host.stage(str(root), request, opener=opener) == {"changed": True}  # type: ignore[arg-type]
    assert (root / "xpra").read_bytes() == old
    # A complete preparation is not downloaded twice.
    assert xpra_host.stage(str(root), request, opener=opener) == {"changed": True}  # type: ignore[arg-type]
    assert opener.requests == 1

    running = (root / "xpra").open("rb")
    assert xpra_host.commit(str(root), request["sha256"]) == {"changed": True}
    assert (root / "xpra").read_bytes() == new
    assert (root / "xpra").stat().st_mode & 0o777 == 0o700
    assert running.read() == old
    running.close()
    assert [path.name for path in root.iterdir()] == ["xpra"]

    inode = (root / "xpra").stat().st_ino
    assert xpra_host.stage(str(root), request, opener=opener) == {"changed": False}  # type: ignore[arg-type]
    assert xpra_host.commit(str(root), request["sha256"]) == {"changed": False}
    assert ((root / "xpra").stat().st_ino, opener.requests) == (inode, 1)


def test_a_new_directory_is_created_and_a_link_is_replaced_not_followed(
    tmp_path: Path,
) -> None:
    content = write_build(tmp_path / "source")
    target = tmp_path / "elsewhere"
    target.write_bytes(b"someone else's file")
    root = tmp_path / "a/b"
    root.mkdir(parents=True)
    (root / "xpra").symlink_to(target)
    (root / xpra_host.STAGED_NAME).symlink_to(target)
    xpra_host.stage(str(root), asset(content), opener=Opener(content))  # type: ignore[arg-type]
    xpra_host.commit(str(root), asset(content)["sha256"])
    assert target.read_bytes() == b"someone else's file"
    assert not (root / "xpra").is_symlink()


def test_a_directory_in_the_place_of_xpra_is_refused(tmp_path: Path) -> None:
    (tmp_path / "xpra").mkdir()
    with pytest.raises(xpra_host.HostError, match="is a directory"):
        xpra_host.stage(str(tmp_path), asset(b"build"))


def test_an_unusable_preparation_is_neither_published_nor_kept(tmp_path: Path) -> None:
    content = write_build(tmp_path / "source")
    sha256 = asset(content)["sha256"]
    write_build(tmp_path / xpra_host.STAGED_NAME, "9.0-r1-1")
    with pytest.raises(xpra_host.HostError, match="retry"):
        xpra_host.commit(str(tmp_path), sha256)
    # Another Elsewindow's preparation is not ours to remove.
    xpra_host.discard(str(tmp_path), sha256)
    assert (tmp_path / xpra_host.STAGED_NAME).exists()
    write_build(tmp_path / xpra_host.STAGED_NAME)
    xpra_host.discard(str(tmp_path), sha256)
    assert not (tmp_path / xpra_host.STAGED_NAME).exists()
    xpra_host.discard(str(tmp_path / "missing"), sha256)


def test_only_one_elsewindow_changes_a_directory_at_a_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(xpra_host, "LOCK_SECONDS", 0.0)
    holder = os.open(tmp_path, os.O_RDONLY)
    try:
        fcntl.flock(holder, fcntl.LOCK_EX)
        with pytest.raises(xpra_host.HostError, match="another Elsewindow"):
            xpra_host.stage(str(tmp_path), asset(b"build"))
    finally:
        os.close(holder)


def test_nothing_is_replaced_for_a_client_that_gave_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    content = write_build(tmp_path / xpra_host.STAGED_NAME)
    sha256 = asset(content)["sha256"]

    def gone() -> None:
        raise xpra_host.HostError("ended")

    with pytest.raises(xpra_host.HostError, match="ended"):
        xpra_host.commit(str(tmp_path), sha256, check_caller=gone)
    monkeypatch.setattr(xpra_host, "COMMIT_LOCK_SECONDS", 0.0)
    holder = os.open(tmp_path, os.O_RDONLY)
    try:
        fcntl.flock(holder, fcntl.LOCK_EX)
        for action in (xpra_host.commit, xpra_host.discard):
            with pytest.raises(xpra_host.HostError, match="another Elsewindow"):
                action(str(tmp_path), sha256)
    finally:
        os.close(holder)
    assert not (tmp_path / "xpra").exists()


def test_a_download_ends_when_nobody_waits_for_it(tmp_path: Path) -> None:
    def gone() -> None:
        raise xpra_host.HostError("ended")

    with pytest.raises(xpra_host.HostError, match="ended"):
        xpra_host.stage(
            str(tmp_path),
            asset(b"build"),
            opener=Opener(b"build"),  # type: ignore[arg-type]
            check_caller=gone,
        )
    assert list(tmp_path.iterdir()) == []


def test_a_closed_answer_channel_is_noticed(monkeypatch: pytest.MonkeyPatch) -> None:
    reader, writer = os.pipe()
    with os.fdopen(writer, "wb") as stream:
        monkeypatch.setattr(xpra_host.sys, "stdout", stream)
        check = xpra_host.caller_check()
        check()
        os.close(reader)
        with pytest.raises(xpra_host.HostError, match="ended"):
            check()


# The command -------------------------------------------------------------------


def run_action(action: str, **request: Any) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        (sys.executable, *xpra_host.command(action, request)),
        capture_output=True,
        check=False,
    )


def test_the_source_runs_alone_and_reports_errors_as_data(tmp_path: Path) -> None:
    content = write_build(tmp_path / xpra_host.STAGED_NAME)
    sha256 = asset(content)["sha256"]
    done = run_action("commit", directory=str(tmp_path), sha256=sha256)
    assert (done.returncode, json.loads(done.stdout)) == (0, {"changed": True})
    failed = run_action("commit", directory=str(tmp_path), sha256="0" * 64)
    assert failed.returncode == 1
    assert "retry" in json.loads(failed.stdout)["error"]
    missing = run_action("commit", directory=str(tmp_path / "no"), sha256=sha256)
    assert "No such file" in json.loads(missing.stdout)["error"]
    assert not (done.stderr or failed.stderr or missing.stderr)


def test_the_request_is_one_argument_without_shell_characters() -> None:
    encoded = xpra_host.command("state", {"directory": "~/a", "role": "client"})[-1]
    assert json.loads(base64.b64decode(encoded))["directory"] == "~/a"
