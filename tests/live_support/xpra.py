# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Project-owned Xpra lifecycle cases on the disposable SSH topology."""

from __future__ import annotations

import json
import os
import sys
import time
from collections.abc import Callable
from pathlib import Path

from elsewindow import xpra_host
from elsewindow.quic import TRANSPORTS
from elsewindow.session import build_xpra_command_argv
from tools.xpra_test_release import pinned_release_name

from .connection import target_log
from .journal import start_client_journal, verify_journals
from .process import (
    CLIENT_ELSEWINDOW_PYTHON,
    CLIENT_HOME,
    CLIENT_XPRA,
    FAILURE_INFO,
    FAILURE_SCREEN,
    LIVE_DRIVER,
    LIVE_EVIDENCE_PREFIX,
    PROJECT_ROOT,
    QUIC_BUSY_PORTS,
    TARGET_ALIAS,
    LiveFailure,
    LiveResources,
    checked,
    podman_exec,
    run_process,
)
from .xpra_target import (
    ABRUPT_MARKER,
    AGENT_CASE,
    AGENT_MARKER,
    AUDIO_CASE,
    AUDIO_CONNECTIONS,
    AUDIO_MARKER,
    FIXTURE_HOME,
    GUI_CASE,
    OWNED_MARKER,
    PERSISTENT_CONNECTIONS,
    PERSISTENT_MARKER,
    QUIC_CASE,
    QUIC_MARKER,
    REMOTE_APP,
    TARGET_XPRA,
    install_xpra_fixture,
    owned_state_absent,
    start_unrelated_resources,
    transport_marker,
    unrelated_diagnostics,
    unrelated_ready,
    unrelated_state,
    verify_unrelated,
)

# Every lifecycle case runs once per transport, named CASE@TRANSPORT.
LINGER_CASES = tuple(
    f"{case}@{transport}"
    for case in ("linger-declined", "linger")
    for transport in TRANSPORTS
)
LIFECYCLE_CASES = (
    *(
        (f"{case}@{transport}", transport_marker(marker, transport))
        for case, marker in (
            ("detach", OWNED_MARKER),
            ("abrupt", ABRUPT_MARKER),
            ("persistent", PERSISTENT_MARKER),
            (AGENT_CASE, AGENT_MARKER),
            (AUDIO_CASE, AUDIO_MARKER),
        )
        for transport in TRANSPORTS
    ),
    # The QUIC listener's refusals and protections.
    (QUIC_CASE, QUIC_MARKER),
)
ABRUPT_REPETITIONS = 4
LIVE_CASES = (*LINGER_CASES, *(case for case, _marker in LIFECYCLE_CASES))
# What `make live-repeat` can run: the matrix cases and the bare GUI exercise.
REPEATABLE_MARKERS = {
    **{
        f"{GUI_CASE}@{transport}": transport_marker(OWNED_MARKER, transport)
        for transport in TRANSPORTS
    },
    **dict(LIFECYCLE_CASES),
}
REPEATABLE_CASES = tuple(REPEATABLE_MARKERS)
FAILURE_DIRECTORY = PROJECT_ROOT / ".artifacts/live"
PORTAL_BACKEND = "/usr/libexec/xdg-desktop-portal-gtk"
# The Wayland events of the file dialog and of the application.
TRACES = {
    "portal": "/run/user/1001/elsewindow-live-portal.log",
    "app": "/run/user/1001/elsewindow-live-app.log",
}
QUIC_SQUATTER = "/tmp/elsewindow-live-quic-squatter"
CLIENT_DISPLAY = ":99"
CLIENT_RUNTIME = "/tmp/elsewindow-client-runtime"
WAIT_TIMEOUT = 60.0
IMAGE_XPRA = "/usr/local/share/elsewindow/xpra"


