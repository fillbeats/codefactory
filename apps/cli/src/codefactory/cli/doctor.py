"""``cf doctor``: is this machine ready to run tasks? (brief §4.7)

Each check prints one line, pass/warn/fail/skip, with a hint on how to fix it. Checks that depend on an earlier one
are skipped when it failed. Exit code 1 if any check failed; warnings do not fail.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from importlib.metadata import PackageNotFoundError, version

import httpx
import typer
from pydantic import SecretStr

from codefactory.cli.output import Output
from codefactory.cli.ports import Services
from codefactory.contracts import AgentProfile
from codefactory.core import CodeFactoryError, Settings, lookup_env, lookup_secret, redact_text

IMAGE_VERSION_LABEL = "codefactory.agent_server_version"
SDK_PACKAGE = "openhands-sdk"
HTTP_TIMEOUT_S = 30.0
_PLACEHOLDER = re.compile(r"change[_-]?me|placeholder|^<.*>$|^todo$|\bset[_-]?(me|model)\b", re.IGNORECASE)


class Status(StrEnum):
    passed = "pass"
    warning = "warn"
    failed = "FAIL"
    skipped = "skip"


@dataclass(frozen=True, slots=True)
class CheckLine:
    name: str
    status: Status
    detail: str
    hint: str = ""


@dataclass(frozen=True, slots=True)
class DoctorContext:
    settings: Settings
    services: Services
    profile: str
    http_transport: httpx.AsyncBaseTransport | None = None
    sdk_version: Callable[[], str | None] = lambda: _installed(SDK_PACKAGE)


def _installed(package: str) -> str | None:
    try:
        return version(package)
    except PackageNotFoundError:
        return None


def api_base(base_url: str) -> str:
    """Vizhi's OpenAI-compatible base: the host plus /v1 (same rule as codefactory.agent.llm.api_base)."""
    base = base_url.rstrip("/")
    return base if base.endswith("/v1") else f"{base}/v1"


def is_placeholder_model(model: str) -> bool:
    return bool(_PLACEHOLDER.search(model.strip()))


async def run_doctor(ctx: DoctorContext) -> list[CheckLine]:
    lines: list[CheckLine] = []
    lines += await _docker_checks(ctx)
    profile_lines, profile = _profile_checks(ctx)
    lines += profile_lines
    lines += await _model_checks(ctx, profile)
    return lines


async def _docker_checks(ctx: DoctorContext) -> list[CheckLine]:
    image = ctx.settings.sandbox_image
    try:
        diagnostics = ctx.services.diagnostics()
        docker = await diagnostics.docker_version()
    except CodeFactoryError as error:
        hint = "Start Docker Desktop (or the Docker daemon) and try again."
        if error.code == "component_missing":
            hint = "The Docker driver is not merged yet (WS-2 M3b)."
        return [
            CheckLine("Docker reachable", Status.failed, error.message, hint),
            CheckLine("Sandbox image present", Status.skipped, "needs Docker"),
            CheckLine("Image matches SDK version", Status.skipped, "needs Docker"),
        ]
    lines = [CheckLine("Docker reachable", Status.passed, f"Docker {docker}")]

    labels = await diagnostics.image_labels(image)
    if labels is None:
        return [
            *lines,
            CheckLine("Sandbox image present", Status.failed, f"{image} not found", "Run sandbox-image/build.sh."),
            CheckLine("Image matches SDK version", Status.skipped, "needs the image"),
        ]
    lines.append(CheckLine("Sandbox image present", Status.passed, image))

    image_version, sdk = labels.get(IMAGE_VERSION_LABEL), ctx.sdk_version()
    if sdk is None:
        lines.append(CheckLine("Image matches SDK version", Status.failed, f"{SDK_PACKAGE} not installed", "uv sync"))
    elif image_version is None:
        lines.append(
            CheckLine(
                "Image matches SDK version",
                Status.failed,
                f"image has no {IMAGE_VERSION_LABEL} label",
                "Rebuild with sandbox-image/build.sh.",
            )
        )
    elif image_version != sdk:
        lines.append(
            CheckLine(
                "Image matches SDK version",
                Status.failed,
                f"image {image_version}, SDK {sdk}",
                "Bump both together (D-3): update sandbox-image/VERSION, uv sync, rebuild the image.",
            )
        )
    else:
        lines.append(CheckLine("Image matches SDK version", Status.passed, sdk))
    return lines


def _profile_checks(ctx: DoctorContext) -> tuple[list[CheckLine], AgentProfile | None]:
    name = f"Profile {ctx.profile!r}"
    try:
        profile = ctx.services.profiles().get(ctx.profile)
    except CodeFactoryError as error:
        hint = (
            "The profile store is not merged yet (WS-3 M5c)."
            if error.code == "component_missing"
            else f"Check {ctx.settings.profiles_dir}/."
        )
        return [CheckLine(name, Status.failed, error.message, hint)], None

    lines: list[CheckLine] = []
    if is_placeholder_model(profile.model.model):
        lines.append(
            CheckLine(
                name,
                Status.failed,
                f"model is a placeholder ({profile.model.model})",
                "Set the model chosen as MODEL_CODE on Vizhi in the profile.",
            )
        )
        return lines, None
    lines.append(CheckLine(name, Status.passed, f"model {profile.model.model}"))

    ref, budget = profile.model, profile.limits.max_budget_usd
    if budget is not None and (ref.input_cost_per_mtok is None or ref.output_cost_per_mtok is None):
        lines.append(
            CheckLine(
                "Budget can be enforced",
                Status.warning,
                f"max_budget_usd is {budget} but the model has no prices, so cost reads $0 and the budget never stops "
                "the agent",
                "Add input_cost_per_mtok and output_cost_per_mtok (USD per million tokens) to the profile's model.",
            )
        )
    elif budget is not None:
        lines.append(CheckLine("Budget can be enforced", Status.passed, f"${budget} with model prices"))
    return lines, profile


