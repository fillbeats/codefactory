"""Agent profiles from ``profiles/*.yaml`` (D-9)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml  # pyright: ignore[reportMissingTypeStubs]
from pydantic import ValidationError

from codefactory.contracts import AgentProfile
from codefactory.core import ConfigError


def _load_yaml(text: str) -> object:
    loaded: Any = yaml.safe_load(text)  # pyright: ignore[reportUnknownMemberType]
    return loaded


class ProfileStore:
    """Reads and validates profiles. A profile's ``name`` must match its file name."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def names(self) -> list[str]:
        if not self.directory.is_dir():
            return []
        return sorted(p.stem for p in self.directory.glob("*.yaml"))

    def get(self, name: str) -> AgentProfile:
        path = self.directory / f"{name}.yaml"
        if "/" in name or "\\" in name or not path.is_file():
            available = ", ".join(self.names()) or "none"
            raise ConfigError("unknown_profile", f"No agent profile named {name!r}. Available: {available}.")
        try:
            data = _load_yaml(path.read_text(encoding="utf-8"))
        except yaml.YAMLError as e:  # pyright: ignore[reportUnknownMemberType]
            raise ConfigError("invalid_profile", f"Profile {name!r} is not valid YAML.") from e
        if not isinstance(data, dict):
            raise ConfigError("invalid_profile", f"Profile {name!r} must be a mapping.")
        try:
            profile = AgentProfile.model_validate(data)
        except ValidationError as e:
            first = e.errors()[0]
            where = ".".join(str(p) for p in first["loc"]) or "profile"
            raise ConfigError("invalid_profile", f"Profile {name!r}: {where}: {first['msg']}") from e
        if profile.name != name:
            raise ConfigError(
                "invalid_profile", f"Profile in {path.name} is named {profile.name!r}; it must be {name!r}."
            )
        return profile

    def list(self) -> list[AgentProfile]:
        """Every profile, validated (WS1-R2)."""
        return [self.get(n) for n in self.names()]

    def all(self) -> list[AgentProfile]:
        return self.list()