def _verify_xpra_install(
    resources: LiveResources,
    container: str,
    role: str,
    distro: str,
) -> str:
    """Prove the pinned Xpra of the account and return its version."""
    # The account's own unpacked release answers, never root's.
    account = (
        ()
        if role == "client"
        else ("runuser", "-u", "xpra-test", "--", "env", f"HOME={FIXTURE_HOME}")
    )
    podman_exec(
        resources,
        container,
        "sh",
        "-ceu",
        # A negated command never ends a shell run with -e, so test the outputs.
        "installed=$(dpkg-query --show "
        "--showformat='${db:Status-Abbrev}|${binary:Package}|${source:Package}\\n' "
        "| grep -E '^.[^n].\\|(xpra[^|]*\\|.*|[^|]*\\|xpra)$' || true); "
        'found=$(command -v xpra || true); test -z "$installed$found"',
        purpose=f"checking that the {role} has no other Xpra",
    )
    executable = CLIENT_XPRA if role == "client" else TARGET_XPRA
    canonical_role = "server" if role == "target" else "client"
    # The product's own view of the account, which must leave nothing to provide.
    state = json.loads(
        podman_exec(
            resources,
            container,
            *account,
            "python3",
            *xpra_host.command(
                "state",
                {"role": canonical_role, "directory": executable.rpartition("/")[0]},
            ),
            purpose=f"reading the state of the {role} host",
        )
    )
    build = state["build"]
    if (
        build is None
        or build["version"] != pinned_release_name()
        or build["system"] != distro
        or state["system"] != distro
        or state["missing"]
        or state["optional"]
    ):
        raise LiveFailure(f"the {role} host is not completely provided: {state}")
    digests = podman_exec(
        resources,
        container,
        *account,
        "sha256sum",
        executable,
        IMAGE_XPRA,
        purpose=f"reading the {role} Xpra executable digests",
    ).split()
    if digests[0] != digests[2]:
        raise LiveFailure(f"the {role} Xpra executable differs from its release")
    command = build_xpra_command_argv(canonical_role, "version", executable)
    podman_exec(
        resources,
        container,
        *account,
        *command,
        purpose=f"running the canonical {role} Xpra version command",
    )
    return str(build["version"])


def wait_until(description: str, predicate: Callable[[], bool]) -> None:
    deadline = time.monotonic() + WAIT_TIMEOUT
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.2)
    raise LiveFailure(f"timed out waiting for {description}")


def start_client_display(resources: LiveResources, client: str) -> None:
    checked(
        [
            resources.podman,
            "exec",
            "--detach",
            client,
            "/bin/sh",
            "-ceu",
            (
                f"install -d -m 0700 {CLIENT_RUNTIME}; "
                f"exec Xvfb {CLIENT_DISPLAY} -screen 0 1280x720x24 -nolisten tcp"
            ),
        ],
        "starting the confined Xpra client display",
    )

    def display_ready() -> bool:
        completed = run_process(
            [
                resources.podman,
                "exec",
                "--env",
                f"DISPLAY={CLIENT_DISPLAY}",
                client,
                "xdpyinfo",
            ],
            capture_output=True,
            check=False,
        )
        return completed.returncode == 0

    wait_until("the confined Xpra client display", display_ready)


def split_case(name: str) -> tuple[str, str]:
    """Return the driver case and transport of one matrix entry."""
    case, _separator, transport = name.partition("@")
    return case, transport or "quic"


def client_driver_command(client: str, name: str) -> tuple[list[str], dict[str, str]]:
    case, transport = split_case(name)
    return (
        [
            "podman",
            "exec",
            "--env",
            f"DISPLAY={CLIENT_DISPLAY}",
            "--env",
            f"XDG_RUNTIME_DIR={CLIENT_RUNTIME}",
            "--env",
            f"ELSEWINDOW_LIVE_INSTALLED_ROOT={CLIENT_HOME}/.cache/elsewindow",
            client,
            "/usr/bin/dbus-run-session",
            "--",
            CLIENT_ELSEWINDOW_PYTHON,
            "/work/src/tests/live_xpra_e2e.py",
            "--case",
            case,
            "--transport",
            transport,
            "--ssh-path",
            "/usr/bin/ssh",
            "--false-path",
            "/usr/bin/false",
            "--target-ssh-port",
            "22",
            "--verify-local-window",
        ],
        os.environ.copy(),
    )


