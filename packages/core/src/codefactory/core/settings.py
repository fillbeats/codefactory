"""Process settings from ``CF_*`` environment variables and a local ``.env`` (D-9)."""

import os
from pathlib import Path
from typing import Literal

from dotenv import dotenv_values
from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from codefactory.core.errors import ConfigError

DEFAULT_ENV_FILE = Path(".env")


class Settings(BaseSettings):
    """Settings for one Code Factory process. Agent behaviour lives in profiles, not here."""

    model_config = SettingsConfigDict(
        env_prefix="CF_", env_file=DEFAULT_ENV_FILE, env_file_encoding="utf-8", extra="ignore", frozen=True
    )

    vizhi_base_url: str | None = Field(default=None, description="Vizhi API host, e.g. https://api.vizhiops.gtools.in.")
    vizhi_api_key: SecretStr | None = Field(default=None, description="A dedicated Code Factory Vizhi token (D-8).")
    sandbox_image: str = Field(default="codefactory-sandbox:local", description="Image sandboxes are created from.")
    artifacts_dir: Path = Field(default=Path(".cf/runs"), description="Where run artifacts are written.")
    profiles_dir: Path = Field(default=Path("profiles"), description="Where agent profiles (YAML) are read from.")
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = Field(default="INFO", description="Lowest level logged.")
    log_format: Literal["console", "json"] = Field(
        default="console", description="console for people, json for services."
    )
    allow_version_mismatch: bool = Field(
        default=False, description="Run even if the agent-server version differs from the SDK (D-3). Debugging only."
    )

    @field_validator("vizhi_base_url")
    @classmethod
    def _strip_trailing_slash(cls, value: str | None) -> str | None:
        return value.rstrip("/") if value else None

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper_level(cls, value: object) -> object:
        return value.upper() if isinstance(value, str) else value

    def require_vizhi(self) -> tuple[str, SecretStr]:
        """Return the Vizhi base URL and key, or raise ``ConfigError`` naming what is missing."""
        missing = [
            name
            for name, value in (("CF_VIZHI_BASE_URL", self.vizhi_base_url), ("CF_VIZHI_API_KEY", self.vizhi_api_key))
            if not value
        ]
        if missing or self.vizhi_base_url is None or self.vizhi_api_key is None:
            raise ConfigError(
                "vizhi_not_configured",
                f"Set {' and '.join(missing)} in the environment or in .env (see README, Setup).",
            )
        return self.vizhi_base_url, self.vizhi_api_key


def lookup_env(name: str, *, env_file: Path | None = DEFAULT_ENV_FILE) -> str | None:
    """Read an environment variable by name, falling back to ``env_file``.

    Profiles name the variables that hold their model's URL and key (``ModelRef.base_url_env``, ``api_key_env``).
    Values in ``.env`` are not in ``os.environ``, so read them through this function. Empty values count as unset.
    """
    value = os.environ.get(name)
    if not value and env_file is not None and env_file.is_file():
        value = dotenv_values(env_file).get(name)
    return value or None


def lookup_secret(name: str, *, env_file: Path | None = DEFAULT_ENV_FILE) -> SecretStr | None:
    """Like ``lookup_env``, wrapped in ``SecretStr`` so it is not printed by accident."""
    value = lookup_env(name, env_file=env_file)
    return SecretStr(value) if value else None
