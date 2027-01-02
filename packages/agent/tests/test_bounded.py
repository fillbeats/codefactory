"""What a hostile or broken sandbox can make this process read: limited in size and time, whatever it sends."""

from __future__ import annotations

import gzip
import json
import threading
import time
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from openhands.sdk.conversation.impl.remote_conversation import WebSocketCallbackClient
from openhands.sdk.workspace.remote.base import RemoteWorkspace
from websockets.sync.server import ServerConnection, serve

from codefactory.agent import bounded
from codefactory.agent.bounded import (
    MIB,
    AnswerTooLarge,
    BoundedTransport,
    Kept,
    bound_client,
    let_go_of_events,
    run_command,
)
from codefactory.agent.openhands_engine import RemoteAgentWorkspace
from codefactory.core import AgentError


class Sandbox:
    """An agent-server that answers from a script. ``pages``: what each poll gives; a callable raises or builds one."""

    def __init__(self, pages: Iterator[Any] | list[Any]) -> None:
        self.pages = iter(pages)
        self.asked: list[httpx.Request] = []
        self.stopped = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.asked.append(request)
        if request.url.path.endswith("/start_bash_command"):
            return httpx.Response(200, json={"id": "c1"})
        if request.url.path.endswith("/stop"):
            self.stopped = True
            return httpx.Response(200, json={})
        page = next(self.pages, [])
        if isinstance(page, Exception):
            raise page
        if isinstance(page, httpx.Response):
            return page
        return httpx.Response(200, json={"items": page})


def out(order: int, stdout: str = "", *, stderr: str = "", exit_code: int | None = None) -> dict[str, Any]:
    return {"kind": "BashOutput", "order": order, "stdout": stdout, "stderr": stderr, "exit_code": exit_code}


def workspace(handler: Callable[[httpx.Request], httpx.Response], **limits: Any) -> RemoteWorkspace:
    remote = RemoteWorkspace(host="http://sandbox", api_key="k", working_dir="/w")
    remote._client = httpx.Client(  # pyright: ignore[reportPrivateUsage]
        base_url="http://sandbox", transport=BoundedTransport(httpx.MockTransport(handler), **limits)
    )
    return remote


@pytest.fixture(autouse=True)
def quick(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bounded, "POLL_SECONDS", 0.001)
    monkeypatch.setattr(bounded, "FINISH_MARGIN_SECONDS", 0.05)


def test_a_short_command_is_read_soon_and_a_long_one_is_asked_less_and_less_often(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slept: list[float] = []
    monkeypatch.setattr(bounded, "POLL_SECONDS", 0.1)
    monkeypatch.setattr("time.sleep", slept.append)
    sandbox = Sandbox([*[[] for _ in range(6)], [out(0, "done", exit_code=0)]])
    assert run_command(workspace(sandbox), "make", "/w", 5).stdout == "done"
    assert slept == [0.01, 0.02, 0.04, 0.08, 0.1, 0.1]


# ------------------------------------------------------------------------------------------------ what is kept


@pytest.mark.parametrize("piece", [1, 3, 7, 100])
def test_the_beginning_and_the_end_are_kept_however_the_text_arrives(piece: int) -> None:
    text = "".join(chr(97 + i % 26) for i in range(100))
    kept = Kept(head=10, tail=5)
    for at in range(0, len(text), piece):
        kept.add(text[at : at + piece])
    assert kept.text() == f"{text[:10]}\n…[85 characters left out]…\n{text[-5:]}"
    assert kept.cut


def test_a_text_that_fits_is_kept_as_it_is() -> None:
    kept = Kept(head=10, tail=5)
    for piece in ("", "0123456", "789ab", "cde"):
        kept.add(piece)
    assert kept.text() == "0123456789abcde"
    assert not kept.cut


# ------------------------------------------------------------------------------------------------ commands


def test_a_command_gives_its_output_and_exit_code() -> None:
    sandbox = Sandbox([[], [out(0, "one\n"), out(1, "", stderr="warn\n")], [out(2, "two\n", exit_code=3)]])
    result = run_command(workspace(sandbox), "make", "/w", 5)
    assert (result.exit_code, result.stdout, result.stderr, result.timed_out, result.cut) == (
        3, "one\ntwo\n", "warn\n", False, False,
    )  # fmt: skip
    assert json.loads(sandbox.asked[0].content) == {"command": "make", "timeout": 5, "cwd": "/w"}
    assert [r.url.params.get("order__gt") for r in sandbox.asked[1:]] == [None, None, "1"]


def test_output_without_end_costs_no_more_than_what_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Kept.__init__, "__defaults__", (3000, 1000))
    piece = "x" * 1000

    def flood() -> Iterator[Any]:
        for page in range(500):
            yield [out(page * 4 + i, piece) for i in range(4)]
        yield [out(2000, "the end", exit_code=0)]

    result = run_command(workspace(Sandbox(flood())), "yes", "/w", 30)
    assert result.exit_code == 0, "the command ran to its end and its exit code is true"
    assert result.cut
    assert result.stdout.endswith("the end")
    assert "characters left out" in result.stdout
    assert len(result.stdout) < 4100