def run_driver(resources: LiveResources, client: str, case: str) -> dict[str, object]:
    command, environment = client_driver_command(client, case)
    command[0] = resources.podman
    answer = None
    if split_case(case)[0] in {"linger", "linger-declined"}:
        command[2:2] = ["--interactive", "--tty"]
        answer = "yes\n" if split_case(case)[0] == "linger" else "no\n"
    started = time.time()
    completed = run_process(
        command,
        env=environment,
        text=True,
        capture_output=True,
        check=False,
        input=answer,
    )
    if completed.returncode != 0:
        for stream in (completed.stdout, completed.stderr):
            diagnostic = "\n".join(
                line[:180] + (" ... " + line[-80:] if len(line) > 180 else "")
                for line in stream.splitlines()
                if any(
                    word in line.lower()
                    for word in (
                        "portal",
                        "permission",
                        "started command",
                        "warning",
                        "failed",
                        "traceback",
                    )
                )
            )[-16384:]
            if diagnostic:
                print(diagnostic, file=sys.stderr)
            notifications = "\n".join(
                line for line in stream.splitlines() if "notif" in line.lower()
            )[-8192:]
            if notifications:
                print(notifications, file=sys.stderr)
            detail = stream[-4096:].strip()
            if detail:
                print(detail, file=sys.stderr)
        raise LiveFailure(
            f"the {case} Xpra case failed with status {completed.returncode}"
        )
    try:
        line = completed.stdout.strip().splitlines()[-1]
        if not line.startswith(LIVE_EVIDENCE_PREFIX):
            raise ValueError("missing evidence prefix")
        evidence = json.loads(line.removeprefix(LIVE_EVIDENCE_PREFIX))
    except (IndexError, TypeError, ValueError) as error:
        raise LiveFailure(
            f"the {case} Xpra driver returned malformed evidence"
        ) from error
    if not isinstance(evidence, dict):
        raise LiveFailure(f"the {case} Xpra driver returned non-object evidence")
    evidence["started"] = started
    assert resources.target_name is not None
    verify_journals(
        resources,
        resources.target_name,
        client,
        evidence,
        completed.stdout,
        completed.stderr,
        terminal_merged=answer is not None,
    )
    return evidence


def run_authenticated_driver(
    resources: LiveResources, target: str, client: str, case: str
) -> dict[str, object]:
    """Check every case against the same authoritative SSH journal."""
    before = target_log(resources, target).count("Accepted publickey for xpra-test")
    evidence = run_driver(resources, client, case)
    after = target_log(resources, target).count("Accepted publickey for xpra-test")
    base, transport = split_case(case)
    expected = (
        # Over SSH the case also proves that a QUIC resume is refused.
        PERSISTENT_CONNECTIONS + (transport == "ssh")
        if base == "persistent"
        else 2
        if base in {"detach", AGENT_CASE}
        else AUDIO_CONNECTIONS
        if base == AUDIO_CASE
        # The proxied alias fails before authenticating; four sessions do.
        else 4
        if base == QUIC_CASE
        else 1
    )
    if after != before + expected:
        raise LiveFailure(
            "one Xpra invocation did not perform exactly one authentication"
        )
    return evidence


def verify_client_cleanup(resources: LiveResources, client: str) -> None:
    """Prove that no Xpra client, SSH master or QUIC secret outlives its case."""
    leftover = (
        "for entry in /proc/[0-9]*; do "
        'name=$(tr "\\0" " " < "$entry/cmdline" 2>/dev/null) || continue; '
        # The first pattern is this check itself, whose text names the others.
        'case "$name" in *client-cleanup*) ;; *"/bin/xpra "*|*/ssh" "*|"ssh "*) echo "$name";; esac; done; '
        'find "$1" /tmp -maxdepth 1 -name "elsewindow-quic-*" 2>/dev/null || true'
    )
    observed = b""

    def clean() -> bool:
        nonlocal observed
        observed = podman_exec(
            resources,
            client,
            "sh",
            "-ceu",
            leftover,
            "client-cleanup",
            CLIENT_RUNTIME,
            purpose="looking for client leftovers of the case",
        )
        return not observed.strip()

    try:
        wait_until("the client's own cleanup", clean)
    except LiveFailure as error:
        raise LiveFailure(
            f"{error}: {observed.decode(errors='replace')[-2048:]}"
        ) from error


