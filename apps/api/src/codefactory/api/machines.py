"""The machine tools Superfill calls (1.10.0, D-44): ``register_machine``, ``list_machines``, ``revoke_machine``,
and choosing where a new task runs (``machine`` on ``create_task`` / ``explain_code``, or the user's ``run_on``).

Registering is how a machine comes to exist: Superfill calls it once the signed-in user approved ``codefactory
login`` (with their second factor). Only the public key is stored; the machine proves it holds the private key on
every connect to the gateway.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any

from codefactory.contracts.machines import Machine, clean_label, fingerprint
from codefactory.contracts.tools import (
    ListMachinesInput,
    RegisterMachineInput,
    RevokeMachineInput,
    ToolFailure,
    ToolRequest,
    ToolSuccess,
)
from codefactory.core import Settings, new_id, user_settings
from codefactory.store import TaskStore

MAX_MACHINES_PER_USER = 20
ONLINE_BEATS = 3
"""A machine counts as online when the gateway recorded it within this many heartbeats."""

MACHINES_OFF = ToolFailure(
    code="machines_not_enabled", message="Running tasks on your own computers is not enabled on this server."
)

APPS_SINCE = (0, 2)
"""The first codefactory version that keeps web apps running (D-59)."""
_VERSION = re.compile(r"([0-9]{1,6})\.([0-9]{1,6})")


def enabled(settings: Settings | None) -> bool:
    return settings is not None and bool(settings.machine_public_url)


def only_machines(settings: Settings | None) -> bool:
    """No task runs on this server itself (D-85)."""
    return settings is not None and not settings.cloud_tasks


def gateway_url(settings: Settings) -> str:
    return (settings.machine_public_url or "").rstrip("/")


def is_online(machine: Machine, *, settings: Settings, now: datetime) -> bool:
    window = timedelta(seconds=settings.machine_heartbeat_s * ONLINE_BEATS)
    return machine.revoked_at is None and machine.last_seen_at is not None and now - machine.last_seen_at <= window


def no_apps(machine: Machine, *, settings: Settings | None) -> ToolFailure | None:
    """Why an app cannot be started on this machine; None when it can, as far as is known (it may never have been
    connected). An older command would run the task and leave nothing to open."""
    cloud = "" if only_machines(settings) else " Or run the app in the cloud."
    if machine.mode == "host":
        return ToolFailure(
            code="machine_without_docker",
            message=f'"{machine.name}" runs tasks without Docker, so an app would stop with its task. Start it with '
            f"codefactory up --mode docker.{cloud}",
        )
    version = _VERSION.match(machine.version or "")
    if version is not None and (int(version[1]), int(version[2])) < APPS_SINCE:
        update = f": curl -fsSL {gateway_url(settings)}/install.sh | sh" if settings is not None else ""
        return ToolFailure(
            code="machine_outdated",
            message=f'The codefactory command on "{machine.name}" is too old to keep an app running. Install it again '
            f"there{update}, then start codefactory up.{cloud}",
        )
    return None


def machine_view(machine: Machine, *, settings: Settings, now: datetime) -> dict[str, Any]:
    """A machine as Superfill shows it (no key, no owner)."""
    return {
        "id": machine.id,
        "name": machine.name,
        "platform": machine.platform,
        "fingerprint": machine.fingerprint,
        "created_at": machine.created_at.isoformat(),
        "last_seen_at": machine.last_seen_at.isoformat() if machine.last_seen_at else None,
        "online": is_online(machine, settings=settings, now=now),
        "mode": machine.mode,
        "version": machine.version,
        "slots": machine.slots,
        "revoked": machine.revoked_at is not None,
    }


def install_info(settings: Settings) -> dict[str, str]:
    return {"script_url": f"{gateway_url(settings)}/install.sh", "docker_image": settings.machine_image}


async def register_machine(
    store: TaskStore, settings: Settings | None, request: ToolRequest, payload: RegisterMachineInput, *, now: datetime
) -> ToolSuccess | ToolFailure:
    if settings is None or not enabled(settings):
        return MACHINES_OFF
    name = clean_label(payload.name)[:64]
    platform = clean_label(payload.platform)[:64]
    if not name:
        return ToolFailure(code="invalid_name", message="The machine needs a name.")
    existing = await store.list_machines(owner=request.user.id)
    if len(existing) >= MAX_MACHINES_PER_USER:
        return ToolFailure(
            code="too_many_machines",
            message=f"You have {len(existing)} machines; remove one on the plugin page before adding another.",
        )
    taken = {m.name.lower() for m in existing}
    unique, n = name, 2
    while unique.lower() in taken:  # names choose a machine for a task, so they stay unique per user
        suffix = f"-{n}"
        unique, n = name[: 64 - len(suffix)] + suffix, n + 1
    try:
        machine = await store.create_machine(
            Machine(
                id=new_id(),
                owner=request.user.id,
                name=unique,
                platform=platform or "unknown",
                public_key=payload.public_key,
                fingerprint=fingerprint(payload.public_key),
                created_at=now,
            )
        )
    except ValueError:
        return ToolFailure(code="key_in_use", message="This key is already registered. Run codefactory login again.")
    return ToolSuccess(
        data={"machine": machine_view(machine, settings=settings, now=now), "gateway_url": gateway_url(settings)},
        summary=f'Added the machine "{machine.name}".',
    )


async def list_machines(
    store: TaskStore, settings: Settings | None, request: ToolRequest, payload: ListMachinesInput, *, now: datetime
) -> ToolSuccess | ToolFailure:
    if settings is None or not enabled(settings):
        return MACHINES_OFF
    machines = [machine_view(m, settings=settings, now=now) for m in await store.list_machines(owner=request.user.id)]
    if machines:
        names = ", ".join(f'"{m["name"]}" ({"online" if m["online"] else "offline"})' for m in machines)
        summary = f"The user's machines: {names}. Pass a name as create_task's machine to run a task there."
    else:
        summary = "The user has no machines. They add one with codefactory login (see the Code Factory plugin page)."
    return ToolSuccess(
        data={"machines": machines, "gateway_url": gateway_url(settings), "install": install_info(settings)},
        summary=summary,
    )


async def revoke_machine(
    store: TaskStore, settings: Settings | None, request: ToolRequest, payload: RevokeMachineInput, *, now: datetime
) -> ToolSuccess | ToolFailure:
    if settings is None or not enabled(settings):
        return MACHINES_OFF
    machine = await store.revoke_machine(payload.machine_id, owner=request.user.id)
    if machine is None:
        return ToolFailure(code="not_found", message="No such machine.")
    return ToolSuccess(
        data={"machine": machine_view(machine, settings=settings, now=now)},
        summary=f'Removed the machine "{machine.name}". It can no longer connect; its waiting tasks were stopped.',
    )


async def choose_machine(
    store: TaskStore,
    settings: Settings | None,
    *,
    owner: str,
    asked: str | None,
    prefs: user_settings.UserSettings | None,
    now: datetime,
) -> tuple[Machine | None, ToolFailure | None]:
    """Where a new task runs: the machine asked for (name or id, or "cloud"), else the user's ``run_on``, else the
    cloud. A saved ``run_on`` naming a machine that is gone falls back to the cloud; one asked for by name must
    exist. Where there is no cloud (D-85), one of the user's machines, or what to do to have one."""
    wanted = asked if asked is not None else (prefs.run_on if prefs is not None else user_settings.CLOUD)
    if not wanted or wanted.strip().lower() == user_settings.CLOUD:
        return await _any_machine(store, settings, owner=owner, now=now) if only_machines(settings) else (None, None)
    if settings is None or not enabled(settings):
        return None, MACHINES_OFF if asked is not None else None
    machines = await store.list_machines(owner=owner)
    key = wanted.strip().lower()
    found = [m for m in machines if m.id == wanted.strip()] or [m for m in machines if m.name.lower() == key]
    if len(found) == 1:
        return found[0], None
    if asked is None:
        # The saved choice is gone: the cloud.
        return await _any_machine(store, settings, owner=owner, now=now) if only_machines(settings) else (None, None)
    names = ", ".join(f'"{m.name}"' for m in machines) or "none yet"
    return None, ToolFailure(
        code="unknown_machine", message=f'No machine named "{clean_label(wanted)[:64]}". Your machines: {names}.'
    )


async def _any_machine(
    store: TaskStore, settings: Settings | None, *, owner: str, now: datetime
) -> tuple[Machine | None, ToolFailure | None]:
    """The user's only machine, or the only one that is connected. A task for one that is not waits for it."""
    if settings is None or not enabled(settings):
        return None, MACHINES_OFF
    machines = await store.list_machines(owner=owner)
    online = [m for m in machines if is_online(m, settings=settings, now=now)]
    for these in (machines, online):
        if len(these) == 1:
            return these[0], None
    if not machines:
        return None, ToolFailure(
            code="no_machine",
            message="Tasks run on the user's own computer here, and none is connected yet. They add one on the Code "
            "Factory plugin page under Your machines: install the command, then codefactory login and codefactory up. "
            "Then ask again.",
        )
    names = ", ".join(f'"{m.name}"' for m in (online or machines))
    return None, ToolFailure(
        code="which_machine",
        message=f"Which computer should do it? The user has {names}. Ask them and pass the name as machine; they can "
        "also choose one for all tasks on the plugin page (Run tasks on).",
    )
