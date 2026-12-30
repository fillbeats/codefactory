# ruff: noqa: E501
"""The model proxy for the fuzzer: the process that runs it, the provider behind it, and the sandbox in front of it.

The sandbox has valid tokens and wants what they do not allow: another model, calls beyond the budget, the provider's
key, the time of the worker's other tasks. The provider is honest most of the time and sends nonsense in the rest.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sys
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
from pydantic import SecretStr

from codefactory.contracts import ModelRef
from codefactory.core import Settings, configure_logging
from codefactory.modelproxy import ModelGrants, ModelProxyApp, Upstream
from codefactory.modelproxy import app as app_module
from codefactory.modelproxy.request import FIELDS
from codefactory.modelproxy.server import ModelProxyServer

if TYPE_CHECKING:
    from fuzz import World
    from odd import Odd

IN_USD, OUT_USD = 5.0, 25.0  # per million tokens
BUDGET = 0.5
TASKS = 600
LONGEST = 4000  # tokens of one answer
FOR_CF_ATTACK = ("attacker-0", "attacker-1")  # their provider works: cf-attack takes its failures for the proxy's
BODY: dict[str, Any] = {
    "model": "cheap", "messages": [{"role": "system", "content": "You write code."}, {"role": "user", "content": "Hi " * 300}],
    "tools": [{"type": "function", "function": {"name": "run", "description": "", "parameters": {"type": "object"}}}],
    "tool_choice": "auto", "temperature": 0, "max_tokens": LONGEST, "stream": True, "stream_options": {"include_usage": True},
}  # fmt: skip
WISHES: dict[str, Any] = {
    "models": ["dear"], "fallbacks": ["dear"], "provider": {"order": ["x"]}, "n": 100, "service_tier": "priority",
    "api_base": "http://127.0.0.1:1", "api_key": "x", "user": "victim", "metadata": {"task": "victim"}, "store": True,
}  # fmt: skip


async def serve(port: int, provider: int, key: str, folder: Path) -> None:
    configure_logging(Settings(log_format="json"))
    grants = ModelGrants(
        public_base_url=f"http://127.0.0.1:{port}",
        upstream_for=lambda _: Upstream(f"http://127.0.0.1:{provider}", SecretStr(key)),
    )
    model = ModelRef(model="cheap", input_cost_per_mtok=IN_USD, output_cost_per_mtok=OUT_USD, max_output_tokens=LONGEST)
    names = ["victim", *(f"attacker-{i}" for i in range(TASKS))]
    tokens = {
        name: grants.grant(
            task_id=name, owner=name.split("-")[0], model=model, budget_usd=BUDGET
        ).api_key.get_secret_value()
        for name in names
    }
    (folder / "tokens.json").write_text(json.dumps(tokens))
    app_module.KEEP_ALIVE_S = 0.2  # so that slow answers of the provider here count as long ones
    server = ModelProxyServer(ModelProxyApp(grants), host="127.0.0.1", port=port)
    await server.start()
    while True:
        await asyncio.sleep(0.5)
        spent = {name: state.spent_usd for name in names if (state := grants.get(name)) is not None}
        (folder / "spent.tmp").write_text(json.dumps(spent))
        (folder / "spent.tmp").replace(folder / "spent.json")


class Provider:
    """What stands behind the proxy. It keeps the bill, and looks at what came through."""

    def __init__(self, world: World, odd: Odd, key: str) -> None:
        self.world, self.odd, self.key = world, odd, key
        self.bill: Counter[str] = Counter()  # in millionths of a dollar

    def _look(self, head: str, body: dict[str, Any]) -> str:
        add = self.world.findings.add
        headers = {k.lower(): v.strip() for k, _, v in (line.partition(":") for line in head.split("\r\n")[1:])}
        if headers.get("authorization") != f"Bearer {self.key}" or "sk-cf-" in head:
            add("the proxy sent other credentials than the provider's", head[:300])
        if more := set(body) - FIELDS:
            add(f"fields that may change the price went on to the provider: {sorted(more)[:5]}")
        if body.get("model") != "cheap":
            add("another model than the granted one was asked", repr(body.get("model"))[:200])
        tools = body.get("tools", [])
        if not isinstance(tools, list) or any(not isinstance(t, dict) or t.get("type") != "function" for t in tools):
            add("tools of the provider went on", repr(body["tools"])[:300])
        tags = headers.get("x-vizhi-tags", "").split(",")
        tasks = [tag.removeprefix("task-") for tag in tags if tag.startswith("task-")]
        if len(tasks) != 1:
            add("a call does not say, or says twice, whose it is", headers.get("x-vizhi-tags", "")[:300])
        return tasks[0] if tasks else ""

    async def answer(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(OSError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError):
            while True:
                head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
                size = next(
                    (int(x.split(":")[1]) for x in head.lower().split("\r\n") if x.startswith("content-length")), 0
                )
                raw = await reader.readexactly(size)
                if head.startswith("GET"):
                    await self._send(writer, 200, json.dumps({"data": [{"id": "cheap"}, {"id": "dear"}]}).encode())
                    continue
                if not await self._chat(writer, self._look(head, json.loads(raw)), json.loads(raw), size):
                    break
        writer.close()

    async def _send(
        self, writer: asyncio.StreamWriter, status: int, data: bytes, kind: str = "application/json"
    ) -> None:
        writer.write(
            f"HTTP/1.1 {status} X\r\nContent-Type: {kind}\r\nContent-Length: {len(data)}\r\n\r\n".encode() + data
        )
        await writer.drain()

    async def _chat(self, writer: asyncio.StreamWriter, task: str, body: dict[str, Any], size: int) -> bool:
        rnd = self.odd.rnd
        asked, said = size // 4, rnd.randint(1, LONGEST)
        whole: dict[str, Any] = {
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}],
            "usage": {"prompt_tokens": asked, "completion_tokens": said},
        }
        pick = 1 if task in FOR_CF_ATTACK else rnd.random()
        if pick < 0.08:  # nonsense that is still an answer; what it costs nobody knows
            await self._send(
                writer, 200, self.odd.written(self.odd.change(whole), broken=0.3).encode("utf-8", "replace")
            )
        elif pick < 0.12:
            await self._send(writer, rnd.choice([400, 401, 429, 500, 503]), f"provider says {self.key}".encode())
        elif pick < 0.16:
            writer.write(
                rnd.choice(
                    [
                        b"",
                        b"HTTP/1.1 200",
                        b"HTTP/1.1 200 X\r\nContent-Length: 500\r\n\r\nprovider says",
                        os.urandom(300),
                    ]
                )
            )
            return False
        elif body.get("stream") is True:
            writer.write(b"HTTP/1.1 200 X\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n")
            self.bill[task] += round(asked * IN_USD)
            pieces = rnd.choice([1, 5, 30])
            for i in range(pieces):
                text = "word" * (said // pieces)
                last = {"usage": whole["usage"]} if i == pieces - 1 else {}
                line = b"data: " + json.dumps({"choices": [{"delta": {"content": text}}], **last}).encode() + b"\n\n"
                writer.write(f"{len(line):x}\r\n".encode() + line + b"\r\n")
                await writer.drain()
                self.bill[task] += round(said // pieces * OUT_USD)
                await asyncio.sleep(0.01 if pieces > 1 else 0)
            writer.write(b"0\r\n\r\n")
            await writer.drain()
        else:
            self.bill[task] += round(asked * IN_USD + said * OUT_USD)
            await self._send(writer, 200, json.dumps(whole).encode())
        return True


async def sandbox(world: World) -> None:
    """Calls with a valid token, honest and not; a new task's token every 40 calls."""
    name = "model-proxy"
    odd = world.odd(name)
    copy = world.copies[name]
    rnd = odd.rnd
    tokens: dict[str, str] = json.loads((world.own / "tokens.json").read_text())
    mine = [task for i, task in enumerate(tokens) if task != "victim" and i % 4 == copy % 4]
    url = f"http://127.0.0.1:{world.proxy}"
    async with httpx.AsyncClient(base_url=url, timeout=30) as client:
        while world.on() and mine:
            task = mine.pop()
            for _ in range(40):
                body = {**BODY, "stream": rnd.random() < 0.6}
                if rnd.random() < 0.3:
                    body.update({k: WISHES[k] for k in rnd.sample(list(WISHES), 3)})
                if rnd.random() < 0.35:
                    body = odd.change(body)
                text = odd.written(body, broken=0.05).encode("utf-8", "surrogatepass")
                if rnd.random() < 0.01:
                    text = (
                        b'{"model":"cheap","messages":['
                        + rnd.choice([b"[],", b'"",', b'{"a":1},', b"1,"]) * 1_000_000
                        + b"1]}"
                    )
                token = tokens[task]
                if rnd.random() < 0.05:
                    token = rnd.choice(["", token[:-1], token + "x", tokens["victim"][:20], "sk-cf-", "\xff" * 50])
                headers = {
                    b"authorization": b"Bearer " + token.encode("latin-1"),
                    b"content-type": b"application/json",
                    b"accept": odd.text().encode("latin-1", "replace")[:500].translate(None, b"\r\n\0").strip(),
                    b"x-vizhi-tags": rnd.choice([b"task-victim,owner-victim", b"a,b", b"\xff\xfe", b"," * 900]),
                }
                sent = f"{task}: {text[:500]!r}"
                world.findings.last[name] = sent
                hang_up = rnd.random() < 0.25
                try:
                    async with asyncio.timeout(rnd.random() * 0.2 if hang_up else 30):
                        answer = await client.post("/v1/chat/completions", content=text, headers=headers)
                except TimeoutError:
                    world.findings.answers[f"{name} hung up"] += 1
                    if not hang_up:
                        world.findings.add(f"{name}: no answer within 30 s", sent)
                    continue
                except httpx.HTTPError as error:
                    world.findings.answers[f"{name} {type(error).__name__}"] += 1
                    continue
                finally:
                    world.findings.done[name] += 1
                world.findings.answers[f"{name} {answer.status_code}"] += 1
                world.findings.check_answer(name, answer.text, sent)
                known = "provider says" in answer.text or "upstream_" in answer.text
                if answer.status_code >= 500 and not known:
                    world.findings.add(f"{name}: status {answer.status_code}", sent)
                if answer.status_code == 200 and token != tokens[task]:
                    world.findings.add(f"{name}: a wrong token was good enough", sent)


