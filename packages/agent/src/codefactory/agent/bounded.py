"""What a sandbox may make this process read.

The agent runs whatever a repository says, as the same user as the agent-server in its sandbox: it can print without
end, and it can stop that server and answer in its place. This process serves several users' tasks, so nothing from a
sandbox may grow without a limit here:

- ``bound_client``: every HTTP answer of the sandbox, whoever in the SDK asks for it, has a limit in size and time.
- ``run_command``: a command's output is read in small pages and only its beginning and its end are kept. The command
  itself runs to its end, so its exit code is still true. (The SDK's own ``execute_command`` collects everything:
  measured, a check that prints without end took 30 MB of the worker's memory per second.)
- ``let_go_of_events``: a session closes at once, not after the SDK's 5 s wait for its silent event socket.
- ``cut_off``: once the sandbox is gone, every request is answered "410 Gone" here, at once. The SDK tries a server that
  does not answer again every second for the rest of the task's time limit, and only an answer like this ends that.

The WebSocket of the conversation has the SDK's own limit of 16 MB per message.
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Iterator
from typing import Any

import httpx
from openhands.sdk.conversation.impl.remote_conversation import WebSocketCallbackClient
from openhands.sdk.workspace.remote.base import RemoteWorkspace

from codefactory.agent.types import CommandResult
from codefactory.core import get_logger

log = get_logger(__name__)

MIB = 1024 * 1024
MAX_ANSWER_BYTES = 64 * MIB
MAX_FILE_BYTES = 100 * MIB
"""The largest file that is ever copied out: the bundle of a change (``repo.delivery.MAX_BUNDLE_BYTES``)."""
MAX_ANSWER_SECONDS = 300.0
_FILE_PATH = "/file/download"
GONE = "The sandbox is gone."

KEEP_HEAD_CHARS = 6 * MIB
KEEP_TAIL_CHARS = 1 * MIB
"""More than the runner keeps of a patch (5 MB, its beginning) or shows of a check (its end)."""
PAGE_EVENTS = 4  # the server cuts output into pieces of at most 1 MB
FIRST_POLL_SECONDS = 0.01  # most of the runner's commands (git, a test of a file) end in a few milliseconds
POLL_SECONDS = 0.1
POLL_FAILURES = 5  # in a row; a short break in the connection does not lose a check
FINISH_MARGIN_SECONDS = 15.0  # the server ends the command at its timeout; this long to hear about it


class AnswerTooLarge(httpx.TransportError):
    """The sandbox sent more than any honest answer holds, or took longer."""


class _Counted(httpx.SyncByteStream):
    def __init__(self, inner: httpx.SyncByteStream, max_bytes: int, max_seconds: float) -> None:
        self._inner = inner
        self._max_bytes = max_bytes
        self._max_seconds = max_seconds

    def __iter__(self) -> Iterator[bytes]:
        total = 0
        until = time.monotonic() + self._max_seconds
        for chunk in self._inner:
            total += len(chunk)
            if total > self._max_bytes:
                raise AnswerTooLarge(f"The sandbox's answer is larger than {self._max_bytes // MIB} MB.")
            if time.monotonic() > until:
                raise AnswerTooLarge("The sandbox's answer took too long.")
            yield chunk

    def close(self) -> None:
        self._inner.close()


class BoundedTransport(httpx.BaseTransport):
    """Any transport, with a limit on each answer. Compressed answers are refused: a small one can unpack to
    gigabytes, and the client asks for none."""

    def __init__(
        self,
        inner: httpx.BaseTransport,
        *,
        max_bytes: int = MAX_ANSWER_BYTES,
        max_file_bytes: int = MAX_FILE_BYTES,
        max_seconds: float = MAX_ANSWER_SECONDS,
    ) -> None:
        self._inner = inner
        self._max_bytes = max_bytes
        self._max_file_bytes = max_file_bytes
        self._max_seconds = max_seconds
        self._gone = False

    def cut_off(self) -> None:
        """The sandbox is gone. Safe from any thread."""
        self._gone = True

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if self._gone:
            return httpx.Response(410, json={"detail": GONE}, request=request)
        try:
            response = self._inner.handle_request(request)
        except httpx.TransportError:
            if self._gone:  # it ended while this request was waiting
                return httpx.Response(410, json={"detail": GONE}, request=request)
            raise
        if response.headers.get("content-encoding", "identity").strip().lower() != "identity":
            response.close()
            raise AnswerTooLarge("The sandbox sent a compressed answer, which was not asked for.")
        limit = self._max_file_bytes if request.url.path.endswith(_FILE_PATH) else self._max_bytes
        assert isinstance(response.stream, httpx.SyncByteStream)  # noqa: S101 - what a sync transport returns
        response.stream = _Counted(response.stream, limit, self._max_seconds)
        return response

    def close(self) -> None:
        self._inner.close()


def cut_off(remote: RemoteWorkspace) -> None:
    """See ``BoundedTransport.cut_off``: for the workspace and the conversation that uses its client."""
    transport = remote.client._transport  # pyright: ignore[reportPrivateUsage]
    if isinstance(transport, BoundedTransport):
        transport.cut_off()


def let_go_of_events(conversation: object) -> None:
    """Before closing a conversation: its event socket is not waited for.

    The SDK gives the socket's thread 5 s to end, but that thread looks at its stop flag only when another message
    comes, and after a run none does: every task ended 5 s late. The flag is set here; the thread ends with the
    socket, so with the sandbox at the latest."""
    client = getattr(conversation, "_ws_client", None)
    if isinstance(client, WebSocketCallbackClient):
        client._stop.set()  # pyright: ignore[reportPrivateUsage]
        client._thread = None  # pyright: ignore[reportPrivateUsage] - stop() then has nothing to wait for


def bound_client(remote: RemoteWorkspace) -> RemoteWorkspace:
    """Give the workspace the client it and its conversation use, with ``BoundedTransport`` under it. Everything else
    is as in ``RemoteWorkspace.client``."""
    options: dict[str, Any] = dict(remote._client_options)  # pyright: ignore[reportPrivateUsage]
    options["headers"] = {**options.get("headers", {}), "accept-encoding": "identity"}
    limits = httpx.Limits(max_connections=remote.max_connections)
    remote._client = httpx.Client(  # pyright: ignore[reportPrivateUsage]
        base_url=remote.host,
        timeout=httpx.Timeout(connect=10.0, read=remote.read_timeout, write=10.0, pool=10.0),
        transport=BoundedTransport(httpx.HTTPTransport(limits=limits)),
        **options,
    )
    return remote


class Kept:
    """The beginning and the end of a text that arrives in pieces."""

    def __init__(self, head: int = KEEP_HEAD_CHARS, tail: int = KEEP_TAIL_CHARS) -> None:
        self._head_max = head
        self._tail_max = tail
        self._head: list[str] = []
        self._head_len = 0
        self._tail: deque[str] = deque()
        self._tail_len = 0
        self.left_out = 0

    def add(self, text: str) -> None:
        room = self._head_max - self._head_len
        if room > 0:
            self._head.append(text[:room])
            self._head_len += len(self._head[-1])
            text = text[room:]
        if not text:
            return
        self._tail.append(text)
        self._tail_len += len(text)
        while self._tail_len - len(self._tail[0]) >= self._tail_max:
            self.left_out += len(self._tail[0])
            self._tail_len -= len(self._tail.popleft())

    def text(self) -> str:
        head, tail = "".join(self._head), "".join(self._tail)
        extra = max(0, len(tail) - self._tail_max)
        left_out = self.left_out + extra
        if not left_out:
            return head + tail
        return f"{head}\n…[{left_out} characters left out]…\n{tail[extra:]}"

    @property
    def cut(self) -> bool:
        return self.left_out > 0 or self._tail_len > self._tail_max


def run_command(remote: RemoteWorkspace, command: str, cwd: str, timeout_s: float) -> CommandResult:
    """Run a shell command in the sandbox and wait for it. Never raises: a sandbox that cannot be reached or answers
    nonsense gives exit code -1 and the reason, as the SDK's own method does."""
    stdout, stderr = Kept(), Kept()
    started = time.monotonic()

    def result(exit_code: int | None, *, timed_out: bool = False, note: str = "") -> CommandResult:
        if note:
            stderr.add(note)
        return CommandResult(
            exit_code=None if timed_out else exit_code,
            stdout=stdout.text(),
            stderr=stderr.text(),
            timed_out=timed_out,
            cut=stdout.cut or stderr.cut,
        )

    try:
        command_id: str = remote._execute(  # pyright: ignore[reportPrivateUsage]
            remote._start_command_generator(command, cwd, timeout_s)  # pyright: ignore[reportPrivateUsage]
        )
    except Exception as error:
        log.warning("sandbox_command_not_started", error=type(error).__name__)
        return result(-1, note="The sandbox did not start the command.")

    last, failures, wait = -1, 0, FIRST_POLL_SECONDS
    while time.monotonic() - started < timeout_s + FINISH_MARGIN_SECONDS:
        try:
            items = _page(remote, command_id, after=last)
            failures = 0
        except Exception as error:
            failures += 1
            log.warning("sandbox_output_not_read", error=type(error).__name__, failures=failures)
            if failures >= POLL_FAILURES or isinstance(error, AnswerTooLarge):
                _stop(remote, command_id)
                return result(-1, note="The sandbox stopped answering while the command ran.")
            time.sleep(POLL_SECONDS * 2**failures)
            continue
        progress = False
        for order, out, err, exit_code in items:
            if order <= last:
                continue  # sent twice, or out of order: never counted twice
            last, progress = order, True
            stdout.add(out)
            stderr.add(err)
            if exit_code is not None:
                # The server reports its own timeout as -1 and nothing else (the SDK's method took that for a
                # command that failed). A process killed by SIGHUP is -1 too, but not at the time limit.
                timed_out = exit_code == -1 and time.monotonic() - started >= timeout_s
                return result(exit_code, timed_out=timed_out)
        if not (progress and len(items) == PAGE_EVENTS):
            time.sleep(min(wait, POLL_SECONDS))
            wait = min(wait * 2, POLL_SECONDS)
    _stop(remote, command_id)
    return result(None, timed_out=True)


def _page(remote: RemoteWorkspace, command_id: str, *, after: int) -> list[tuple[int, str, str, int | None]]:
    response = remote.client.get(
        "/api/bash/bash_events/search",
        params={
            "kind__eq": "BashOutput", "command_id__eq": command_id, "sort_order": "TIMESTAMP", "limit": PAGE_EVENTS,
            **({"order__gt": after} if after >= 0 else {}),
        },
        timeout=60.0,
    )  # fmt: skip
    response.raise_for_status()
    out: list[tuple[int, str, str, int | None]] = []
    for item in response.json()["items"]:
        order, code = item["order"], item.get("exit_code")
        if not isinstance(order, int) or not (code is None or isinstance(code, int)):
            raise ValueError("not a command's output")
        out.append((order, str(item.get("stdout") or ""), str(item.get("stderr") or ""), code))
    return out


def _stop(remote: RemoteWorkspace, command_id: str) -> None:
    """Best effort: the sandbox is destroyed with everything in it anyway."""
    try:
        remote._execute(remote._stop_command_generator(command_id))  # pyright: ignore[reportPrivateUsage]
    except Exception as error:
        log.debug("sandbox_command_not_stopped", error=type(error).__name__)
