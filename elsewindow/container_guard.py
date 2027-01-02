# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""The process that creates, starts, stops and removes a session's container.

Each container session has one guard. It has a session of its own and ends with its
standard input, so it also works after Elsewindow was killed at any moment. What it
started, it stops; what it created without success, and what is temporary, it removes.
A container that ran before stays untouched.

It runs as ``python -I -c`` with this source, so it imports only the standard library. The
first line of its input is the request, which can hold secrets of the operator.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import select
import signal
import struct
import subprocess
import sys
import syslog
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

LXC = "lxc"
RUNNING = "running"
STOPPED = "stopped"
# The states of a container that only needs a start.
STOPPED_STATES = frozenset({"created", "configured", "initialized", "exited", STOPPED})
MARK = "elsewindow."
# In the container; a mount of the operator there would break every session.
PRIVATE_PLACE = "/run/elsewindow"
MAIN_PROCESS = ("sleep", "infinity")
POLL = 0.1
# A container that another session is stopping right now.
GATE_TIMEOUT = 150.0
QUERY_TIMEOUT = 60.0
STOP_TIMEOUT = 180.0
# A runtime that does not answer, for example because its service restarts.
ANSWER_TIMEOUT = 30.0
ABSENT = re.compile("no such|not found", re.IGNORECASE)
# Docker removes a temporary container only after it has reported the stop.
REMOVING = "removing"
LXC_STOP_SECONDS = 60
# A server can finish a creation although its client was interrupted.
LATE_CREATION = 3.0
# Linux's locks of one open file. The bundled interpreter is built for an older C
# library and may lack the name.
F_OFD_SETLK = 37


class Refused(Exception):
    """Why this session cannot have the container."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class Unknown(Exception):
    """The runtime did not say whether the container exists, or how it is."""


class Ended(Exception):
    """Elsewindow closed the guard's input, or it was killed."""


# What the runtimes say ---------------------------------------------------------


@dataclass(frozen=True)
class State:
    """One container, in the same words for every runtime."""

    identity: str
    name: str
    status: str
    # Differs for each start.
    started: str
    # The runtime removes it when it stops.
    temporary: bool
    marks: Mapping[str, str]
    user: str
    raw: Mapping[str, Any]


def _marks(labels: Mapping[str, Any] | None, prefix: str) -> dict[str, str]:
    return {
        name.removeprefix(prefix): str(value)
        for name, value in (labels or {}).items()
        if name.startswith(prefix)
    }


def parse_state(runtime: str, raw: Mapping[str, Any]) -> State:
    """Read one entry of ``container inspect`` or of LXD's interface."""
    if runtime == LXC:
        config = raw["config"]
        return State(
            identity=config["volatile.uuid"],
            name=raw["name"],
            status=raw["status"].lower(),
            started=raw["last_used_at"],
            temporary=bool(raw["ephemeral"]),
            marks=_marks(config, f"user.{MARK}"),
            user="",
            raw=raw,
        )
    state, config = raw["State"], raw["Config"]
    return State(
        identity=raw["Id"],
        name=raw["Name"].removeprefix("/"),
        status=state["Status"].lower(),
        started=str(state["StartedAt"]),
        temporary=bool(raw["HostConfig"].get("AutoRemove")),
        marks=_marks(config.get("Labels"), MARK),
        user=config.get("User") or "",
        raw=raw,
    )


def _inside(path: str, place: str) -> bool:
    path = os.path.normpath(path)
    return path == place or path.startswith(f"{place}/")


def _mounts(runtime: str, raw: Mapping[str, Any]) -> Iterator[tuple[str, str]]:
    """Name the kind and the place of each mount."""
    if runtime == LXC:
        for device in raw["expanded_devices"].values():
            if device.get("type") == "disk":
                yield "disk", str(device.get("path") or "/")
        return
    for mount in raw.get("Mounts") or ():
        yield str(mount.get("Type")), str(mount.get("Destination"))
    for place in raw["HostConfig"].get("Tmpfs") or ():
        yield "tmpfs", str(place)