def verify_case_cleanup(
    resources: LiveResources, target: str, evidence: dict[str, object], marker: str
) -> None:
    displays = evidence.get("displays")
    if (
        not isinstance(displays, list)
        or not displays
        or any(
            not isinstance(display, str)
            or not display.startswith("wayland-")
            or not display[8:].isdigit()
            for display in displays
        )
    ):
        raise LiveFailure("the Xpra display evidence is invalid")
    for display in set(displays):
        try:
            wait_until(
                f"owned Xpra cleanup on {display}",
                lambda display=display: owned_state_absent(
                    resources, target, display, marker
                ),
            )
        except LiveFailure as error:
            details = run_process(
                [
                    resources.podman,
                    "exec",
                    target,
                    "sh",
                    "-c",
                    'ps -eo pid,ppid,pgid,stat,comm; find "/run/user/1001/xpra/$1" -maxdepth 2 -printf "%y %f\\n" 2>/dev/null',
                    "elsewindow-cleanup-diagnostic",
                    display,
                ],
                capture_output=True,
                check=False,
            )
            records = run_process(
                [
                    resources.podman,
                    "exec",
                    target,
                    "journalctl",
                    "--no-pager",
                    "--all",
                    "--output=short-monotonic",
                    "--lines=160",
                    *(f"ELSEWINDOW_SESSION={value}" for value in evidence["sessions"]),
                ],
                capture_output=True,
                check=False,
            )
            timeline = "\n".join(
                line[:400]
                for line in records.stdout.decode(errors="replace").splitlines()
            )[-16000:]
            raise LiveFailure(
                f"{error}; process and owned-path evidence:\n{details.stdout.decode(errors='replace')[-4096:]}"
                f"\nowned session shutdown timeline:\n{timeline}"
            ) from error
    buses = evidence.get("buses")
    if not isinstance(buses, list) or not buses:
        raise LiveFailure("the private bus lifecycle evidence is missing")
    owners = []
    for bus in buses:
        if not isinstance(bus, dict) or not isinstance(bus.get("services"), list):
            raise LiveFailure(
                "the private desktop service lifecycle evidence is missing"
            )
        owners.extend((bus, *bus["services"]))
    for bus in owners:
        if (
            not isinstance(bus, dict)
            or not isinstance(bus.get("pid"), int)
            or not str(bus.get("start", "")).isdigit()
        ):
            raise LiveFailure("the private bus process identity is invalid")

        def ended(bus: dict = bus) -> bool:
            output = run_process(
                [resources.podman, "exec", target, "cat", f"/proc/{bus['pid']}/stat"],
                capture_output=True,
                check=False,
            )
            if output.returncode:
                return True
            fields = output.stdout.rsplit(b")", 1)[1].split()
            return fields[19].decode() != bus["start"] or fields[0] == b"Z"

        wait_until("owned notification bus cleanup", ended)


def start_port_squatter(resources: LiveResources, target: str) -> None:
    """Hold the busy QUIC ports from an unrelated account."""
    checked(
        [
            resources.podman,
            "exec",
            "--detach",
            target,
            "runuser",
            "-u",
            # A low ID: the target's 2,048-ID namespace has no 65534 (nobody).
            "daemon",
            "--",
            "python3",
            "-c",
            (
                "import os,socket,sys,time\n"
                "held=[]\n"
                "for port in map(int,sys.argv[2:]):\n"
                " s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM)\n"
                " s.bind(('0.0.0.0',port));held.append(s)\n"
                "open(sys.argv[1]+'.tmp','w').write(str(os.getpid()))\n"
                "os.replace(sys.argv[1]+'.tmp',sys.argv[1])\n"
                "time.sleep(3600)\n"
            ),
            QUIC_SQUATTER,
            *map(str, QUIC_BUSY_PORTS),
        ],
        "holding the busy QUIC ports",
    )
    wait_until(
        "the busy QUIC ports",
        lambda: (
            run_process(
                [resources.podman, "exec", target, "test", "-s", QUIC_SQUATTER],
                capture_output=True,
                check=False,
            ).returncode
            == 0
        ),
    )


