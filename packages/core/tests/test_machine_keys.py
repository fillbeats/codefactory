"""Machine keys (D-44): signatures verify only for their key and message; the private key stays private on disk."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from codefactory.contracts.machines import auth_message, fingerprint, public_key_bytes
from codefactory.core import ConfigError
from codefactory.core.machine_keys import MachineKey, verify


def test_a_signature_verifies_only_for_its_key_and_message() -> None:
    key, other = MachineKey.generate(), MachineKey.generate()
    message = auth_message(server_url="https://gw.example", machine_id="m1", nonce="n" * 43)
    signature = key.sign(message)
    assert verify(key.public_key, message, signature)
    assert not verify(other.public_key, message, signature)
    assert not verify(key.public_key, message + b"x", signature)
    relayed = auth_message(server_url="https://evil.example", machine_id="m1", nonce="n" * 43)
    assert not verify(key.public_key, relayed, signature)
    assert not verify(key.public_key, message, "not-a-signature")
    assert not verify("A" * 43, message, signature)


def test_public_keys_are_checked_and_fingerprinted_like_openssh() -> None:
    assert len(public_key_bytes(MachineKey.generate().public_key)) == 32
    with pytest.raises(ValueError):
        public_key_bytes("short")
    # The all-zero key: SHA256:base64(sha256(32 zero bytes)), as `ssh-keygen -l` would show it.
    assert fingerprint("A" * 43) == "SHA256:Zmh6rfhivXdsj8GLjp+OIAiXFIVu4jOzkCpZHQ1fKSU"


@pytest.mark.skipif(os.name != "posix", reason="file modes are POSIX")
def test_save_writes_owner_only_and_load_refuses_a_readable_key(tmp_path: Path) -> None:
    key = MachineKey.generate()
    path = tmp_path / "home" / "machine.key"
    key.save(path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert MachineKey.load(path).public_key == key.public_key
    path.chmod(0o644)
    with pytest.raises(ConfigError, match="can be read by other users"):
        MachineKey.load(path)


def test_load_without_a_key_says_to_log_in(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="codefactory login"):
        MachineKey.load(tmp_path / "missing.key")