async def _model_checks(ctx: DoctorContext, profile: AgentProfile | None) -> list[CheckLine]:
    names = ("Vizhi reachable with the key", "Model answers", "Native tool call round-trips")
    if profile is None:
        return [CheckLine(n, Status.skipped, "needs a valid profile") for n in names]

    ref = profile.model
    base_url, key = lookup_env(ref.base_url_env), lookup_secret(ref.api_key_env)
    missing = [env for env, value in ((ref.base_url_env, base_url), (ref.api_key_env, key)) if not value]
    if missing or base_url is None or key is None:
        return [
            CheckLine(
                names[0],
                Status.failed,
                f"{' and '.join(missing)} not set",
                "Put them in .env (README, Setup). Use the dedicated Code Factory token (D-8).",
            ),
            *(CheckLine(n, Status.skipped, "needs Vizhi") for n in names[1:]),
        ]

    headers = {"Authorization": f"Bearer {key.get_secret_value()}", "X-Vizhi-Tags": "codefactory,doctor"}
    async with httpx.AsyncClient(
        base_url=api_base(base_url), headers=headers, timeout=HTTP_TIMEOUT_S, transport=ctx.http_transport
    ) as client:
        reach = await _reach(client)
        if reach.status is not Status.passed:
            return [reach, *(CheckLine(n, Status.skipped, "needs Vizhi") for n in names[1:])]
        answer = await _answers(client, ref.model)
    if answer.status is not Status.passed:
        return [reach, answer, CheckLine(names[2], Status.skipped, "needs the model to answer")]
    return [reach, answer, await _tool_call(ctx, base_url, key, ref.model)]


async def _reach(client: httpx.AsyncClient) -> CheckLine:
    name = "Vizhi reachable with the key"
    try:
        response = await client.get("/models")
    except httpx.HTTPError as error:
        return CheckLine(name, Status.failed, f"cannot reach {client.base_url} ({type(error).__name__})",
                         "Check CF_VIZHI_BASE_URL and your network.")  # fmt: skip
    if response.status_code in (401, 403):
        return CheckLine(name, Status.failed, f"key rejected (HTTP {response.status_code})",
                         "Check CF_VIZHI_API_KEY; use the dedicated Code Factory token.")  # fmt: skip
    if response.status_code != 200:
        return CheckLine(name, Status.failed, f"HTTP {response.status_code}", "Check CF_VIZHI_BASE_URL.")
    return CheckLine(name, Status.passed, str(client.base_url))


async def _answers(client: httpx.AsyncClient, model: str) -> CheckLine:
    name = "Model answers"
    body = {"model": model, "messages": [{"role": "user", "content": "Reply with: OK"}], "max_tokens": 10}
    started = time.monotonic()
    try:
        response = await client.post("/chat/completions", json=body)
    except httpx.HTTPError as error:
        return CheckLine(name, Status.failed, f"request failed ({type(error).__name__})")
    if response.status_code != 200:
        detail = redact_text(response.text[:160]).replace("\n", " ")
        return CheckLine(name, Status.failed, f"HTTP {response.status_code}: {detail}",
                         "Check the model name in the profile against Vizhi's model list.")  # fmt: skip
    try:
        response.json()["choices"][0]["message"]
    except (ValueError, KeyError, IndexError, TypeError):
        return CheckLine(name, Status.failed, "the response was not a chat completion")
    return CheckLine(name, Status.passed, f"{model} in {time.monotonic() - started:.1f}s")


async def _tool_call(ctx: DoctorContext, base_url: str, key: SecretStr, model: str) -> CheckLine:
    name = "Native tool call round-trips"
    try:
        check = ctx.services.tool_checker()
    except CodeFactoryError as error:
        return CheckLine(name, Status.failed, error.message, "The tool-call check is not merged yet (WS-3 M5b).")
    result = await asyncio.to_thread(check, base_url=base_url, api_key=key, model=model)
    if result.ok:
        return CheckLine(name, Status.passed, f"{result.detail} ({result.seconds:.1f}s)")
    hint = "The agent needs native tool calling: pick a model and Vizhi route that return tool_calls."
    return CheckLine(name, Status.failed, result.detail, hint)


_COLOURS = {
    Status.passed: typer.colors.GREEN,
    Status.warning: typer.colors.YELLOW,
    Status.failed: typer.colors.RED,
    Status.skipped: None,
}


def print_doctor(lines: list[CheckLine], out: Output) -> int:
    width = max(len(line.name) for line in lines)
    for line in lines:
        mark = out.style(line.status.value.ljust(4), _COLOURS[line.status], bold=line.status is Status.failed)
        out.line(f"{mark}  {line.name.ljust(width)}  {line.detail}")
        if line.hint and line.status in (Status.failed, Status.warning):
            out.line(out.style(f"      {' ' * width}  fix: {line.hint}", dim=True))
    failed = sum(line.status is Status.failed for line in lines)
    warned = sum(line.status is Status.warning for line in lines)
    out.line()
    out.line("All checks passed." if not failed and not warned else f"{failed} failed, {warned} warning(s).")
    return 1 if failed else 0