def stop_port_squatter(resources: LiveResources, target: str) -> None:
    podman_exec(
        resources,
        target,
        "sh",
        "-ceu",
        f'kill "$(cat {QUIC_SQUATTER})"; rm -f {QUIC_SQUATTER}',
        purpose="releasing the busy QUIC ports",
    )


def resumed_cases(from_case: str | None) -> tuple[str, ...]:
    """Select the ordered matrix tail that starts at a failed case."""
    if from_case is None:
        return LIVE_CASES
    if from_case not in LIVE_CASES:
        raise LiveFailure(f"unknown live case to resume from: {from_case}")
    return LIVE_CASES[LIVE_CASES.index(from_case) :]


def prepare_hosts(resources: LiveResources, target: str, client: str) -> str:
    """Check both releases, install the fixtures and start the client's desktop."""
    if not LIVE_DRIVER.is_file():
        raise LiveFailure("the Xpra live driver is missing")
    target_release = _verify_xpra_install(resources, target, "target", "ubuntu-26.04")
    client_release = _verify_xpra_install(resources, client, "client", "debian-13")
    if client_release != target_release:
        raise LiveFailure("the Xpra target and client releases differ")
    install_xpra_fixture(resources, target)
    start_client_journal(resources, client)
    start_client_display(resources, client)
    graphics = podman_exec(
        resources,
        client,
        "env",
        f"DISPLAY={CLIENT_DISPLAY}",
        CLIENT_XPRA,
        "opengl",
        purpose="checking the standalone Xpra client's public OpenGL properties",
    ).decode()
    properties = dict(
        line.split("=", 1) for line in graphics.splitlines() if "=" in line
    )
    if (
        properties.get("zerocopy") != "True"
        or not properties.get("accelerate")
        or properties.get("accelerate") != properties.get("pyopengl")
    ):
        raise LiveFailure(
            "the standalone Xpra client did not load its matched OpenGL accelerator"
        )
    print(
        "live: standalone Xpra client reports matched PyOpenGL and zerocopy=True",
        file=sys.stderr,
    )
    return target_release


def enable_fixture_linger(resources: LiveResources, target: str, client: str) -> None:
    """Leave the state that a skipped consent case establishes.

    It goes through the same logind session and sudo rule as the product's consent.
    """
    podman_exec(
        resources,
        client,
        "ssh",
        TARGET_ALIAS,
        "/usr/bin/sudo -n /usr/bin/loginctl enable-linger 1001",
        purpose="enabling fixture linger without the consent case",
    )
    podman_exec(
        resources,
        target,
        "test",
        "-e",
        "/var/lib/systemd/linger/xpra-test",
        purpose="checking fixture linger",
    )


def run_lifecycle_case(
    resources: LiveResources, target: str, client: str, case: str, marker: str
) -> dict[str, object]:
    """Run one case and prove that it left nothing behind on either host."""
    if case == QUIC_CASE:
        start_port_squatter(resources, target)
    try:
        evidence = run_authenticated_driver(resources, target, client, case)
    except BaseException:
        if case == QUIC_CASE:
            # Never let cleanup hide the case's own failure.
            try:
                stop_port_squatter(resources, target)
            except LiveFailure as error:
                print(f"live: QUIC case cleanup also failed: {error}", file=sys.stderr)
        raise
    if case == QUIC_CASE:
        stop_port_squatter(resources, target)
    verify_case_cleanup(resources, target, evidence, marker)
    verify_client_cleanup(resources, client)
    verify_unrelated(resources, target)
    if case == QUIC_CASE:
        print(
            "live: QUIC refusals "
            f"{json.dumps(evidence.get('refusals'), sort_keys=True)}",
            file=sys.stderr,
        )
    if split_case(case)[0] == AGENT_CASE:
        print(
            "live: agent notification windows "
            f"{json.dumps(evidence.get('notifications'), sort_keys=True)}",
            file=sys.stderr,
        )
    podman_exec(
        resources,
        target,
        "sh",
        "-ceu",
        "test -z \"$(find /run/user/1001 -maxdepth 1 -name 'elsewindow-audio-*' -print)\"",
        purpose="verifying the cleanup of forwarded sound",
    )
    if split_case(case)[0] in {"persistent", AGENT_CASE, AUDIO_CASE}:
        podman_exec(
            resources,
            target,
            "sh",
            "-ceu",
            "test -z \"$(find /run/user/1001/elsewindow-persistent -name '*.json' -print)\"; "
            "test -z \"$(runuser -u xpra-test -- env XDG_RUNTIME_DIR=/run/user/1001 systemctl --user --no-legend list-units 'elsewindow-*.service')\"",
            purpose="verifying persistent registry and unit cleanup",
        )
    return evidence


