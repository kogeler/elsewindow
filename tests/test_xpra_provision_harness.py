from __future__ import annotations

import sys
from pathlib import Path

import pytest

from tests import xpra_provision_acceptance as acceptance


def _script(*lines: str) -> tuple[str, ...]:
    return (sys.executable, "-c", "\n".join(lines))


ASK = f"answer = input({acceptance.PROMPT.decode()!r})"


def test_each_question_gets_its_own_answer() -> None:
    script = _script(ASK, "print('first', answer)", ASK, "print('second', answer)")
    status, output = acceptance.drive(script, (b"y", b"n"))
    assert status == 0
    assert "first y\n" in output and "second n\n" in output


def test_sudo_gets_the_password_besides_the_answers() -> None:
    ask_sudo = "secret = input('[sudo] password for box: ')"
    status, output = acceptance.drive(
        _script(ASK, ask_sudo, "print(answer, secret == 'pass')"),
        (b"y",),
        password="pass",
    )
    assert status == 0 and "y True\n" in output


def test_unexpected_and_missing_questions_fail() -> None:
    with pytest.raises(acceptance.LiveFailure, match="unexpected question"):
        acceptance.drive(_script(ASK), ())
    with pytest.raises(acceptance.LiveFailure, match="was not asked"):
        acceptance.drive(_script("print('done')"), (b"y",))


def test_a_started_session_is_interrupted_from_its_terminal() -> None:
    sleeping = ("import time", "print('attached', flush=True)", "time.sleep(60)")
    status, _output = acceptance.drive(
        ("/usr/bin/setsid", "--ctty", *_script(*sleeping)), (), until=b"attached"
    )
    assert status != 0
    with pytest.raises(acceptance.LiveFailure, match="did not start"):
        acceptance.drive(_script("pass"), (), until=b"attached")


def test_only_one_digest_pinned_base_is_used(tmp_path: Path) -> None:
    containerfile = tmp_path / "Containerfile"
    pinned = f"docker.io/library/debian:13@sha256:{'a' * 64}"
    containerfile.write_text(f"FROM {pinned} AS client\n", encoding="utf-8")
    assert acceptance.base_image(containerfile, "debian-13") == pinned
    with pytest.raises(acceptance.LiveFailure, match="no single pinned"):
        acceptance.base_image(containerfile, "ubuntu-26.04")
    containerfile.write_text("FROM docker.io/library/debian:13\n", encoding="utf-8")
    with pytest.raises(acceptance.LiveFailure, match="no single pinned"):
        acceptance.base_image(containerfile, "debian-13")


@pytest.mark.parametrize(
    ("address", "replaced"), [("127.0.0.2", True), ("140.82.121.6", False)]
)
def test_only_a_loopback_answer_replaces_the_resolver(
    address: str, replaced: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        acceptance.socket,
        "getaddrinfo",
        lambda *_arguments, **_options: [(2, 1, 6, "", (address, 443))],
    )
    assert bool(acceptance.public_resolvers()) == replaced
