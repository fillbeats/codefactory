"""Connects the CLI's ports to the real implementations.

The real classes live in packages other workstreams build. They are looked up by name at run time, so the CLI builds
and tests before they exist, and starts working as soon as they are merged. Each lookup fails with a ``ConfigError``
that says which component is missing, so ``cf profiles`` still works while Docker support is absent, and so on.

``CF_CLI_SERVICES=package.module:factory`` replaces the whole set (the factory takes ``Settings`` and returns a
``Services``). The CLI's own subprocess tests use it to run ``cf`` against fakes.
"""

from __future__ import annotations

import importlib
import os
from collections.abc import Callable
from typing import cast

from codefactory.cli.ports import (
    Diagnostics,
    ProfileSource,
    Runner,
    RunnerOptions,
    SandboxAdmin,
    Services,
    ToolCallChecker,
)
from codefactory.core import ConfigError, Settings

SERVICES_ENV = "CF_CLI_SERVICES"


def _load(path: str, *, needed_for: str, provided_by: str) -> object:
    module_name, _, attr = path.rpartition(".")
    try:
        module = importlib.import_module(module_name)
        return getattr(module, attr)
    except (ImportError, AttributeError) as error:
        raise ConfigError(
            "component_missing",
            f"{needed_for} needs {path} ({provided_by}), which is not available in this installation yet.",
        ) from error


class DefaultServices:
    """The real implementations, found by name. Objects are created on first use and reused."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._profiles: ProfileSource | None = None
        self._docker: object | None = None

    def profiles(self) -> ProfileSource:
        if self._profiles is None:
            store = _load("codefactory.runner.ProfileStore", needed_for="Profiles", provided_by="WS-3 M5c")
            self._profiles = cast(ProfileSource, cast(type, store)(self._settings.profiles_dir))
        return self._profiles

    def runner(self, options: RunnerOptions) -> Runner:
        build = cast(
            Callable[..., object],
            _load("codefactory.runner.build_task_runner", needed_for="Running tasks", provided_by="WS-3 M5c"),
        )
        return cast(Runner, build(self._settings, console=options.console, keep_sandbox=options.keep_sandbox))

    def _docker_provider(self, needed_for: str) -> object:
        if self._docker is None:
            provider = _load("codefactory.sandbox.DockerSandboxProvider", needed_for=needed_for, provided_by="WS-2 M3b")
            self._docker = cast(type, provider)()
        return self._docker

    def sandboxes(self) -> SandboxAdmin:
        return cast(SandboxAdmin, self._docker_provider("Managing sandboxes"))

    def diagnostics(self) -> Diagnostics:
        return cast(Diagnostics, self._docker_provider("Checking Docker"))

    def tool_checker(self) -> ToolCallChecker:
        check = _load(
            "codefactory.agent.toolcheck.check_tool_calling", needed_for="The tool-call check", provided_by="WS-3 M5b"
        )
        return cast(ToolCallChecker, check)


def load_services(settings: Settings) -> Services:
    """The services to use: ``CF_CLI_SERVICES`` if set, else the real implementations."""
    override = os.environ.get(SERVICES_ENV)
    if not override:
        return DefaultServices(settings)
    module_name, _, attr = override.partition(":")
    try:
        factory = getattr(importlib.import_module(module_name), attr)
    except (ImportError, AttributeError, ValueError) as error:
        raise ConfigError("bad_services_override", f"{SERVICES_ENV}={override!r} cannot be loaded.") from error
    return cast(Services, factory(settings))