def save_failure(
    resources: LiveResources, client: str, name: str, started: float
) -> None:
    """Keep the logs of a failed case and what its driver recorded of the screen."""
    # Taken away, so that a later failure never shows the state of this one.
    take = 'cat "$1" && rm -f "$1"'
    for path in (FAILURE_SCREEN, FAILURE_INFO):
        recorded = run_process(
            [
                *(resources.podman, "exec", client),
                *("sh", "-ceu", take, "live-failure", path),
            ],
            capture_output=True,
            check=False,
        )
        if recorded.returncode == 0 and recorded.stdout:
            keep_evidence(name + Path(path).suffix, recorded.stdout)
    # The client's journal holds the records of both hosts in one order.
    journal = run_process(
        [
            *(resources.podman, "exec", "--user", "0", client, "journalctl"),
            *("--no-pager", "--all", "--output=short-iso-precise"),
            f"--since=@{started:.6f}",
        ],
        capture_output=True,
        check=False,
    )
    if journal.returncode == 0:
        keep_evidence(f"{name}.journal", journal.stdout)


def keep_evidence(name: str, data: bytes) -> None:
    FAILURE_DIRECTORY.mkdir(parents=True, exist_ok=True)
    path = FAILURE_DIRECTORY / name
    path.write_bytes(data)
    print(f"live: kept {path.relative_to(PROJECT_ROOT)}", file=sys.stderr)


def trace_wayland(resources: LiveResources, target: str) -> None:
    """Record the Wayland events of the application and of its file dialog.

    The traces name every key, click, focus change and popup that reached them.
    They stay outside the directory that the dialog lists.
    """
    for name, program in (("portal", PORTAL_BACKEND), ("app", REMOTE_APP)):
        podman_exec(
            resources,
            target,
            "sh",
            "-ceu",
            'mv "$1" "$1.real"; cat > "$1"; chmod 0755 "$1"',
            "elsewindow-wayland-trace",
            program,
            purpose=f"tracing the Wayland events of the {name}",
            input_data=(
                "#!/bin/sh\n"
                f'WAYLAND_DEBUG=client exec {program}.real "$@" 2>{TRACES[name]}\n'
            ).encode(),
        )


def save_traces(resources: LiveResources, target: str, attempt: str) -> None:
    for name, path in TRACES.items():
        trace = run_process(
            [resources.podman, "exec", target, "cat", path],
            capture_output=True,
            check=False,
        )
        if trace.returncode == 0:
            keep_evidence(f"{attempt}.{name}.log", trace.stdout)


