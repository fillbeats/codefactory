"""Workspace secrets: environment values for a repository's checks, encrypted at rest (step 5, ARCHITECTURE.md §2).

A workspace is ``(owner, repository)``. Values are encrypted with Fernet (AES-128-CBC + HMAC-SHA256) under
``Settings.vault_key`` before they reach the store, and decrypted only in the worker, right before the checks run.
They are given to the check commands only, never logged, and only when sandboxes run with the network allow-list
(``CF_SANDBOX_NETWORK=allowlist``); the agent's model token is revoked before the checks start.

Be clear about what that protects: the checks run the repository's scripts as the agent left them, so code the
agent wrote can read these values while the checks run. Store only low-privilege, test-scoped credentials here
(a read-only package token, a test database), never production secrets.
"""

from __future__ import annotations

import re

from cryptography.fernet import Fernet, InvalidToken
from pydantic import SecretStr

from codefactory.core import ConfigError
from codefactory.store import TaskStore

_NAME = re.compile(r"^[A-Z_][A-Z0-9_]{0,63}$")
RESERVED_NAMES = frozenset(
    {"PATH", "HOME", "USER", "SHELL", "PWD", "LANG", "TERM", "SESSION_API_KEY", "GIT_ASKPASS", "LD_PRELOAD"}
)
MAX_VALUE_BYTES = 16 * 1024
MAX_SECRETS = 50


def check_name(name: str) -> str:
    if not _NAME.match(name) or name in RESERVED_NAMES or name.startswith(("CF_", "OH_", "OPENHANDS_")):
        raise ConfigError(
            "bad_secret_name",
            "A secret name is upper case letters, digits and underscores, and cannot be a reserved variable.",
        )
    return name


class Vault:
    def __init__(self, key: SecretStr) -> None:
        try:
            self._fernet = Fernet(key.get_secret_value().encode())
        except ValueError as error:
            raise ConfigError(
                "bad_vault_key", "CF_VAULT_KEY must be 32 url-safe base64-encoded bytes (Fernet.generate_key())."
            ) from error

    @staticmethod
    def generate_key() -> str:
        return Fernet.generate_key().decode()

    def encrypt(self, value: str) -> bytes:
        data = value.encode()
        if len(data) > MAX_VALUE_BYTES:
            raise ConfigError("secret_too_large", f"A secret value is at most {MAX_VALUE_BYTES // 1024} KB.")
        return self._fernet.encrypt(data)

    def decrypt(self, ciphertext: bytes) -> str:
        try:
            return self._fernet.decrypt(ciphertext).decode()
        except InvalidToken as error:
            raise ConfigError(
                "vault_key_mismatch", "A stored secret cannot be decrypted with this vault key."
            ) from error

    async def put(self, store: TaskStore, *, owner: str, repository: str, name: str, value: str) -> None:
        name = check_name(name)
        existing = await store.list_secret_names(owner=owner, repository=repository)
        if name not in existing and len(existing) >= MAX_SECRETS:
            raise ConfigError("too_many_secrets", f"A repository has at most {MAX_SECRETS} secrets.")
        await store.put_secret(owner=owner, repository=repository, name=name, ciphertext=self.encrypt(value))

    async def env_for(self, store: TaskStore, *, owner: str, repository: str) -> dict[str, str]:
        """Every secret of the workspace, decrypted, for the check commands' environment."""
        stored = await store.get_secrets(owner=owner, repository=repository)
        return {name: self.decrypt(ciphertext) for name, ciphertext in stored.items()}