def difference(runtime: str, state: State, wanted: Mapping[str, str]) -> str | None:
    """Return what of a new container is not as Elsewindow asked for it.

    An option can have synonyms, take the next word, or come from a profile, so only the
    result counts.
    """
    if state.name != wanted["name"]:
        return "its name"
    for name in ("name", "session", "owner", "temporary", "check"):
        if state.marks.get(name) != wanted[name]:
            return "Elsewindow's marks; does each option have its value after '='?"
    if state.temporary != (wanted["temporary"] == "yes"):
        return "its removal at the end"
    raw = state.raw
    if runtime == LXC:
        if raw.get("type") != "container":
            return "its type: virtual machines are not supported"
        automatic = raw["expanded_config"].get("boot.autostart", "")
        if str(automatic).lower() in {"true", "1", "yes", "on"}:
            return "its automatic start"
    else:
        host = raw["HostConfig"]
        command = [*_words(raw["Config"].get("Entrypoint"))]
        command += _words(raw["Config"].get("Cmd"))
        if tuple(command) != MAIN_PROCESS or not host.get("Init"):
            return "its main process"
        if (host.get("RestartPolicy") or {}).get("Name") not in {None, "", "no"}:
            return "its automatic restart"
    for kind, place in _mounts(runtime, raw):
        if place == "/var/run" or place.startswith("/var/run/"):
            place = place.removeprefix("/var")  # a link to /run
        if _inside(place, PRIVATE_PLACE) or (
            _inside("/run", os.path.normpath(place)) and kind != "tmpfs"
        ):
            return f"a mount at {place}, where Elsewindow keeps private files"
    return None


def _words(value: Any) -> list[str]:
    return [value] if isinstance(value, str) else [str(item) for item in value or ()]


# Locks -------------------------------------------------------------------------


class Lock:
    """One named lock in a file of the account; it ends with the process."""

    def __init__(self, path: str, name: str) -> None:
        self._offset = int.from_bytes(hashlib.sha256(name.encode()).digest()[:7], "big")
        self._descriptor = os.open(
            path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600
        )

    def take(self, *, shared: bool = False) -> bool:
        kind = 0 if shared else 1  # F_RDLCK, F_WRLCK
        request = struct.pack("hhqqi4x", kind, os.SEEK_SET, self._offset, 1, 0)
        try:
            fcntl.fcntl(self._descriptor, F_OFD_SETLK, request)
        except (BlockingIOError, PermissionError):
            return False
        return True

    def close(self) -> None:
        if self._descriptor >= 0:
            os.close(self._descriptor)
            self._descriptor = -1


# The guard ---------------------------------------------------------------------


