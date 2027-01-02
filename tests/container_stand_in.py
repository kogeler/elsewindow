# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""``podman``, ``docker`` and ``lxc`` for tests, by the name of the link to this file.

Containers are JSON files below ``$FAKE_HOME``. A command that enters one runs its shell
on this machine, after writing down how it was called.
"""

from __future__ import annotations

import fcntl
import json
import os
import secrets
import sys
import time
from contextlib import suppress
from pathlib import Path
from typing import Any, NoReturn

# The words and numbers of the keeper; importing the package would take too long.
ENTERED, GREETING, NO_ACCOUNT, ROOT_ACCOUNT = json.loads(os.environ["FAKE_KEEPER"])
RUNTIME = Path(sys.argv[0]).name
LXC = RUNTIME == "lxc"


def home() -> Path:
    return Path(os.environ["FAKE_HOME"])


def box(name: str) -> Path:
    return home() / "boxes" / f"{RUNTIME}-{name}.json"


def fail(message: str, status: int = 1) -> NoReturn:
    print(f"Error: {message}", file=sys.stderr)
    raise SystemExit(status)


def put(name: str, **fields: Any) -> dict[str, Any]:
    """Write one container down."""
    entry = {
        "name": name,
        "id": secrets.token_hex(32),
        "status": "running",
        "started": "0",
        "temporary": False,
        "marks": {},
        "user": "1000:1000",
        "options": [],
        "entry": ["sleep"],
        "mounts": [],
    } | fields
    box(name).parent.mkdir(exist_ok=True)
    staged = box(name).with_suffix(f".{secrets.token_hex(4)}")
    staged.write_text(json.dumps(entry))
    staged.rename(box(name))
    return entry


def find(name: str) -> dict[str, Any] | None:
    """Prefer a name to a part of an identity."""
    with suppress(FileNotFoundError):
        return dict(json.loads(box(name).read_text()))
    for path in (home() / "boxes").glob(f"{RUNTIME}-*.json"):
        try:
            entry = json.loads(path.read_text())
        except FileNotFoundError:
            continue
        if entry["name"] == name or not LXC and entry["id"].startswith(name):
            return dict(entry)
    return None


def need(name: str) -> dict[str, Any]:
    entry = find(name)
    if entry is None:
        fail("Instance not found" if LXC else f"no such container: {name}")
    return entry


def describe(entry: dict[str, Any]) -> dict[str, Any]:
    if LXC:
        config = {
            f"user.elsewindow.{key}": entry["marks"][key] for key in entry["marks"]
        }
        config |= {"volatile.uuid": entry["id"]}
        devices = {
            str(number): {"type": "disk", "path": place}
            for number, place in enumerate(["/", *entry["mounts"]])
        }
        return {
            "name": entry["name"],
            "status": {"running": "Running", "paused": "Frozen"}.get(
                entry["status"], "Stopped"
            ),
            "last_used_at": entry["started"],
            "ephemeral": entry["temporary"],
            "type": "container",
            "config": config,
            "expanded_config": config,
            "expanded_devices": devices,
        }
    labels = {f"elsewindow.{key}": entry["marks"][key] for key in entry["marks"]}
    return {
        "Id": entry["id"],
        "Name": ("/" if RUNTIME == "docker" else "") + entry["name"],
        "State": {
            "Status": entry["status"],
            "StartedAt": entry["started"],
            "ExitCode": 3,
        },
        "HostConfig": {
            "AutoRemove": entry["temporary"],
            "Init": True,
            "RestartPolicy": {"Name": "no"},
            "Tmpfs": {},
        },
        "Config": {
            "User": entry["user"],
            "Labels": labels or None,
            "Entrypoint": entry["entry"],
            "Cmd": ["infinity"],
        },
        "Mounts": [{"Type": "bind", "Destination": place} for place in entry["mounts"]],
    }


def create(words: list[str]) -> None:
    """Take words as the real parsers do: an option without '=' may eat the next."""
    fields: dict[str, Any] = {"status": "created", "marks": {}, "options": []}
    position = words.index("--")
    options, rest = words[:position], words[position + 1 :]
    name = rest[1] if LXC else ""
    prefix = "--config=user.elsewindow." if LXC else "--label=elsewindow."
    skip = False
    for word in options:
        if skip:
            skip = False
        elif word.startswith(prefix):
            key, _separator, value = word.removeprefix(prefix).partition("=")
            fields["marks"][key] = value
        elif word.startswith("--name="):
            name = word.removeprefix("--name=")
        elif word in {"--rm", "--ephemeral"}:
            fields["temporary"] = True
        elif word == "--volume":
            skip = True
        elif word.startswith("--volume="):
            fields["mounts"] = [word.split(":")[1]]
        elif word == "--entry":  # an unknown synonym of a refused option
            fields["entry"] = ["other"]
        else:
            fields["options"].append(word)
    if box(name).exists():
        fail(f"the name {name} is already in use", 125)
    print(f"pulling {rest[0]}", file=sys.stderr)
    if rest[0] == "missing":
        fail("no such image", 125)
    if rest[0] == "slow":
        (home() / "pulling").touch()
        time.sleep(30)
    print(put(name, user=os.environ.get("FAKE_USER", ""), **fields)["id"])


def remove(entry: dict[str, Any]) -> None:
    box(entry["name"]).unlink(missing_ok=True)


def enter() -> NoReturn:
    """Run the wanted shell here; the keeper needs an account, so it is prepared."""
    words, marks = sys.argv[1:], home() / "marks"
    program = words[-1]
    target = words[words.index("--") - 1] if LXC else words[words.index("/bin/sh") - 1]
    entry = find(target)
    if entry is None or entry["status"] != "running" or (marks / "broken").exists():
        fail("not running", 125)
    if "useradd" in program:
        (marks / "no-account").unlink(missing_ok=True)
        raise SystemExit(0)
    if "is-system-running" in program:
        raise SystemExit(0)
    if GREETING in program:
        print(ENTERED, file=sys.stderr)
        user = program.splitlines()[0].split()[-1]
        for mark, status in (("no-account", NO_ACCOUNT), ("root", ROOT_ACCOUNT)):
            if (marks / mark).exists() and (marks / mark).read_text() in {"", user}:
                raise SystemExit(status)
        if (marks / "silent").exists():
            time.sleep(60)
        if RUNTIME == "podman":  # its channels use the extra descriptors
            os.dup2(3, 0)
            os.dup2(4, 1)
        os.write(1, os.environ["FAKE_GREETING"].encode() + b"\n")
        while os.read(0, 4096):
            pass
        raise SystemExit(0)
    position = words.index("/bin/sh")
    os.execv("/bin/sh", words[position:])


def main() -> None:
    if RUNTIME not in {"podman", "docker", "lxc"}:
        fail(f"called as {RUNTIME}", 99)
    words = sys.argv[1:]
    with Path(os.environ["FAKE_LOG"]).open("a") as log:
        log.write("".join(f"{word}\n" for word in words))
    with suppress(FileNotFoundError):  # a service that restarts
        silent = home() / "marks/restarting"
        if time.time() < float(silent.read_text()):
            fail("cannot connect to the service")
    if (home() / "marks/denied").exists():
        fail("dial unix /x/unix.socket: connect: permission denied")
    match words:
        case ["--version"]:
            print(os.environ.get("FAKE_VERSION", "Docker version 29.1"))
        case ["version", *_]:
            print('{"Version": "29.1"}')
        case ["context", *_]:
            print(os.environ.get("DOCKER_HOST", "unix:///var/run/docker.sock"))
        case ["remote", "get-default"]:
            print(os.environ.get("FAKE_REMOTE", "local"))
        case ["container", "inspect", name]:
            entry = need(name)
            if entry["status"] == "removing" and time.time_ns() > int(entry["started"]):
                remove(entry)
            print(json.dumps([describe(need(name))]))
        case ["query", path] if path.startswith("/1.0/instances/"):
            print(json.dumps(describe(need(path.rpartition("/")[2]))))
        case ["query", _] | ["ps", *_]:
            boxes = [
                json.loads(path.read_text())
                for path in (home() / "boxes").glob(f"{RUNTIME}-*.json")
            ]
            if LXC:
                print(json.dumps([describe(entry) for entry in boxes]))
            else:
                print("\n".join(entry["id"] for entry in boxes))
        case ["create" | "init", *options]:
            create(options)
        case ["start", name]:
            entry = need(name)
            if (home() / "marks/no-start").exists():
                fail("statfs /secret/place: no such file")
            broken = (home() / "marks/ends-at-once").exists()
            entry["status"] = "exited" if broken else "running"
            put(**entry | {"started": str(time.time_ns())})
        case ["stop", *_, name]:
            entry = need(name)
            if (home() / "marks/stuck").exists():
                fail("cannot stop")
            put(**entry | {"status": "exited"})
            # Podman sometimes leaves the removal to somebody else.
            if (home() / "marks/removes-later").exists():
                later = str(time.time_ns() + 700_000_000)
                put(**entry | {"status": "removing", "started": later})
            elif entry["temporary"] and RUNTIME != "podman":
                remove(entry)
        case ["rm" | "delete", *_, name]:
            remove(need(name))
        case ["exec", *_]:
            enter()
        case _:
            fail(f"unknown command: {words}", 98)


if __name__ == "__main__":
    # One at a time, like a server; only entering takes longer.
    if sys.argv[1:2] in (["exec"], ["create"], ["init"]):
        main()
    else:
        with (home() / "server.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            main()