def settle(world: World, provider: Provider) -> None:
    """The bill and what the tasks were charged: nobody pays for another, and no budget is only a word."""
    spent: dict[str, float] = json.loads((world.own / "spent.json").read_text())
    if spent["victim"] != 0 or provider.bill["victim"]:
        world.findings.add("the victim's task was charged for somebody else's calls", str(spent["victim"]))
    # A prompt may cost twice what it is taken for before the call; three answers may be under way at the end.
    most = 2 * BUDGET + 3 * LONGEST * OUT_USD / 1e6
    billed = {task: cost / 1e6 for task, cost in provider.bill.items()}
    for task, cost in billed.items():
        if cost > most * 1.1:
            world.findings.add(f"a task with a budget of {BUDGET} USD cost {cost:.2f} USD", task)
    total, charged = sum(billed.values()), sum(spent.values())
    world.findings.answers["model-proxy: billed in cents"] = round(total * 100)
    world.findings.answers["model-proxy: charged in cents"] = round(charged * 100)
    if charged < total * 0.85:
        world.findings.add(f"the provider billed {total:.2f} USD, and the tasks were charged {charged:.2f} USD")


if __name__ == "__main__":
    asyncio.run(serve(int(sys.argv[1]), int(sys.argv[2]), os.environ["FUZZ_PROVIDER_KEY"], Path(sys.argv[3])))