def repeat_case(
    resources: LiveResources, target: str, client: str, case: str, count: int
) -> None:
    """Measure one case; a failure is recorded and does not stop the series."""
    prepare_hosts(resources, target, client)
    enable_fixture_linger(resources, target, client)
    start_unrelated_resources(resources, target)
    wait_until(
        "the unrelated Xpra fixtures", lambda: unrelated_ready(resources, target)
    )
    trace_wayland(resources, target)
    failures = 0
    for attempt in range(1, count + 1):
        started = time.time()
        result = "passed"
        # Repeated runs, also simultaneous ones, keep their evidence apart.
        name = f"{case}-{time.strftime('%Y%m%dT%H%M%S')}-{os.getpid()}-{attempt}"
        try:
            run_lifecycle_case(
                resources, target, client, case, REPEATABLE_MARKERS[case]
            )
        except LiveFailure as error:
            failures += 1
            result = f"failed: {error}"
            save_failure(resources, client, name, started)
            save_traces(resources, target, name)
            # The next attempt starts its own application, not this one.
            podman_exec(
                resources,
                target,
                *("runuser", "-u", "xpra-test", "--", "env"),
                "XDG_RUNTIME_DIR=/run/user/1001",
                *("systemctl", "--user", "stop", "elsewindow-*.service"),
                purpose="stopping what a failed attempt left behind",
            )
        else:
            if attempt == 1:
                # A good attempt to compare the failed ones with.
                save_traces(resources, target, f"{name}-passed")
        print(
            f"live: {case} attempt {attempt}/{count} {result} "
            f"({time.time() - started:.0f} s)",
            file=sys.stderr,
        )
    print(f"live: {case} failed {failures} of {count} attempts", file=sys.stderr)
    if failures:
        raise LiveFailure(f"{case} is unstable: {failures} of {count} attempts failed")


def run_xpra_matrix(
    resources: LiveResources,
    target: str,
    client: str,
    from_case: str | None = None,
) -> None:
    """Prove SSH-owned attach, detach, master loss, and selective cleanup."""
    release = prepare_hosts(resources, target, client)
    cases = resumed_cases(from_case)
    if from_case is not None:
        print(
            f"live: resuming the matrix at {from_case}; earlier cases are skipped, "
            "so finish with one complete run",
            file=sys.stderr,
        )
    for case in LINGER_CASES:
        if case not in cases:
            continue
        base, _transport = split_case(case)
        # Each consent case starts from an account without linger.
        podman_exec(
            resources,
            target,
            "loginctl",
            "disable-linger",
            "xpra-test",
            purpose="disabling fixture linger before a consent case",
        )
        evidence = run_authenticated_driver(resources, target, client, case)
        if base == "linger-declined" and evidence.get("declined") is not True:
            raise LiveFailure("the linger refusal case did not refuse")
        verify_case_cleanup(
            resources,
            target,
            evidence,
            transport_marker(PERSISTENT_MARKER, split_case(case)[1]),
        )
        verify_client_cleanup(resources, client)
        podman_exec(
            resources,
            target,
            "test",
            *(() if base == "linger" else ("!",)),
            "-e",
            "/var/lib/systemd/linger/xpra-test",
            purpose="checking fixture linger",
        )
        print(f"live: {case} lifecycle and journals verified", file=sys.stderr)
    if LINGER_CASES[-1] not in cases:
        enable_fixture_linger(resources, target, client)
    start_unrelated_resources(resources, target)
    try:
        wait_until(
            "the unrelated Xpra fixtures", lambda: unrelated_ready(resources, target)
        )
    except LiveFailure as error:
        diagnostics = unrelated_diagnostics(resources, target)
        suffix = f"; diagnostics={diagnostics}" if diagnostics else ""
        raise LiveFailure(
            f"{error}; readiness={unrelated_state(resources, target)}{suffix}"
        ) from error
    for case, marker in (
        (selected, selected_marker)
        for selected, selected_marker in LIFECYCLE_CASES
        if selected in cases
        for _attempt in range(
            ABRUPT_REPETITIONS if split_case(selected)[0] == "abrupt" else 1
        )
    ):
        print(f"live: checking {case} lifecycle", file=sys.stderr)
        started = time.time()
        try:
            run_lifecycle_case(resources, target, client, case, marker)
        except LiveFailure:
            save_failure(resources, client, case, started)
            raise
        print(f"live: {case} lifecycle and journals verified", file=sys.stderr)

    scope = (
        "matrix"
        if from_case is None
        else f"matrix tail from {from_case} (not a complete run)"
    )
    print(
        f"live: Xpra SSH lifecycle and dual-host journal {scope} passed with fork "
        f"release {release}",
        file=sys.stderr,
    )
