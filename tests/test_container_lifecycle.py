# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Creation, start, stop and removal of containers, on stand-ins for the runtimes."""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from ssh_wrapper.errors import SSHError

from elsewindow import container_guard
from elsewindow.container import DOCKER, LXC, PODMAN, ContainerMaster, ContainerSpec
from elsewindow.container_options import (
    create_argv,
    new_marks,
    validate_image,
    validate_option,
)
from tests.container_fixtures import (
    RUNTIMES,
    Runtimes,
    eventually,
    install_runtimes,
)

TEMPORARY = {"temporary": "yes", "owner": str(os.getuid())}


@pytest.fixture
def runtimes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Runtimes:
    monkeypatch.setattr("elsewindow.container.WAIT_FOR_SYSTEM", "true")
    return install_runtimes(tmp_path, monkeypatch)


class Session:
    """One session's use of a container, with everything that it says."""

    def __init__(
        self,
        runtime: str,
        name: str | None,
        *,
        image: str | None = None,
        remove: bool = False,
        options: tuple[str, ...] = (),
        persistent: bool = False,
    ) -> None:
        self.said: list[str] = []
        self.master = ContainerMaster(
            ContainerSpec(
                runtime, name, "app", image=image, remove=remove, options=options
            ),
            connect_timeout=10,
            persistent=persistent,
            say=self.said.append,
        )

    async def start(self, *, application: bool = True) -> None:
        try:
            await self.master.start()
        except BaseException:
            await self.master.close()
            raise
        if application:
            self.master.application_started()

    async def close(self) -> None:
        await self.master.close()

    def once(self, *, application: bool = True) -> None:
        async def run() -> None:
            await self.start(application=application)
            await self.close()

        asyncio.run(run())

    def refused(self) -> SSHError:
        with pytest.raises(SSHError) as caught:
            self.once()
        return caught.value


def status(runtimes: Runtimes, runtime: str, name: str = "box") -> str | None:
    entry = runtimes.get(runtime, name)
    return None if entry is None else entry["status"]


@pytest.mark.parametrize("runtime", RUNTIMES)
def test_a_running_container_stays_untouched(runtime: str, runtimes: Runtimes) -> None:
    before = runtimes.get(runtime, "box")
    session = Session(runtime, "box")
    session.once()
    assert runtimes.get(runtime, "box") == before
    assert session.said == []


@pytest.mark.parametrize("runtime", RUNTIMES)
@pytest.mark.parametrize("application", [True, False])
def test_a_stopped_container_is_started_and_stopped_again(
    runtime: str, application: bool, runtimes: Runtimes
) -> None:
    runtimes.put(runtime, "box", status="exited")
    session = Session(runtime, "box")
    session.once(application=application)
    assert status(runtimes, runtime) == "exited"
    assert "start" in runtimes.calls()
    assert [text.split()[0] for text in session.said] == ["started", "stopped"]


@pytest.mark.parametrize("runtime", RUNTIMES)
def test_a_new_container_is_kept_stopped_or_removed(
    runtime: str, runtimes: Runtimes
) -> None:
    session = Session(runtime, "new", image="debian")
    session.once()
    assert status(runtimes, runtime, "new") == "exited"
    assert f"--{runtime} new" in session.said[-1]
    # Later it is an ordinary stopped container.
    Session(runtime, "new").once()
    assert status(runtimes, runtime, "new") == "exited"

    session = Session(runtime, "other", image="debian", remove=True)
    session.once()
    assert status(runtimes, runtime, "other") is None
    assert session.said[-1].startswith("removed")


@pytest.mark.parametrize("runtime", RUNTIMES)
@pytest.mark.parametrize("remove", [True, False])
def test_a_new_container_without_an_application_is_removed(
    runtime: str, remove: bool, runtimes: Runtimes
) -> None:
    Session(runtime, "new", image="debian", remove=remove).once(application=False)
    assert runtimes.names(runtime) == ["box"]


@pytest.mark.parametrize("runtime", RUNTIMES)
def test_each_start_without_a_name_makes_another_container(
    runtime: str, runtimes: Runtimes
) -> None:
    for _attempt in range(2):
        session = Session(runtime, None, image="debian")
        session.once()
        assert session.master.name in session.said[-1]
    names = [name for name in runtimes.names(runtime) if name != "box"]
    assert len(names) == 2
    assert all(name.startswith("elsewindow-") for name in names)