def test_a_repeated_piece_counts_once() -> None:
    sandbox = Sandbox([[out(0, "a"), out(0, "a")], [out(0, "a"), out(1, "b", exit_code=0)]])
    assert run_command(workspace(sandbox), "x", "/w", 5).stdout == "ab"


def test_the_servers_own_timeout_is_a_timeout_not_a_failed_command() -> None:
    result = run_command(workspace(Sandbox([[out(0, "so far", exit_code=-1)]])), "sleep 9", "/w", 0)
    assert (result.timed_out, result.exit_code, result.stdout) == (True, None, "so far")
    early = run_command(workspace(Sandbox([[out(0, "", exit_code=-1)]])), "kill -HUP $$", "/w", 60)
    assert (early.timed_out, early.exit_code) == (False, -1)


def test_a_sandbox_that_never_reports_the_end_is_given_up_and_the_command_stopped() -> None:
    sandbox = Sandbox([])
    result = run_command(workspace(sandbox), "x", "/w", 0.05)
    assert result.timed_out
    assert sandbox.stopped


def test_a_short_break_in_the_connection_does_not_lose_the_command() -> None:
    broken: list[Any] = [httpx.ConnectError("down"), httpx.ReadTimeout("slow"), httpx.Response(502)]
    result = run_command(workspace(Sandbox([[out(0, "a")], *broken, [out(1, "b", exit_code=0)]])), "x", "/w", 5)
    assert (result.exit_code, result.stdout) == (0, "ab")


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(200, text="<html>"),
        httpx.Response(200, json=[]),
        httpx.Response(200, json={"items": [{"order": "0"}]}),
        httpx.Response(200, json={"items": [{"order": 0, "exit_code": "0"}]}),
        httpx.Response(404),
    ],
)
def test_nonsense_instead_of_output_ends_the_command(answer: httpx.Response) -> None:
    def pages() -> Iterator[Any]:
        while True:
            yield httpx.Response(answer.status_code, content=answer.content)

    result = run_command(workspace(Sandbox(pages())), "x", "/w", 30)
    assert result.exit_code == -1
    assert "stopped answering" in result.stderr


def test_a_command_that_does_not_start_says_so() -> None:
    result = run_command(workspace(lambda _: httpx.Response(500)), "x", "/w", 5)
    assert result.exit_code == -1
    assert "did not start" in result.stderr


# ------------------------------------------------------------------------------------------------ every answer


def endless(size: int = 64 * 1024) -> Iterator[bytes]:
    while True:
        yield b"x" * size


def test_every_answer_has_a_limit_in_size() -> None:
    remote = workspace(lambda _: httpx.Response(200, content=endless()), max_bytes=MIB, max_file_bytes=3 * MIB)
    with pytest.raises(AnswerTooLarge, match="larger than 1 MB"):
        remote.client.get("/api/conversations/x/events/search")
    with pytest.raises(AnswerTooLarge, match="larger than 3 MB"):
        remote.client.get("/api/file/download?path=/x")