class Guard:
    """Own the container's life for one session."""

    def __init__(
        self,
        request: Mapping[str, Any],
        reply: Callable[[Mapping[str, Any]], object],
        source: int = 0,
    ) -> None:
        self.runtime: str = request["runtime"]
        self.program: str = request["program"]
        self.name: str = request["name"]
        self.locks: str | None = request["locks"]
        self.persistent: bool = request["persistent"]
        # The command that creates the container, and the marks that it has to carry.
        self.create: list[str] | None = request.get("create")
        self.marks: dict[str, str] = request.get("marks") or {}
        self.reply = reply
        self.source = source
        self.ended = False
        self.keep = False
        self.waited = False
        # Whether a creation can still come true after its command ended.
        self.uncertain = False
        self.owned: State | None = None
        self._held: dict[str, Lock] = {}

    # Commands of the runtime

    def _command(self, *arguments: str) -> list[str]:
        return [self.program, *arguments]

    def _query(self, *arguments: str) -> subprocess.CompletedProcess[bytes]:
        try:
            return subprocess.run(
                self._command(*arguments),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=QUERY_TIMEOUT,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return subprocess.CompletedProcess((), 124, b"", b"no answer in time")

    def _act(self, *arguments: str, timeout: float = STOP_TIMEOUT) -> str | None:
        """Change the container; return why that failed."""
        try:
            done = subprocess.run(
                self._command(*arguments),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return "no answer in time"
        return _text(done.stderr) or "it failed" if done.returncode else None

    def _look(self, name: str) -> tuple[State | None, str]:
        """Return the container of this name or identity, or why there is none.

        ``Unknown`` is raised for any other failure: it says nothing about the container.
        """
        done = self._query(
            *(
                ("query", f"/1.0/instances/{name}")
                if self.runtime == LXC
                else ("container", "inspect", name)
            )
        )
        if done.returncode:
            reason = _text(done.stderr)
            if ABSENT.search(reason):
                return None, reason
            raise Unknown(reason or "no answer")
        try:
            found = json.loads(done.stdout)
            entry = found if self.runtime == LXC else found[0]
            return parse_state(self.runtime, entry), ""
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            raise Unknown("an unknown description of the container") from None

    def _target(self, state: State) -> str:
        return state.name if self.runtime == LXC else state.identity

    def _again(self, state: State) -> State | None:
        """Look at the same container once more, never at a later one of its name."""
        found, _reason = self._look(self._target(state))
        return found if found and found.identity == state.identity else None

    def _finally(self, state: State) -> State | None:
        """Look again at the end of the session, when nobody else would do it later."""
        deadline = time.monotonic() + ANSWER_TIMEOUT
        while True:
            try:
                current = self._again(state)
            except Unknown:
                if time.monotonic() > deadline:
                    raise
            else:
                if current is None or current.status != REMOVING:
                    return current
                if time.monotonic() > deadline:
                    return current
            time.sleep(0.5)

    def _mine(self, state: State) -> bool:
        return bool(self.marks) and state.marks.get("session") == self.marks["session"]

    # Elsewindow's words

    def listen(self, timeout: float) -> None:
        """Read what Elsewindow said meanwhile."""
        if self.ended or not select.select([self.source], [], [], timeout)[0]:
            return
        words = os.read(self.source, 4096)
        if not words:
            self.ended = True
        elif b"keep" in words:
            self.keep = True

    def _pause(self) -> None:
        self.listen(POLL)
        if self.ended:
            raise Ended

    # Locks

    def _take(self, kind: str, name: str, *, shared: bool = False) -> bool:
        assert self.locks is not None
        lock = Lock(self.locks, f"{self.runtime} {kind} {name}")
        if not lock.take(shared=shared):
            lock.close()
            return False
        self._held[kind] = lock
        return True

    def _drop(self, kind: str) -> None:
        if (lock := self._held.pop(kind, None)) is not None:
            lock.close()

    @contextlib.contextmanager
    def _gate(self, state: State) -> Iterator[None]:
        """Let one session at a time decide about a start or a stop."""
        deadline = time.monotonic() + GATE_TIMEOUT
        while not self._take("gate", state.identity):
            if time.monotonic() > deadline:
                raise Refused(
                    "container_failed",
                    "another Elsewindow session is still starting or stopping it",
                )
            self._pause()
        try:
            yield
        finally:
            self._drop("gate")

    # The start of a session

    def enter(self) -> dict[str, Any]:
        """Bring the container up; describe it and what was done for that."""
        self.listen(0)
        if self.ended:
            raise Ended
        if self.create is not None:
            return self._enter_new(self.create)
        state, reason = self._look(self.name)
        if state is None:
            raise Refused("absent", reason)
        if self.locks is None:
            if self.persistent:
                raise Refused(
                    "container_persistence_refused",
                    "without a private XDG_RUNTIME_DIR nobody can tell whether another "
                    "Elsewindow session will stop it",
                )
            if state.status != RUNNING:
                raise Refused(
                    "container_unavailable",
                    "it does not run, and starting it needs a private XDG_RUNTIME_DIR",
                )
            return self._answer(state)
        deadline = time.monotonic() + GATE_TIMEOUT
        while (found := self._enter_existing(state)) is None:
            if time.monotonic() > deadline:
                raise Refused(
                    "container_failed", "another Elsewindow session still holds it"
                )
            self._pause()
        return found

    def _enter_existing(self, state: State) -> dict[str, Any] | None:
        """Join or start the container; nothing if its last session has to end first."""
        with self._gate(state):
            current = self._again(state)
            if current is None:
                raise Refused("absent", "it was removed just now")
            identity = current.identity
            if current.status == RUNNING:
                foreign = self._free("own", identity)
                if self.persistent and not foreign:
                    raise Refused(
                        "container_persistence_refused",
                        "it runs only for another Elsewindow session, which stops it",
                    )
                self._take("use", identity, shared=True)
                return self._answer(current, borrowed=not foreign)
            if current.status not in STOPPED_STATES:
                raise Refused("container_unavailable", f"its state is {current.status}")
            if self.persistent:
                raise Refused(
                    "container_persistence_refused",
                    "it does not run; a persistent application needs a container that "
                    "runs by itself, so start it yourself",
                )
            session = current.marks.get("session")
            if session and not self._free("session", session):
                return None  # its creator is about to start or to remove it
            if current.temporary:
                raise Refused(
                    "container_unavailable",
                    "it does not run, and it would be removed when it stops again",
                )
            if not self._take("own", identity):
                return None
            self._start(current)
            self._take("use", identity, shared=True)
            assert self.owned is not None
            return self._answer(self.owned, started=True)

    def _free(self, kind: str, name: str) -> bool:
        """Whether no process holds this lock."""
        assert self.locks is not None
        lock = Lock(self.locks, f"{self.runtime} {kind} {name}")
        try:
            return lock.take()
        finally:
            lock.close()

    def _enter_new(self, command: list[str]) -> dict[str, Any]:
        if self.locks is None:
            raise Refused(
                "container_unavailable",
                "creating a container needs a private XDG_RUNTIME_DIR",
            )
        self._take("session", self.marks["session"])
        self._remove_leftovers()
        state, _reason = self._look(self.name)
        # Podman and Docker also find a container by a part of its identity.
        if state is not None and state.name == self.name:
            raise Refused("container_exists", "")
        self.uncertain = True
        status = self._create(command)
        if status:
            self.uncertain = False
            raise Refused(
                "container_create_failed", f"{self.runtime} failed with status {status}"
            )
        self.uncertain = False
        state, reason = self._look(self.name)
        if state is None or not self._mine(state):
            raise Refused("container_create_failed", reason or "its marks are missing")
        if (wrong := difference(self.runtime, state, self.marks)) is not None:
            raise Refused("container_create_failed", f"an option changed {wrong}")
        with self._gate(state):
            self._take("own", state.identity)
            self._start(state)
            self._take("use", state.identity, shared=True)
        assert self.owned is not None
        return self._answer(self.owned, created=True, started=True)

    def _create(self, command: Sequence[str]) -> int:
        """Show the progress in the terminal; end with Elsewindow."""
        with subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            # LXD reports its progress there, the others only the new identity.
            stdout=sys.stderr if self.runtime == LXC else subprocess.DEVNULL,
            start_new_session=True,
        ) as process:
            try:
                while True:
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        return process.wait(timeout=POLL)
                    self.listen(0)
                    if self.ended:
                        raise Ended
            finally:
                if process.poll() is None:
                    # LXD's client tells its server to give up only for this signal.
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGINT)
                    try:
                        process.wait(timeout=20)
                    except subprocess.TimeoutExpired:
                        os.killpg(process.pid, signal.SIGKILL)

    def _start(self, state: State) -> None:
        self.owned = state
        reason = self._act("start", self._target(state))
        if reason is not None:
            if self.create is not None:
                # It can repeat a value of the operator's options, which may be secret,
                # so it goes to the terminal alone.
                print(reason, file=sys.stderr, flush=True)
                reason = f"{self.runtime} gave the reason above"
            raise Refused("container_start_failed", reason)
        current = self._again(state)
        if current is None or current.status != RUNNING:
            status = (
                current.raw.get("State", {}).get("ExitCode")
                if current is not None
                else None
            )
            raise Refused(
                "container_start_failed",
                "its main process ended at once"
                + (f" with status {status}" if status is not None else ""),
            )
        self.owned = current

    @staticmethod
    def _answer(
        state: State,
        *,
        created: bool = False,
        started: bool = False,
        borrowed: bool = False,
    ) -> dict[str, Any]:
        return {
            "identity": state.identity,
            "name": state.name,
            "user": state.user,
            "created": created,
            "started": started,
            # Another session has started it, perhaps just now, and will stop it.
            "borrowed": borrowed,
        }

    def _list(self) -> list[State]:
        """Return the account's temporary containers of this runtime."""
        owner = self.marks["owner"]
        found: list[State] = []
        if self.runtime == LXC:
            done = self._query("query", "/1.0/instances?recursion=1")
            with contextlib.suppress(ValueError, TypeError):
                for entry in json.loads(done.stdout):
                    with contextlib.suppress(KeyError, TypeError, AttributeError):
                        found.append(parse_state(self.runtime, entry))
        else:
            done = self._query(
                *("ps", "--all", "--quiet", "--no-trunc"),
                *("--filter", f"label={MARK}temporary=yes"),
                *("--filter", f"label={MARK}owner={owner}"),
            )
            for identity in done.stdout.decode(errors="replace").split():
                with contextlib.suppress(Unknown):
                    state, _reason = self._look(identity)
                    if state is not None:
                        found.append(state)
        return [
            state
            for state in found
            # An image made from such a container carries its marks, too.
            if state.temporary
            and state.marks.get("temporary") == "yes"
            and state.marks.get("owner") == owner
            and state.marks.get("name") == state.name
            and state.status in STOPPED_STATES
            and state.marks.get("session")
        ]

    def _remove_leftovers(self) -> None:
        """Remove what a crash of the whole machine left; its guard died, too."""
        for state in self._list():
            if self._free("session", state.marks["session"]):
                self._remove(state)

    def _remove(self, state: State) -> str | None:
        reason = self._act(
            *(
                ("delete", state.name)
                if self.runtime == LXC
                # The runtime's own removal includes the unnamed volumes.
                else ("rm", "--force", "--volumes", state.identity)
            )
        )
        return reason if self._finally(state) is not None else None

    # The end of a session

    def leave(self) -> dict[str, Any]:
        """Stop what this guard started, once nobody else uses it."""
        self._drop("use")
        state = self.owned
        if state is None:
            state = self._unfinished()
        if state is None:
            return {"end": "untouched"}
        self._wait_for_others(state)
        try:
            return self._finish(state)
        finally:
            self._drop("gate")

    def _unfinished(self) -> State | None:
        """Find a container that was created, but never started."""
        deadline = time.monotonic() + (LATE_CREATION if self.uncertain else 0.0)
        while self.marks:
            try:
                state, _reason = self._look(self.name)
            except Unknown:
                if time.monotonic() >= deadline + ANSWER_TIMEOUT:
                    raise
                time.sleep(0.5)
                continue
            if state is not None:
                return state if self._mine(state) else None
            if time.monotonic() >= deadline:
                break
            time.sleep(0.5)
        return None

    def _wait_for_others(self, state: State) -> None:
        while True:
            if self._take("gate", state.identity):
                if self._take("use", state.identity):
                    return
                self._drop("gate")
                if not self.waited:
                    self.reply({"waiting": True})
                    self.waited = True
                # Somebody else has worked there, so there is something to keep.
                self.keep = True
            time.sleep(POLL * 3)

    def _finish(self, state: State) -> dict[str, Any]:
        current = self._finally(state)
        if current is None:
            removed = self._mine(state)
            return {"end": "removed" if removed else "untouched"}
        end = "untouched"
        if current.status not in STOPPED_STATES:
            # Somebody restarted it meanwhile, so it is no longer this session's.
            if self.owned is not None and not self._same_start(state, current):
                return {"end": "untouched"}
            reason = self._stop(current)
            current = self._finally(state)
            if current is not None and current.status not in STOPPED_STATES:
                return {"end": "failed", "reason": reason or current.status}
            end = "stopped"
        disposable = self.marks.get("temporary") == "yes" or not self.keep
        if self._mine(state) and (current is None or disposable):
            if current is not None and (reason := self._remove(current)) is not None:
                return {"end": "failed", "reason": reason}
            end = "removed"
        elif self.owned is not None:
            end = "stopped"
        return {"end": end}

    @staticmethod
    def _same_start(state: State, current: State) -> bool:
        # A guard that died between the start and its second look knows the older one.
        return state.status != RUNNING or state.started == current.started

    def _stop(self, state: State) -> str | None:
        if self.runtime != LXC:
            # Without a time of ours the one of the container applies.
            # The command waits longer than the container may take for its end.
            patience = state.raw["Config"].get("StopTimeout") or 0
            return self._act(
                "stop", state.identity, timeout=max(STOP_TIMEOUT, patience + 60.0)
            )
        reason = self._act("stop", f"--timeout={LXC_STOP_SECONDS}", state.name)
        if reason is None:
            return None
        current = self._again(state)
        if current is None or current.status in STOPPED_STATES:
            return None
        return self._act("stop", "--force", state.name)