@pytest.mark.parametrize("runtime", RUNTIMES)
@pytest.mark.parametrize("state", ["running", "exited", "paused"])
@pytest.mark.parametrize("remove", [True, False])
def test_a_taken_name_is_never_created_again(
    runtime: str, state: str, remove: bool, runtimes: Runtimes
) -> None:
    # Even one of Elsewindow's own.
    runtimes.put(runtime, "box", status=state, marks={"session": "a", "owner": "1"})
    before = runtimes.get(runtime, "box")
    error = Session(runtime, "box", image="debian", remove=remove).refused()
    assert error.code == "container_exists"
    assert runtimes.get(runtime, "box") == before


@pytest.mark.parametrize("runtime", [PODMAN, DOCKER])
def test_a_part_of_an_identity_is_no_taken_name(
    runtime: str, runtimes: Runtimes
) -> None:
    runtimes.put(runtime, "box", id="abc" + "0" * 61)
    Session(runtime, "abc", image="debian").once()
    assert sorted(runtimes.names(runtime)) == ["abc", "box"]


@pytest.mark.parametrize(
    ("fields", "code", "text"),
    [
        ({"status": "paused"}, "container_unavailable", "state is"),
        (
            {"status": "exited", "temporary": True},
            "container_unavailable",
            "would be removed",
        ),
    ],
)
@pytest.mark.parametrize("runtime", RUNTIMES)
def test_some_containers_are_not_started(
    runtime: str, fields: dict[str, object], code: str, text: str, runtimes: Runtimes
) -> None:
    runtimes.put(runtime, "box", **fields)
    before = runtimes.get(runtime, "box")
    error = Session(runtime, "box").refused()
    assert error.code == code and text in error.message
    assert runtimes.get(runtime, "box") == before


@pytest.mark.parametrize("runtime", RUNTIMES)
def test_persistence_needs_a_container_that_runs_by_itself(
    runtime: str, runtimes: Runtimes
) -> None:
    Session(runtime, "box", persistent=True).once()
    runtimes.put(runtime, "box", status="exited")
    error = Session(runtime, "box", persistent=True).refused()
    assert error.code == "container_persistence_refused"
    assert status(runtimes, runtime) == "exited"

    async def run() -> None:
        owner = Session(runtime, "box")
        await owner.start()
        with pytest.raises(SSHError, match="another Elsewindow session"):
            await Session(runtime, "box", persistent=True).start()
        await owner.close()

    asyncio.run(run())
    assert status(runtimes, runtime) == "exited"


