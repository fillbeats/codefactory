"""The Superfill plugin interface: the tools Superfill's tool router calls on Code Factory (step 4, contracts 1.3.0).

Transport (Superfill ``src/lib/tools/router/remote.ts``)::

    POST {CODE_FACTORY_URL}/tools/{tool_name}
    X-Superfill-Timestamp: <unix seconds>
    X-Superfill-Signature: sha256=<hex HMAC-SHA256 of "<timestamp>.<tool_name>.<raw body>" with CODE_FACTORY_SECRET>
    body: ToolRequest  →  200 ToolSuccess | ToolFailure

Code Factory rejects signatures older than 300 seconds. Superfill exposes the tools to its model as
``code_factory__<tool_name>``. Cards follow Superfill's generic ``ToolCard`` (``src/lib/tools/router/cards.ts``):
plain text only, https links only, at most 20 list items.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, SerializerFunctionWrapHandler, model_serializer

from codefactory.contracts.machines import MACHINE_ID_PATTERN, MACHINE_NAME_MAX, PLATFORM_MAX, PUBLIC_KEY_PATTERN
from codefactory.contracts.models import REPOSITORY_PATTERN, BranchName

PLUGIN_ID = "code-factory"
SIGNATURE_MAX_AGE_S = 300
TIMESTAMP_HEADER = "X-Superfill-Timestamp"
SIGNATURE_HEADER = "X-Superfill-Signature"
USER_HEADER = "X-Superfill-User"
"""The ``/v1`` REST API (not used by Superfill's tool router) is signed over
``"<timestamp>.<METHOD> <path>[?<raw query>]\n<user id>"`` with the same secret, so a captured signature cannot be
replayed for another user or another query."""
CARD_LIST_MAX_ITEMS = 20


class _In(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class _Out(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


# ---------------------------------------------------------------------------------------------------------------
# Envelope
# ---------------------------------------------------------------------------------------------------------------


class ToolUser(_In):
    id: str = Field(min_length=1, max_length=100, description="Superfill user id.")


class ToolRequest(BaseModel):
    """What Superfill sends. ``input`` is validated against the tool's own input model."""

    model_config = ConfigDict(frozen=True, extra="ignore", populate_by_name=True)

    call_id: str = Field(alias="callId", min_length=1, max_length=100)
    user: ToolUser
    connection_id: str | None = Field(
        alias="connectionId", default=None, max_length=100, description="The user's GitHub connection, if any."
    )
    chat_id: str = Field(alias="chatId", min_length=1, max_length=100)
    input: dict[str, Any] = Field(default_factory=dict)


# ---------------------------------------------------------------------------------------------------------------
# Cards (Superfill's ToolCard)
# ---------------------------------------------------------------------------------------------------------------

CardTaskStatus = Literal["queued", "running", "succeeded", "failed"]


class ListCardItem(_Out):
    title: str = Field(max_length=300)
    subtitle: str | None = Field(default=None, max_length=300)
    url: str | None = Field(default=None, description="https only.")
    badge: str | None = Field(default=None, max_length=40)


class ListCard(_Out):
    kind: Literal["list"] = "list"
    title: str = Field(max_length=200)
    items: list[ListCardItem] = Field(max_length=CARD_LIST_MAX_ITEMS)
    more: int | None = Field(default=None, ge=0)


class RecordField(_Out):
    label: str = Field(max_length=60)
    value: str = Field(max_length=1000)


class RecordCard(_Out):
    kind: Literal["record"] = "record"
    title: str = Field(max_length=200)
    url: str | None = None
    fields: list[RecordField] = Field(max_length=30)


class LiveCard(_Out):
    """The app the agent built, running, for the user to open and use (1.9.0): Superfill shows it like Devin's
    "Portfolio preview · localhost:5173" with an Open button. Gone from the card once it stopped."""

    url: str = Field(
        max_length=300,
        description="The live link: https, or http on a *.localhost host (in development, or an app on the user's own "
        "computer).",
    )
    title: str = Field(max_length=80, description="What the agent called the app.")
    port: int = Field(ge=1, le=65535, description="The app's port in its sandbox, shown as localhost:<port>.")
    expires_at: str = Field(description="ISO 8601: when it stops unless it is used again (it lives while used).")
    machine: str | None = Field(
        default=None,
        max_length=64,
        description="The user's computer it runs on (1.11.0): the link opens only there, and use does not prolong it.",
    )

    @model_serializer(mode="wrap")
    def _as_before(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """A live link looks exactly as before 1.11.0."""
        data = cast(dict[str, Any], handler(self))
        return {k: v for k, v in data.items() if not (k == "machine" and v is None)}


class TaskCard(_Out):
    kind: Literal["task"] = "task"
    title: str = Field(max_length=200)
    status: CardTaskStatus
    url: str | None = Field(default=None, description="https only: the pull request or branch, once pushed.")
    detail: str | None = Field(default=None, max_length=1000)
    previews: list[str] = Field(
        default_factory=lambda: [],
        max_length=8,
        description="Screenshot names of the UI (1.8.0); the images come from get_preview.",
    )
    actions: list[Literal["approve"]] = Field(
        default_factory=lambda: [],
        description="What the user can do from the card itself (1.8.0): approve a task waiting for approval.",
    )
    live: LiveCard | None = Field(default=None, description="The running app, while it is live (1.9.0).")
    agent: str | None = Field(
        default=None,
        max_length=100,
        description="The coding agent the task runs on: its profile's label (the plugin page's name for it), so the "
        "user can tell it from the chat assistant's model.",
    )
    machine: str | None = Field(
        default=None,
        max_length=64,
        description="The user's machine the task runs on, by name (1.10.0); None on Code Factory's own workers.",
    )

    @model_serializer(mode="wrap")
    def _without_empty_lists(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """Cards without screenshots, actions or a live app look exactly as before 1.8.0."""
        data = cast(dict[str, Any], handler(self))
        return {
            k: v
            for k, v in data.items()
            if not ((k in ("previews", "actions") and v == []) or (k in ("live", "machine") and v is None))
        }


class SettingsOption(_Out):
    value: str = Field(max_length=100)
    label: str = Field(max_length=100)


SettingsValue = bool | int | float | str | list[str] | None


class SettingsField(_Out):
    """One setting on Superfill's plugin page (1.9.0), defined by Code Factory so a new setting needs no Superfill
    change. Superfill renders it by ``type`` and checks the same constraints before saving."""

    key: str = Field(pattern=r"^[a-z][a-z0-9_]{0,40}$")
    group: str = Field(max_length=60, description="The section it is shown in, e.g. 'Pull requests'.")
    label: str = Field(max_length=100)
    help: str | None = Field(default=None, max_length=400)
    type: Literal["boolean", "number", "select", "text", "list"]
    default: SettingsValue = None
    options: list[SettingsOption] = Field(default_factory=lambda: [], description="select: the choices.")
    min: float | None = None
    max: float | None = None
    step: float | None = None
    unit: str | None = Field(default=None, max_length=20, description="number: shown next to it, e.g. '$', 'min'.")
    max_length: int | None = Field(default=None, description="text, and each item of a list.")
    pattern: str | None = Field(default=None, description="text, and each item of a list: a regular expression.")
    placeholder: str | None = Field(default=None, max_length=200)
    max_items: int | None = Field(default=None, description="list: at most this many items.")
    secret: bool | None = Field(
        default=None,
        description="text: a token (1.13.0). It is never sent back: its value is always null, and ``saved`` says "
        "whether there is one. Null removes it; an empty text changes nothing.",
    )
    saved: str | None = Field(
        default=None,
        max_length=20,
        description="secret: how the saved one ends, e.g. '…ab12'. Left out: none is saved.",
    )

    @model_serializer(mode="wrap")
    def _without_empty(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """Only what applies to the field's type: no nulls, no empty option list (``default`` is always there)."""
        data = cast(dict[str, Any], handler(self))
        return {k: v for k, v in data.items() if k == "default" or not (v is None or (k == "options" and v == []))}


class SettingsForm(_Out):
    """The user's settings (1.9.0): the fields and the values in force (their saved value, else the default)."""

    fields: list[SettingsField]
    values: dict[str, SettingsValue]
    updated_at: str | None = Field(default=None, description="ISO 8601: when the user last saved; null if never.")


class TextCard(_Out):
    kind: Literal["text"] = "text"
    title: str = Field(max_length=200)
    body: str = Field(max_length=4000)


ToolCard = Annotated[ListCard | RecordCard | TaskCard | TextCard, Field(discriminator="kind")]


# ---------------------------------------------------------------------------------------------------------------
# Responses
# ---------------------------------------------------------------------------------------------------------------


class ToolSuccess(_Out):
    ok: Literal[True] = True
    data: dict[str, Any] = Field(default_factory=dict)
    summary: str = Field(max_length=2000, description="One or two sentences for the model; safe to show the user.")
    card: ToolCard | None = None


class ToolFailure(_Out):
    ok: Literal[False] = False
    code: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    message: str = Field(max_length=2000, description="Safe to show the user.")


ToolResponse = Annotated[ToolSuccess | ToolFailure, Field(discriminator="ok")]


# ---------------------------------------------------------------------------------------------------------------
# Tool inputs. Names and risks must match Superfill's code-factory manifest.
# ---------------------------------------------------------------------------------------------------------------


class CreateTaskInput(_In):
    """``create_task`` (risk: write, confirm, long-running): queue a coding task on a repository."""

    repository: str = Field(pattern=REPOSITORY_PATTERN, description="owner/name of a repository the user can push to.")
    task: str = Field(min_length=1, max_length=8000, description="What to change, in the user's words.")
    base_branch: BranchName | None = Field(default=None, description="Default: the default branch.")
    branch: BranchName | None = Field(
        default=None,
        description="An existing branch to work on and push to, e.g. a pull request's head branch (1.7.0): the work "
        "starts from its latest commit, the change is added on top and its open pull request updates (no new one). "
        "A branch that does not exist yet is created from base_branch. The default branch only when the user asked "
        "to push straight to it.",
    )
    deliver: Literal["pull_request", "branch", "nothing"] = Field(
        default="pull_request",
        description="Open a pull request (default), only push a branch, or push nothing: the change is made and the "
        "checks run, and that is the result.",
    )
    public_note: str | None = Field(
        default=None,
        min_length=1,
        max_length=2000,
        description="What the commit and pull request say instead of the task and the agent's answer.",
    )
    require_approval: bool = Field(default=True, description="Wait for the user's approval before pushing.")
    checks: list[Annotated[str, Field(min_length=1, max_length=500)]] = Field(
        default_factory=list, max_length=10, description="Shell commands that must pass, e.g. 'npm test'."
    )
    machine: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        description="Where to run it (1.10.0): one of the user's machines, by name or id (list_machines), or "
        "'cloud'. Left out: the user's default from the plugin settings.",
    )


class ExplainCodeInput(_In):
    """``explain_code`` (risk: read, long-running): answer a question about a repository (summarize, explain, review).

    Runs the agent read-only in a sandbox; it never changes or pushes anything. The answer arrives on the task card."""

    repository: str = Field(pattern=REPOSITORY_PATTERN, description="owner/name of a repository the user can read.")
    question: str = Field(
        default="Summarize this repository: what it does, how it is structured, the main parts and how they connect, "
        "and how to run and test it.",
        min_length=1,
        max_length=4000,
        description="What to explain, in the user's words. Default: a summary of the whole repository.",
    )
    base_branch: BranchName | None = Field(default=None, description="Default: the default branch.")
    machine: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        description="Where to run it (1.10.0): one of the user's machines, by name or id (list_machines), or "
        "'cloud'. Left out: the user's default from the plugin settings.",
    )


class RunAppInput(_In):
    """``run_app`` (risk: read, long-running; 1.9.0): start a repository's app so the user can open and use it live.

    The agent installs and starts it with ``cf-live`` in a sandbox and changes nothing; the task card gets the live
    link (``TaskCard.live``) and the agent's notes on how to use it. Nothing is committed or pushed."""

    repository: str = Field(pattern=REPOSITORY_PATTERN, description="owner/name of a repository the user can read.")
    branch: BranchName | None = Field(
        default=None, description="The branch to run, e.g. a pull request's head branch. Default: the default branch."
    )
    instructions: str | None = Field(
        default=None,
        max_length=2000,
        description="How to start it or what to open, in the user's words (folder, command, page), if they said.",
    )
    machine: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        description="Where to run it (1.11.0): one of the user's machines, by name or id (list_machines): the app then "
        "opens only on that computer. Or 'cloud'. Left out: the user's default from the plugin settings.",
    )


class GetSettingsInput(_In):
    """``get_settings`` (read; 1.9.0): the user's Code Factory settings form, for Superfill's plugin page (never
    offered to the model). No input: the user is the signed request's user."""


class SaveSettingsInput(_In):
    """``save_settings`` (write; 1.9.0): change some of the user's settings. A key left out keeps its value; a key set
    to null goes back to its default. Every value is checked against its field; nothing is saved if one is wrong."""

    values: dict[str, Any] = Field(description="Setting key → new value (or null for the default).")


class TaskRefInput(_In):
    """``get_task`` (read), ``approve_task`` (write, confirm), ``cancel_task`` (write, confirm)."""

    task_id: str = Field(min_length=1, max_length=100)


class GetTaskInput(TaskRefInput):
    """``get_task`` (read). ``after_seq`` (contracts 1.5.0): also return the task's steps after this event number, so
    Superfill can show the agent's progress live while it follows a running task. The model never needs it."""

    after_seq: int | None = Field(default=None, ge=0, le=2_147_483_647)


class ResumeTaskInput(TaskRefInput):
    """``resume_task`` (write, confirm; contracts 1.6.0): a new attempt at a coding task that stopped early (usage
    limit, time or step limit, error), starting from the work the earlier attempt saved instead of from scratch."""


class GetPreviewInput(TaskRefInput):
    """``get_preview`` (read; contracts 1.8.0): one screenshot of a task, by its name in the task card's ``previews``.
    For Superfill to show the image; never offered to the model."""

    name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}\.(jpg|jpeg|png)$")


