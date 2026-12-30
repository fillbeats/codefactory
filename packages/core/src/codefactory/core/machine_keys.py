"""Ed25519 keys of machines (1.10.0, D-44): made and kept by ``codefactory login``, checked by the machine gateway.

The private key is written once, readable by its owner only (0600 in a 0700 folder), and never sent anywhere. The
server keeps the public half and checks a signature over a one-time challenge on every connect
(``codefactory.contracts.machines.auth_message``).
"""

from __future__ import annotations

import base64
import os
import stat
from dataclasses import dataclass
from pathlib import Path

from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from codefactory.contracts.machines import public_key_bytes
from codefactory.core.errors import ConfigError
from codefactory.core.files import write_all


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _unb64url(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


@dataclass(frozen=True, slots=True)
class MachineKey:
    """A machine's key pair. ``public_key`` is the base64url form the contracts use."""

    private: Ed25519PrivateKey

    @classmethod
    def generate(cls) -> MachineKey:
        return cls(Ed25519PrivateKey.generate())

    @property
    def public_key(self) -> str:
        raw = self.private.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        return _b64url(raw)

    def sign(self, message: bytes) -> str:
        """base64url signature of ``message``."""
        return _b64url(self.private.sign(message))

    def save(self, path: Path) -> None:
        """Write the private key (PKCS#8 PEM) readable by its owner only. Never overwrites a key in place: the new
        file is complete before it replaces the old one."""
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(path.parent, 0o700)
        pem = self.private.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
        tmp = path.with_name(path.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            write_all(fd, pem)
        finally:
            os.close(fd)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)

    @classmethod
    def load(cls, path: Path) -> MachineKey:
        """Read a key written by ``save``. Refuses one others can read: a leaked key is a machine anyone can be."""
        try:
            info = path.stat()
        except FileNotFoundError as error:
            raise ConfigError(
                "machine_not_logged_in", "This computer is not logged in: run codefactory login."
            ) from error
        if os.name == "posix" and info.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise ConfigError(
                "machine_key_exposed",
                f"{path} can be read by other users of this computer. Run chmod 600 on it, or codefactory login again.",
            )
        damaged = f"{path} is not a Code Factory machine key (damaged?): run codefactory login again."
        try:
            key = serialization.load_pem_private_key(path.read_bytes(), password=None)
        except (ValueError, TypeError, UnsupportedAlgorithm, OSError):
            raise ConfigError("machine_key_invalid", damaged) from None
        if not isinstance(key, Ed25519PrivateKey):
            raise ConfigError("machine_key_invalid", damaged)
        return cls(key)


def verify(public_key: str, message: bytes, signature: str) -> bool:
    """True when ``signature`` (base64url) is ``public_key``'s signature of ``message``. Never raises on bad input."""
    try:
        key = Ed25519PublicKey.from_public_bytes(public_key_bytes(public_key))
        raw = _unb64url(signature)
        if len(raw) != 64:
            return False
        key.verify(raw, message)
    except (InvalidSignature, ValueError):
        return False
    return True