def test_every_answer_has_a_limit_in_time() -> None:
    remote = workspace(lambda _: httpx.Response(200, content=endless(1)), max_seconds=0.05)
    with pytest.raises(AnswerTooLarge, match="too long"):
        remote.client.get("/api/x")


def test_a_compressed_answer_is_refused_before_it_is_unpacked() -> None:
    bomb = gzip.compress(b"\0" * (4 * MIB))
    remote = workspace(lambda _: httpx.Response(200, content=iter([bomb]), headers={"content-encoding": "gzip"}))
    with pytest.raises(AnswerTooLarge, match="compressed"):
        remote.client.get("/api/x")


async def test_a_file_that_is_too_large_is_one_clear_error() -> None:
    remote = workspace(lambda _: httpx.Response(200, content=endless()), max_file_bytes=MIB)
    with pytest.raises(AgentError) as caught:
        await RemoteAgentWorkspace(remote, "/w").download("/w/big")
    assert caught.value.code == "download_failed"


async def test_a_sandbox_that_is_gone_is_one_clear_error() -> None:
    def gone(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    ws = RemoteAgentWorkspace(workspace(gone), "/w")
    with pytest.raises(AgentError) as caught:
        await ws.upload(b"x", "/w/a")
    assert caught.value.code == "upload_failed"
    with pytest.raises(AgentError):
        await ws.download("/w/a")


def test_a_sandbox_that_is_cut_off_is_not_asked_again() -> None:
    """The SDK tries a server that does not answer again until the run's time limit; 410 ends that at once."""
    sandbox = Sandbox([])
    remote = workspace(sandbox)
    RemoteAgentWorkspace(remote, "/w").disconnect()
    assert remote.client.get("/api/conversations/1").status_code == 410
    result = run_command(remote, "true", "/w", 60)
    assert (result.exit_code, result.timed_out) == (-1, False)
    assert sandbox.asked == []


def test_a_request_that_waits_when_the_sandbox_is_cut_off_ends_the_same_way() -> None:
    def ends(_: httpx.Request) -> httpx.Response:
        bounded.cut_off(remote)
        raise httpx.ReadError("connection reset")

    remote = workspace(ends)
    assert remote.client.get("/api/conversations/1").status_code == 410


def test_the_engines_client_is_bounded_and_asks_for_plain_answers() -> None:
    remote = bound_client(RemoteWorkspace(host="http://sandbox:8000/", api_key="secret", working_dir="/w"))
    client = remote.client
    assert isinstance(client._transport, BoundedTransport)  # pyright: ignore[reportPrivateUsage]
    assert client.headers["accept-encoding"] == "identity"
    assert client.headers["x-session-api-key"] == "secret"
    assert str(client.base_url) == "http://sandbox:8000"
    assert remote.client is client, "the conversation gets this very client"


def test_a_session_closes_without_waiting_for_its_silent_event_socket() -> None:
    """The SDK's own stop() takes 5 s here: every task ended that much late."""
    connected, sandbox_gone = threading.Event(), threading.Event()

    def silent(_socket: ServerConnection) -> None:
        connected.set()
        sandbox_gone.wait(20)

    with serve(silent, "127.0.0.1", 0) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        port = server.socket.getsockname()[1]
        client = WebSocketCallbackClient(f"http://127.0.0.1:{port}", "c1", lambda _event: None)
        client.start()
        reader = client._thread  # pyright: ignore[reportPrivateUsage]
        assert reader is not None and connected.wait(10)

        started = time.monotonic()
        let_go_of_events(SimpleNamespace(_ws_client=client))
        client.stop()
        assert time.monotonic() - started < 1

        sandbox_gone.set()  # the socket closes: its thread ends too, and does not connect again
        reader.join(10)
        assert not reader.is_alive()


def test_a_conversation_without_an_event_socket_closes_as_before() -> None:
    let_go_of_events(SimpleNamespace(_ws_client=None))
    let_go_of_events(object())