class ListTasksInput(_In):
    """``list_tasks`` (read): the user's recent tasks, newest first."""

    repository: str | None = Field(default=None, pattern=REPOSITORY_PATTERN)
    limit: int = Field(default=10, ge=1, le=CARD_LIST_MAX_ITEMS)


class RegisterMachineInput(_In):
    """``register_machine`` (write; 1.10.0, D-44): Superfill calls it when the user approves ``codefactory login`` on
    a machine. Never offered to the model. The machine proves it holds the key's private half on every connect."""

    name: str = Field(min_length=1, max_length=MACHINE_NAME_MAX)
    platform: str = Field(min_length=1, max_length=PLATFORM_MAX)
    public_key: str = Field(pattern=PUBLIC_KEY_PATTERN, description="Ed25519, raw 32 bytes in base64url.")


class ListMachinesInput(_In):
    """``list_machines`` (read; 1.10.0): the user's machines, for the plugin page and the model (to route a task)."""


class RevokeMachineInput(_In):
    """``revoke_machine`` (write; 1.10.0): the machine can never connect again; a connected one is cut off within
    seconds, and its running tasks go back to the queue. Plugin page only."""

    machine_id: str = Field(pattern=MACHINE_ID_PATTERN)


ToolName = Literal[
    "create_task",
    "explain_code",
    "run_app",
    "get_task",
    "list_tasks",
    "approve_task",
    "cancel_task",
    "resume_task",
    "get_preview",
    "get_settings",
    "save_settings",
    "register_machine",
    "list_machines",
    "revoke_machine",
]

TOOL_INPUTS: dict[str, type[BaseModel]] = {
    "create_task": CreateTaskInput,
    "explain_code": ExplainCodeInput,
    "run_app": RunAppInput,
    "get_task": GetTaskInput,
    "list_tasks": ListTasksInput,
    "approve_task": TaskRefInput,
    "cancel_task": TaskRefInput,
    "resume_task": ResumeTaskInput,
    "get_preview": GetPreviewInput,
    "get_settings": GetSettingsInput,
    "save_settings": SaveSettingsInput,
    "register_machine": RegisterMachineInput,
    "list_machines": ListMachinesInput,
    "revoke_machine": RevokeMachineInput,
}
