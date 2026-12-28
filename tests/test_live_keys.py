# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

from __future__ import annotations

import stat
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    PublicFormat,
    load_ssh_private_key,
)

from tests.live_support.keys import prepare_key
from tests.live_support.process import LiveFailure, key_fingerprint


def test_the_ephemeral_key_is_private_and_belongs_together() -> None:
    key = prepare_key()
    try:
        for path in (key.identity_file, key.public_key):
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
        private = load_ssh_private_key(key.identity_file.read_bytes(), None)
        public = private.public_key().public_bytes(
            Encoding.OpenSSH, PublicFormat.OpenSSH
        )
        assert key.public_key.read_bytes().split()[:2] == public.split()
    finally:
        key.temporary.cleanup()


def test_a_fingerprint_is_the_one_openssh_prints(tmp_path: Path) -> None:
    # github.com's published host key and the fingerprint GitHub documents for it.
    key = "AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
    path = tmp_path / "known_hosts"
    for prefix in ("", "host.example "):
        path.write_text(f"{prefix}ssh-ed25519 {key} comment\n", encoding="utf-8")
        assert key_fingerprint(path) == (
            "SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU"
        )
    path.write_text("host.example ssh-rsa AAAA\n", encoding="utf-8")
    with pytest.raises(LiveFailure, match="no Ed25519"):
        key_fingerprint(path)