def _first_line(source: int) -> bytes:
    """Read one line and nothing after it."""
    line = bytearray()
    while (item := os.read(source, 1)) not in {b"", b"\n"}:
        line += item
    return bytes(line)


def _text(raw: bytes) -> str:
    text = " ".join(raw.decode("utf-8", errors="replace").split())
    return "".join(item for item in text if item.isprintable())[-512:]


def main(arguments: Sequence[str]) -> int:
    def ignore(_number: int, _frame: object) -> None:
        """Keep working; a handler, unlike SIG_IGN, does not reach the commands."""

    for number in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM, signal.SIGQUIT):
        signal.signal(number, ignore)

    def reply(message: Mapping[str, Any]) -> bool:
        try:
            os.write(1, json.dumps(message).encode() + b"\n")
        except OSError:
            return False  # nobody reads it after Elsewindow was killed
        return True

    if arguments or not (request := _first_line(0)):
        return 2
    guard = Guard(json.loads(request), reply)
    try:
        reply(guard.enter())
    except Refused as error:
        reply({"error": error.code, "message": error.message})
    except Unknown as error:
        reply({"error": "unknown", "message": str(error)})
    except Ended:
        pass
    except Exception as error:  # noqa: BLE001 - the clean-up below must still run.
        reply({"error": "container_failed", "message": type(error).__name__})
    # It can outlive Elsewindow, whose terminal and directory it must not hold.
    with open(os.devnull, "wb") as nothing:
        os.dup2(nothing.fileno(), 2)
    os.chdir("/")
    while not guard.ended:
        guard.listen(3600)
    try:
        result = guard.leave()
    except Exception as error:  # noqa: BLE001 - the operator has to know.
        reason = str(error) if isinstance(error, Unknown) else type(error).__name__
        result = {"end": "failed", "reason": reason}
    heard = reply(result)
    if result["end"] == "failed" and (guard.waited or not heard):
        # Elsewindow has ended before, so only the journal is left.
        syslog.openlog("elsewindow", 0, syslog.LOG_USER)
        syslog.syslog(
            syslog.LOG_WARNING,
            f"cannot stop or remove the {guard.runtime} container {guard.name}: "
            f"{result.get('reason', '')}",
        )
    return 0
