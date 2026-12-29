"""Getting the sandbox image onto a user's own computer (D-61). Code Factory's own workers never need this: whoever
deploys them brings the image. A user who runs ``codefactory up`` cannot, and every task failed for want of it."""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from collections.abc import Callable, Iterable
from typing import Any, cast

from docker import errors
from docker.utils import parse_repository_tag
from requests.exceptions import RequestException

from codefactory.core import SandboxError, printable
from codefactory.sandbox.connection import connect

TELL_EVERY_S = 10.0
LOCAL_TAG = "local"
"""The tag of images built on the computer they are used on: there is nowhere to download one from."""


async def has_image(image: str) -> bool:
    def look() -> bool:
        client = connect()
        try:
            client.images.get(image)
        except errors.ImageNotFound:
            return False
        finally:
            client.close()
        return True

    return await asyncio.to_thread(look)


async def pull_image(image: str, *, say: Callable[[str], None], stop: asyncio.Event) -> bool:
    """Download ``image``, saying now and then how far it is. False when ``stop`` was set first (Docker keeps what it
    has). ``SandboxError`` says in a user's words why it cannot be had."""
    loop = asyncio.get_running_loop()
    done: asyncio.Future[None] = loop.create_future()
    given_up = threading.Event()

    def tell(text: str) -> None:
        loop.call_soon_threadsafe(say, text)

    def finish(error: Exception | None) -> None:
        if not done.done():
            done.set_exception(error) if error is not None else done.set_result(None)

    def work() -> None:
        error: Exception | None = None
        try:
            _pull(image, given_up, tell)
        except Exception as failed:
            error = failed
        with contextlib.suppress(RuntimeError):  # the command ended meanwhile
            loop.call_soon_threadsafe(finish, error)

    # A thread of its own that nobody waits for at the end: it reads until Docker writes its next line.
    threading.Thread(target=work, name="codefactory-pull", daemon=True).start()
    stopping = asyncio.create_task(stop.wait())
    try:
        await asyncio.wait([done, stopping], return_when=asyncio.FIRST_COMPLETED)
        if not done.done():
            return False
        await done
        return True
    finally:
        given_up.set()
        stopping.cancel()
        done.cancel()


def _pull(image: str, given_up: threading.Event, tell: Callable[[str], None]) -> None:
    repository, tag = parse_repository_tag(image)
    if tag == LOCAL_TAG:
        raise _not_available(image, "it was built on the server's own computer and is published nowhere")
    client = connect()
    try:
        lines = client.api.pull(repository, tag=tag or "latest", stream=True, decode=True)
        follow_pull(image, cast(Iterable[dict[str, Any]], lines), given_up, tell)
    except (errors.DockerException, RequestException, OSError) as error:
        raise _not_available(image, _reason(error)) from None
    finally:
        client.close()


def follow_pull(
    image: str, lines: Iterable[dict[str, Any]], given_up: threading.Event, tell: Callable[[str], None]
) -> None:
    """What Docker says while it downloads: a line for each layer again and again, or an error as the last one."""
    layers: dict[str, tuple[int, int]] = {}
    told = time.monotonic()
    for line in lines:
        if given_up.is_set():
            return
        if line.get("error"):
            raise _not_available(image, str(line["error"]))
        progress = cast(dict[str, Any], line.get("progressDetail") or {})
        if line.get("status") == "Downloading" and progress.get("total"):
            layers[str(line.get("id"))] = (int(progress.get("current") or 0), int(progress["total"]))
        elif line.get("status") in ("Download complete", "Pull complete") and str(line.get("id")) in layers:
            total = layers[str(line.get("id"))][1]
            layers[str(line.get("id"))] = (total, total)
        if layers and time.monotonic() - told >= TELL_EVERY_S:
            told = time.monotonic()
            have, all_of_it = (sum(values) / 1e9 for values in zip(*layers.values(), strict=True))
            tell(f"  {have:.1f} of {all_of_it:.1f} GB" if have < all_of_it else "  downloaded; unpacking")


def _reason(error: Exception) -> str:
    explanation = getattr(error, "explanation", None)
    return str(explanation or error)


def _not_available(image: str, reason: str) -> SandboxError:
    return SandboxError(
        "image_not_available",
        f"Tasks run in the image {printable(image)}. It is not on this computer and could not be downloaded: "
        f"{printable(reason)[:300].rstrip('.')}. Whoever runs your Code Factory publishes it.",
    )
