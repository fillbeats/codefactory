"""Users' own model tokens (D-101): saved on Superfill's plugin page, so that a user's tasks are charged to that user.

A token is sealed for the workers' public key (HPKE, RFC 9180). The API can seal one and cannot open any: it has only
that key (``CF_USER_TOKENS_PUBLIC_KEY``). The worker and the machine gateway open it with ``CF_USER_TOKENS_KEY`` when
they grant a task its model access, and it stays with the model proxy: never in a sandbox, a task or a log.

They are kept with the workspace secrets, in a workspace no repository can have (``@user``; repositories are
``owner/name``). ``cf secrets rm VIZHI_TOKEN --owner <user> --repo @user`` removes one.
"""

from __future__ import annotations

import base64
import re

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hpke
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from pydantic import SecretStr

from codefactory.contracts import ModelRef
from codefactory.core import ConfigError, Settings, lookup_secret
from codefactory.core.user_settings import VIZHI_KEY_ENV, is_vizhi
from codefactory.store.base import TaskStore

USER_SCOPE = "@user"
VIZHI_TOKEN = "VIZHI_TOKEN"  # noqa: S105 - its name, not a token
_SUITE = hpke.Suite(hpke.KEM.X25519, hpke.KDF.HKDF_SHA256, hpke.AEAD.CHACHA20_POLY1305)
_STORED = re.compile(rb"v1:([A-Za-z0-9_\-]{0,4}):(.+)", re.DOTALL)
_HINT_CHARS = 4
_MIN_CHARS_FOR_HINT = 16


def new_keys() -> tuple[str, str]:
    """A new pair: ``(CF_USER_TOKENS_KEY, CF_USER_TOKENS_PUBLIC_KEY)``."""
    key = X25519PrivateKey.generate()
    return _text(key.private_bytes_raw()), _text(key.public_key().public_bytes_raw())


def sealer_from_settings(settings: Settings) -> TokenSealer | None:
    """What the API needs, or None when users' own tokens are off. A server with only the private key has the public
    one too (a computer where everything runs together)."""
    if settings.user_tokens_public_key:
        return TokenSealer(X25519PublicKey.from_public_bytes(_raw(settings.user_tokens_public_key, public=True)))
    if settings.user_tokens_key is not None:
        return TokenSealer(_private(settings.user_tokens_key).public_key())
    return None


def tokens_from_settings(settings: Settings, store: TaskStore) -> UserTokens | None:
    """What the worker and the machine gateway need, or None when users' own tokens are off. Half a set-up is refused:
    users would save tokens that nothing uses, and their tasks would be charged to the server."""
    if settings.user_tokens_key is None:
        if settings.user_tokens_public_key:
            raise ConfigError(
                "user_tokens_key_missing",
                "CF_USER_TOKENS_PUBLIC_KEY lets users save their Vizhi token: set CF_USER_TOKENS_KEY too, to use them.",
            )
        return None
    key = _private(settings.user_tokens_key)
    public = settings.user_tokens_public_key
    if public and _raw(public, public=True) != key.public_key().public_bytes_raw():
        raise ConfigError(
            "user_tokens_keys_differ", "CF_USER_TOKENS_PUBLIC_KEY and CF_USER_TOKENS_KEY are not of the same pair."
        )
    return UserTokens(store, settings.user_tokens_key)


class TokenSealer:
    """Saves tokens and says which are saved. Cannot read them."""

    def __init__(self, public_key: X25519PublicKey) -> None:
        self._key = public_key

    def seal(self, value: str, *, owner: str, name: str) -> bytes:
        # The last characters stay readable, so that the user can tell which token they saved.
        hint = value[-_HINT_CHARS:] if len(value) >= _MIN_CHARS_FOR_HINT else ""
        hint = hint if re.fullmatch(r"[A-Za-z0-9_\-]*", hint) else ""
        return b"v1:" + hint.encode() + b":" + _SUITE.encrypt(value.encode(), self._key, _context(owner, name, hint))

    async def put(self, store: TaskStore, *, owner: str, name: str, value: str) -> None:
        sealed = self.seal(value, owner=owner, name=name)
        await store.put_secret(owner=owner, repository=USER_SCOPE, name=name, ciphertext=sealed)

    async def remove(self, store: TaskStore, *, owner: str, name: str) -> None:
        await store.delete_secret(owner=owner, repository=USER_SCOPE, name=name)

    async def saved(self, store: TaskStore, *, owner: str) -> dict[str, str]:
        """Name → how it ends (``…ab12``) of every token the user saved."""
        stored = await store.get_secrets(owner=owner, repository=USER_SCOPE)
        return {
            name: "…" + (m.group(1).decode() if (m := _STORED.fullmatch(data)) else "") for name, data in stored.items()
        }


class UserTokens:
    """Opens them, where tasks are given their model access."""

    def __init__(self, store: TaskStore, key: SecretStr) -> None:
        self._store = store
        self._key = _private(key)

    async def for_model(self, owner: str, model: ModelRef) -> SecretStr | None:
        """The key ``owner``'s task calls ``model`` with; None: the server's own.

        A saved token that cannot be read stops the task. Going on with the server's would charge somebody else."""
        if not is_vizhi(model):
            return None
        stored = (await self._store.get_secrets(owner=owner, repository=USER_SCOPE)).get(VIZHI_TOKEN)
        if stored is None:
            if lookup_secret(VIZHI_KEY_ENV) is None:
                raise ConfigError(
                    "vizhi_token_needed", "Add your Vizhi token in Code Factory's settings, then start the task again."
                )
            return None
        return SecretStr(self.open(stored, owner=owner, name=VIZHI_TOKEN))

    def open(self, stored: bytes, *, owner: str, name: str) -> str:
        parts = _STORED.fullmatch(stored)
        try:
            if parts is None:
                raise ValueError("not a sealed token")
            return _SUITE.decrypt(parts[2], self._key, _context(owner, name, parts[1].decode())).decode()
        except (InvalidTag, ValueError) as error:
            raise ConfigError(
                "vizhi_token_unreadable",
                "This server can no longer read your saved Vizhi token. Save it again in Code Factory's settings.",
            ) from error


def _context(owner: str, name: str, hint: str) -> bytes:
    """What a sealed token belongs to: moved to another user's row, it does not open."""
    return "\0".join(("codefactory user token v1", name, owner, hint)).encode()


def _text(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode()


def _raw(text: str, *, public: bool = False) -> bytes:
    try:
        raw = base64.b64decode(text.strip(), altchars=b"-_", validate=True)
    except ValueError:
        raw = b""
    if len(raw) != 32:
        name = "CF_USER_TOKENS_PUBLIC_KEY" if public else "CF_USER_TOKENS_KEY"
        raise ConfigError("bad_user_tokens_key", f"{name} is not a key: cf secrets keygen --user-tokens makes a pair.")
    return raw


def _private(key: SecretStr) -> X25519PrivateKey:
    return X25519PrivateKey.from_private_bytes(_raw(key.get_secret_value()))