def test_without_a_private_directory_only_running_containers_work(
    runtimes: Runtimes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("XDG_RUNTIME_DIR")
    Session(PODMAN, "box").once()
    runtimes.put(PODMAN, "box", status="exited")
    for session in (
        Session(PODMAN, "box"),
        Session(PODMAN, "new", image="debian"),
    ):
        assert "XDG_RUNTIME_DIR" in session.refused().message
    assert runtimes.names(PODMAN) == ["box"]


@pytest.mark.parametrize("runtime", RUNTIMES)
def test_the_container_stops_after_its_last_session(
    runtime: str, runtimes: Runtimes
) -> None:
    runtimes.put(runtime, "box", status="exited")

    async def run() -> None:
        owner, guest = Session(runtime, "box"), Session(runtime, "box")
        await owner.start()
        await guest.start()
        assert guest.said == []
        await owner.close()
        assert "still used" in owner.said[-1]
        await asyncio.sleep(0.7)
        assert status(runtimes, runtime) == "running"
        # Somebody can even join now, and the guard goes on waiting.
        third = Session(runtime, "box")
        await third.start()
        await guest.close()
        await asyncio.sleep(0.5)
        assert status(runtimes, runtime) == "running"
        await third.close()

    asyncio.run(run())
    # The guard of the first session outlives its event loop.
    eventually(lambda: status(runtimes, runtime) == "exited")


def test_sessions_that_start_together_start_it_once(runtimes: Runtimes) -> None:
    runtimes.put(DOCKER, "box", status="exited")

    async def run() -> None:
        sessions = [Session(DOCKER, "box") for _number in range(4)]
        await asyncio.gather(*(session.start() for session in sessions))
        assert runtimes.calls().count("start") == 1
        await asyncio.gather(*(session.close() for session in sessions))

    asyncio.run(run())
    eventually(lambda: status(runtimes, DOCKER) == "exited")
    assert runtimes.calls().count("stop") == 1


def test_a_container_that_somebody_restarted_is_left_alone(runtimes: Runtimes) -> None:
    runtimes.put(LXC, "box", status="exited")

    async def run() -> None:
        session = Session(LXC, "box")
        await session.start()
        entry = runtimes.get(LXC, "box")
        assert entry is not None
        runtimes.put(LXC, **entry | {"started": "later"})
        await session.close()
        assert session.said[1:] == []

    asyncio.run(run())
    assert status(runtimes, LXC) == "running"


def test_a_later_container_of_the_same_name_is_left_alone(runtimes: Runtimes) -> None:
    async def run() -> None:
        session = Session(PODMAN, "new", image="debian", remove=True)
        await session.start()
        runtimes.put(PODMAN, "new")
        await session.close()

    asyncio.run(run())
    assert status(runtimes, PODMAN, "new") == "running"


@pytest.mark.parametrize(
    ("mark", "code", "text"),
    [
        ("ends-at-once", "container_start_failed", "ended at once"),
        ("denied", "container_unavailable", "equivalent to root"),
    ],
)
def test_a_failed_start_is_explained(
    mark: str, code: str, text: str, runtimes: Runtimes
) -> None:
    runtimes.mark(mark)
    error = Session(DOCKER, "new", image="debian").refused()
    assert error.code == code and text in error.message
    assert runtimes.names(DOCKER) == ["box"]


@pytest.mark.parametrize("runtime", RUNTIMES)
def test_a_failed_creation_shows_the_message_of_the_runtime(
    runtime: str, runtimes: Runtimes, capfd: pytest.CaptureFixture[str]
) -> None:
    error = Session(
        runtime, "new", image="missing", options=("--secret=value",)
    ).refused()
    assert error.code == "container_create_failed" and "value" not in error.message
    assert "no such image" in capfd.readouterr().err
    assert runtimes.names(runtime) == ["box"]


def test_a_start_that_fails_keeps_the_options_out_of_the_journal(
    runtimes: Runtimes, capfd: pytest.CaptureFixture[str]
) -> None:
    runtimes.mark("no-start")
    error = Session(DOCKER, "new", image="debian").refused()
    assert error.code == "container_start_failed" and "secret" not in error.message
    assert "/secret/place" in capfd.readouterr().err
    assert runtimes.names(DOCKER) == ["box"]
    # Without options of this session the reason itself is the better message.
    runtimes.put(DOCKER, "box", status="exited")
    assert "/secret/place" in Session(DOCKER, "box").refused().message


def test_a_container_that_does_not_stop_is_named(runtimes: Runtimes) -> None:
    runtimes.put(DOCKER, "box", status="exited")

    async def run() -> None:
        session = Session(DOCKER, "box")
        await session.start()
        runtimes.mark("stuck")
        await session.close()
        assert "cannot stop" in session.said[-1]
        assert "docker stop box" in session.said[-1]

    asyncio.run(run())


@pytest.mark.parametrize("runtime", RUNTIMES)
def test_only_abandoned_temporary_containers_are_removed(
    runtime: str, runtimes: Runtimes
) -> None:
    mine = {"session": "0" * 32, **TEMPORARY}
    gone = {"status": "exited", "temporary": True}
    runtimes.put(runtime, "abandoned", marks=mine, **gone)
    kept = {
        "runs": {"marks": mine, "temporary": True},
        "foreign": {"marks": mine | {"owner": "1"}, **gone},
        "permanent": {"marks": mine | {"temporary": "no"}, **gone},
        "copied": {"marks": mine, "status": "exited"},
        "plain": gone,
    }
    for name, fields in kept.items():
        runtimes.put(runtime, name, **fields)
    Session(runtime, "box").once()
    assert "abandoned" in runtimes.names(runtime)
    Session(runtime, "new", image="debian").once()
    assert sorted(runtimes.names(runtime)) == sorted([*kept, "box", "new"])


KILLED = """
import asyncio, os, signal, sys
from elsewindow import container
from tests.test_container_lifecycle import Session
container.WAIT_FOR_SYSTEM = "true"
runtime, name, image, remove, when = sys.argv[1:]
session = Session(runtime, name, image=image or None, remove=remove == "yes")
def end(*_arguments):
    os.kill(os.getpid(), signal.SIGKILL)
async def run():
    if when == "creating":
        asyncio.get_running_loop().call_later(0.1, watch)
    if when == "entered":
        session.master._open_account = lambda _user: end()
    await session.start(application=when == "used")
    end()
def watch():
    if os.path.exists(os.environ["FAKE_HOME"] + "/pulling"):
        end()
    asyncio.get_running_loop().call_later(0.02, watch)
asyncio.run(run())
"""


@pytest.mark.parametrize("runtime", RUNTIMES)
@pytest.mark.parametrize(
    ("image", "remove", "when", "left"),
    [
        ("", "no", "entered", "exited"),
        ("", "no", "used", "exited"),
        ("debian", "no", "entered", None),
        ("debian", "no", "used", "exited"),
        ("debian", "yes", "entered", None),
        ("debian", "yes", "used", None),
        ("slow", "yes", "creating", None),
    ],
)
def test_a_killed_program_still_leaves_everything_as_it_was(
    runtime: str,
    image: str,
    remove: str,
    when: str,
    left: str | None,
    runtimes: Runtimes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    name = "new" if image else "box"
    if not image:
        runtimes.put(runtime, "box", status="exited")
    done = subprocess.run(
        [sys.executable, "-c", KILLED, runtime, name, image, remove, when],
        start_new_session=True,
        stderr=subprocess.DEVNULL,
        timeout=30,
        check=False,
    )
    assert done.returncode == -signal.SIGKILL
    eventually(lambda: not guards(runtimes))
    assert status(runtimes, runtime, name) == left


def guards(runtimes: Runtimes) -> list[int]:
    """Find this test's guards by its own home in their environment."""
    found = []
    mark = f"FAKE_HOME={runtimes.home}".encode()
    for path in Path("/proc").glob("[0-9]*"):
        try:
            if b"elsewindow-guard" in (path / "cmdline").read_bytes() and mark in (
                path / "environ"
            ).read_bytes().split(b"\0"):
                found.append(int(path.name))
        except OSError:
            continue
    return found


def test_an_interrupted_creation_ends_soon(runtimes: Runtimes) -> None:
    async def run() -> None:
        session = Session(DOCKER, "new", image="slow", remove=True)
        task = asyncio.create_task(session.start())
        while not (runtimes.home / "pulling").exists():
            await asyncio.sleep(0.02)
        started = time.monotonic()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert time.monotonic() - started < container_guard.LATE_CREATION + 5

    asyncio.run(run())
    assert runtimes.names(DOCKER) == ["box"]


# Options -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "option",
    [
        *("-v", "-itd", "--", "", "memory=4g", "--Memory=4g", "--memory 4g", "---x=1"),
        *("--name=x", "--rm", "--rm=false", "--restart=always", "--entrypoint=sh"),
        *("--init", "--user=root", "--workdir=/", "--pod=x", "--ephemeral", "--vm"),
        *("--label=elsewindow.session=x", "--label-file=x", "--url=x", "--target=x"),
        *("--config=user.elsewindow.owner=1", "--config=boot.autostart=true", "--help"),
        "--env=A=\0",
    ],
)
def test_options_that_elsewindow_decides_are_refused(option: str) -> None:
    with pytest.raises(ValueError):
        validate_option(option)


@pytest.mark.parametrize(
    "option",
    [
        *("--memory=4g", "--gpus=all", "--volume=/a:/b:ro", "--env=A=1", "--label=a=b"),
        *("--env-file=x", "--privileged", "--config=environment.A=1", "--network=none"),
        *("--config=limits.memory=4GiB", "--profile=gui", "--userns=keep-id"),
    ],
)
def test_all_other_options_pass(option: str) -> None:
    assert validate_option(option) == option


def test_a_refused_option_does_not_repeat_its_value() -> None:
    for option in ("--name=secret", "--label=elsewindow.x=secret", "-e=secret"):
        with pytest.raises(ValueError) as caught:
            validate_option(option)
        assert "secret" not in str(caught.value)


def test_an_image_is_one_word() -> None:
    assert validate_image("ubuntu:26.04") == "ubuntu:26.04"
    for image in ("", "-v", "a b", "a\n", "x" * 2000):
        with pytest.raises(ValueError, match="one image"):
            validate_image(image)


@pytest.mark.parametrize("runtime", RUNTIMES)
def test_an_option_cannot_take_the_place_of_the_image(runtime: str) -> None:
    marks = new_marks("new", 1000, temporary=True)
    argv = create_argv(runtime, runtime, "debian", ("--volume",), marks)
    assert argv[argv.index("--volume") + 1].endswith(f"check={marks['check']}")
    assert argv[argv.index("--") + 1] == "debian"


@pytest.mark.parametrize("runtime", RUNTIMES)
def test_options_reach_only_the_creation(runtime: str, runtimes: Runtimes) -> None:
    Session(
        runtime, "new", image="debian", options=("--memory=4g", "--env=A=b c")
    ).once()
    entry = runtimes.get(runtime, "new")
    assert entry is not None
    options = [item for item in entry["options"] if item != "--init"]
    options = [item for item in options if not item.startswith("--entrypoint")]
    assert options == ["--memory=4g", "--env=A=b c"]
    assert runtimes.calls().count("--memory=4g") == 1


@pytest.mark.parametrize(
    ("runtime", "option", "text"),
    [
        *((runtime, "--volume", "after '='") for runtime in RUNTIMES),
        *((runtime, "--volume=/a:/run", "/run") for runtime in RUNTIMES),
        *((runtime, "--volume=/a:/run/elsewindow/1", "/run") for runtime in RUNTIMES),
        (PODMAN, "--entry", "main process"),
    ],
)
def test_the_result_counts_and_not_only_the_names_of_options(
    runtime: str, option: str, text: str, runtimes: Runtimes
) -> None:
    error = Session(runtime, "new", image="debian", options=(option,)).refused()
    assert error.code == "container_create_failed" and text in error.message
    assert "start" not in runtimes.calls()
    if option != "--volume":
        assert runtimes.names(runtime) == ["box"]


def lxd_state(**changes: object) -> dict[str, object]:
    marks = {"session": "1", "owner": "2", "temporary": "no", "check": "1"}
    config = {f"user.elsewindow.{name}": value for name, value in marks.items()}
    return {
        "name": "new",
        "status": "Stopped",
        "last_used_at": "",
        "ephemeral": False,
        "type": "container",
        "config": config | {"volatile.uuid": "u"},
        "expanded_config": config,
        "expanded_devices": {"root": {"type": "disk", "path": "/"}},
    } | changes


@pytest.mark.parametrize(
    ("changes", "text"),
    [
        ({}, None),
        ({"type": "virtual-machine"}, "virtual machines"),
        ({"expanded_config": {"boot.autostart": "true"}}, "automatic start"),
        ({"expanded_devices": {"x": {"type": "disk", "path": "/run"}}}, "/run"),
        ({"ephemeral": True}, "removal"),
        ({"name": "x"}, "name"),
    ],
)
def test_a_profile_of_lxd_cannot_bring_what_is_refused(
    changes: dict[str, object], text: str | None
) -> None:
    state = container_guard.parse_state(LXC, lxd_state(**changes))
    wanted = {"name": "new", "session": "1", "owner": "2", "temporary": "no"}
    found = container_guard.difference(LXC, state, wanted | {"check": "1"})
    assert found is None if text is None else text in (found or "")


@pytest.mark.parametrize(
    ("arguments", "text"),
    [
        ({"name": None}, "--image"),
        ({"name": "box", "remove": True}, "--rm needs"),
        ({"name": "box", "options": ("--memory=4g",)}, "--container-option needs"),
    ],
)
def test_options_of_a_creation_need_an_image(
    arguments: dict[str, object], text: str
) -> None:
    with pytest.raises(ValueError, match=text):
        ContainerSpec(PODMAN, **arguments)  # type: ignore[arg-type]


def test_the_locks_of_one_file_are_independent(tmp_path: Path) -> None:
    path = str(tmp_path / "locks")
    first, other, same = (container_guard.Lock(path, name) for name in ("a", "b", "a"))
    assert first.take() and other.take() and not same.take()
    assert not same.take(shared=True)
    first.close()
    assert same.take(shared=True)
    third = container_guard.Lock(path, "a")
    assert third.take(shared=True) and not third.take()
    for lock in (other, same, third):
        lock.close()


def test_the_guard_refuses_a_call_without_a_request() -> None:
    assert container_guard.main(["x"]) == 2
