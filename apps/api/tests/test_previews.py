"""Screenshots of the UI a task built (contracts 1.8.0): listed on the card and in get_task, served one by one by
get_preview to the task's owner only; and the card's approve action while a task waits for approval."""

from __future__ import annotations

import base64
from pathlib import Path

import pytest
from pydantic import SecretStr

from codefactory.contracts import TaskStatus
from codefactory.core import Settings
from codefactory.runner import LocalArtifactStore
from codefactory.store import MemoryTaskStore

from .conftest import SECRET, Superfill
from .test_tools import created, result

JPEG = b"\xff\xd8\xff\xe0fake-jpeg"


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(  # pyright: ignore[reportCallIssue]
        _env_file=None,  # pyright: ignore[reportCallIssue]
        superfill_secret=SecretStr(SECRET),
        github_git_url="https://github.com",
        artifacts_dir=tmp_path,
    )


async def with_previews(superfill: Superfill, store: MemoryTaskStore, settings: Settings) -> str:
    task_id = await created(superfill)
    shots = ["home-desktop.jpg", "home-mobile.jpg"]
    await store.update_task(
        task_id,
        status=TaskStatus.awaiting_approval,
        result=result(task_id).model_copy(update={"previews": shots}),
    )
    artifacts = LocalArtifactStore(settings.artifacts_dir)
    for name in shots:
        await artifacts.write_bytes(task_id, f"previews/{name}", JPEG)
    return task_id


async def test_the_card_lists_the_screenshots_and_offers_approve(
    superfill: Superfill, store: MemoryTaskStore, settings: Settings
) -> None:
    task_id = await with_previews(superfill, store, settings)
    response = await superfill.ok("get_task", {"task_id": task_id})
    assert response["card"]["previews"] == ["home-desktop.jpg", "home-mobile.jpg"]
    assert response["card"]["actions"] == ["approve"]
    assert response["data"]["previews"] == ["home-desktop.jpg", "home-mobile.jpg"]
    await superfill.ok("approve_task", {"task_id": task_id})
    after = await superfill.ok("get_task", {"task_id": task_id})
    assert "actions" not in after["card"]  # nothing to approve any more
    assert after["card"]["previews"] == ["home-desktop.jpg", "home-mobile.jpg"]


async def test_get_preview_serves_a_listed_screenshot_to_the_owner_only(
    superfill: Superfill, store: MemoryTaskStore, settings: Settings
) -> None:
    task_id = await with_previews(superfill, store, settings)
    shot = await superfill.ok("get_preview", {"task_id": task_id, "name": "home-mobile.jpg"})
    assert shot["data"]["mime"] == "image/jpeg"
    assert base64.b64decode(shot["data"]["base64"]) == JPEG
    other = await superfill.fail("get_preview", {"task_id": task_id, "name": "home-mobile.jpg"}, user="user-b")
    assert other["code"] == "task_not_found"
    unlisted = await superfill.fail("get_preview", {"task_id": task_id, "name": "secret.jpg"})
    assert unlisted["code"] == "preview_not_found"
    escape = await superfill.fail("get_preview", {"task_id": task_id, "name": "../../etc/passwd.png"})
    assert escape["code"] == "invalid_input"


async def test_a_task_without_screenshots_has_a_card_as_before(superfill: Superfill, store: MemoryTaskStore) -> None:
    task_id = await created(superfill)
    response = await superfill.ok("get_task", {"task_id": task_id})
    assert "previews" not in response["card"] and "previews" not in response["data"]
