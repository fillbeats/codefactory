"""The ``codefactory`` command (D-44).

    codefactory login [--server URL] [--name NAME]   connect this computer to your Code Factory account
    codefactory up [--mode docker|host] [--slots N]  run your tasks here until stopped (reconnects by itself)
    codefactory run --id TASK                        run one queued task here now, showing its progress
    codefactory --id TASK                            the same
    codefactory tasks | logs --id | approve --id | cancel --id
    codefactory status | logout

Exit codes: 0 done (run: the task succeeded), 1 failed, 2 not logged in or misconfigured, 130 interrupted.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import random
import signal
import sys
import webbrowser
from datetime import datetime
from importlib.metadata import PackageNotFoundError, version
from typing import Annotated, Any, cast

import typer

from codefactory.contracts import TaskStatus
from codefactory.contracts.machines import MAX_SLOTS, MachineMode, clean_label, sandbox_owner
from codefactory.core import CodeFactoryError, ConfigError, Settings, configure_logging, printable
from codefactory.core.machine_keys import MachineKey
from codefactory.machine.config import DEFAULT_SERVER, SERVER_ENV, MachineConfig, MachineHome
from codefactory.machine.connection import CallFailed, ConnectError, GatewayConnection
from codefactory.machine.executor import ExecutorSlot, MachineExecutor, ensure_runs_dir
from codefactory.machine.local_apps import LocalApps
from codefactory.machine.login import (
    DeviceLogin,
    LoginError,
    config_from_approval,
    default_machine_name,
    machine_platform,
)
from codefactory.machine.runtime import (
    build_runtime,
    in_isolated_container,
    local_apps,
    pick_mode,
    sweep_leftovers,
)

EXIT_FAILED = 1
EXIT_CONFIG = 2
EXIT_INTERRUPTED = 130
DEBUG_ENV = "CODEFACTORY_DEBUG"
RECONNECT_MAX_S = 60.0

app = typer.Typer(
    name="codefactory",
    help="Code Factory on your own computer: run your coding tasks here.",
    add_completion=False,
    pretty_exceptions_enable=False,
    invoke_without_command=True,
)


def cli_version() -> str:
    try:
        return version("codefactory-machine")
    except PackageNotFoundError:
        return "0+unknown"


def say(text: str = "") -> None:
    """Print, without control characters: task titles, summaries and events come from the agent and the repository
    (a prompt-injected one could put terminal escape sequences there). A terminal that was closed is no error: what
    is running still has to be stopped."""
    with contextlib.suppress(OSError):
        typer.echo(printable(text))


def warn(text: str) -> None:
    with contextlib.suppress(OSError):
        typer.echo(printable(text), err=True)


def _execute(work: Any) -> None:
    """Run a coroutine with the command's error handling and exit code."""
    try:
        code = asyncio.run(work)
    except KeyboardInterrupt:
        warn("Interrupted.")
        code = EXIT_INTERRUPTED
    except ConfigError as error:
        warn(error.message)
        code = EXIT_CONFIG
    except (CodeFactoryError, LoginError, CallFailed) as error:
        warn(getattr(error, "message", str(error)))
        code = EXIT_FAILED
    except ConnectError as error:
        warn(error.message)
        code = EXIT_CONFIG if error.permanent else EXIT_FAILED
    except typer.Exit:
        raise
    except Exception as error:  # never a traceback for the user; with CODEFACTORY_DEBUG=1 for whoever looks into it
        if os.environ.get(DEBUG_ENV):
            raise
        warn(f"codefactory hit an error it did not expect: {type(error).__name__}: {str(error)[:300]}")
        warn(f"Run it again with {DEBUG_ENV}=1 to see where.")
        code = EXIT_FAILED
    raise typer.Exit(code)


def _logging() -> None:
    configure_logging(Settings(_env_file=None, log_level="WARNING"))  # pyright: ignore[reportCallIssue]


@app.callback()
def main_callback(
    ctx: typer.Context,
    task_id: Annotated[str | None, typer.Option("--id", help="Run this task here now (same as: run --id).")] = None,
    show_version: Annotated[bool, typer.Option("--version", help="Show the version and exit.")] = False,
) -> None:
    """Code Factory on your own computer."""
    if show_version:
        say(f"codefactory {cli_version()}")
        raise typer.Exit(0)
    if ctx.invoked_subcommand is None:
        if task_id is None:
            say(ctx.get_help())
            raise typer.Exit(0)
        _logging()
        _execute(_run_one(task_id, mode=None, gateway=None, share=False, private=False))


# ---------------------------------------------------------------------------------------------------------- login


@app.command()
def login(
    server: Annotated[
        str | None,
        typer.Option("--server", help=f"Your Superfill address (default {DEFAULT_SERVER}, or ${SERVER_ENV})."),
    ] = None,
    name: Annotated[
        str | None, typer.Option("--name", help="What to call this computer (default: its host name).")
    ] = None,
    no_browser: Annotated[
        bool, typer.Option("--no-browser", help="Only print the link; do not open a browser.")
    ] = False,
) -> None:
    """Connect this computer to your Code Factory account (approve it in the browser)."""
    _logging()
    chosen = server or os.environ.get(SERVER_ENV) or DEFAULT_SERVER
    _execute(_login(chosen, name, open_browser=not no_browser and not in_isolated_container()))


async def _login(server: str, name: str | None, *, open_browser: bool) -> int:
    home = MachineHome.default()
    if home.logged_in():
        with contextlib.suppress(Exception):
            config, key = home.load()
            await _remove_from_account(config, key)
            say(f"The earlier login of this computer ({config.machine_name}) was removed.")
        home.forget()
    device = DeviceLogin(server)
    home.check_writable()
    key = MachineKey.generate()
    label = clean_label(name or default_machine_name())[:64] or "my-computer"
    code = await device.start(
        key=key, name=label, platform_label=machine_platform(in_container=in_isolated_container())
    )
    say("")
    say(f"  To connect this computer, open:  {code.verification_uri}")
    say(f"  and enter the code:              {code.user_code}")
    say("")
    say(f"  This computer's key: {code.fingerprint}")
    say("  Check that the page shows the same code and key before you approve.")
    say("")
    if open_browser:
        with contextlib.suppress(Exception):
            webbrowser.open(code.verification_uri_complete)
    say("Waiting for approval (Ctrl-C to stop)...")
    approved = await device.wait(code)
    config = config_from_approval(device.server, approved, key)
    home.save(config, key)
    say(f'Logged in. This computer is "{config.machine_name}" in Code Factory.')
    try:
        async with _client(config, key) as connection:
            await connection.call("whoami")
        say("Connected to Code Factory. Start taking tasks with: codefactory up")
    except (ConnectError, CallFailed) as error:
        warn(f"Saved, but Code Factory could not be reached yet: {getattr(error, 'message', error)}")
    return 0


@app.command()
def logout() -> None:
    """Remove this computer from your account and delete its key."""
    _logging()
    _execute(_logout())


async def _remove_from_account(config: MachineConfig, key: MachineKey) -> None:
    """A machine that is removed is cut off at once, in the middle of this very call: being told so is the answer."""
    async with _client(config, key) as connection:
        try:
            await connection.call("revoke_self")
        except ConnectError as error:
            if error.code != "revoked":
                raise


async def _logout() -> int:
    home = MachineHome.default()
    if not home.logged_in():
        say("This computer is not logged in.")
        return 0
    try:
        config, key = home.load()
        await _remove_from_account(config, key)
        say(f'Removed "{config.machine_name}" from your account.')
    except (ConnectError, CallFailed, ConfigError) as error:
        warn(error.message)
        warn("The machine is still on your account: remove it on the Code Factory plugin page.")
    home.forget()
    say("Deleted this computer's key.")
    return 0


@app.command()
def status() -> None:
    """Show who this computer is and whether Code Factory answers."""
    _logging()
    _execute(_status())


async def _status() -> int:
    home = MachineHome.default()
    if not home.logged_in():
        say("Not logged in. Run: codefactory login")
        return EXIT_CONFIG
    config, key = home.load()
    say(f"Machine:  {config.machine_name} ({config.machine_id})")
    say(f"Key:      {config.fingerprint}")
    say(f"Account:  {config.server}")
    say(f"Gateway:  {config.gateway_url}")
    async with _client(config, key) as connection:
        await connection.call("whoami")
    say("Status:   connected")
    return 0


# ---------------------------------------------------------------------------------------------------------- running


@app.command()
def up(
    mode: Annotated[
        str | None,
        typer.Option(
            "--mode", help="docker: each task in a container (default when Docker runs). host: directly here."
        ),
    ] = None,
    slots: Annotated[int, typer.Option("--slots", min=1, max=MAX_SLOTS, help="Tasks at the same time.")] = 1,
    yes: Annotated[
        bool, typer.Option("--yes", help="Do not ask before running tasks directly on this computer.")
    ] = False,
    gateway: Annotated[
        str | None, typer.Option("--gateway", help="Testing: reach the gateway at this local address.", hidden=True)
    ] = None,
    share_cli_logins: Annotated[
        bool,
        typer.Option(
            "--share-cli-logins",
            help="Let tasks whose agent is a CLI (Codex) use this computer's own login for it. Off: such tasks fail.",
        ),
    ] = False,
    allow_private_network: Annotated[
        bool,
        typer.Option(
            "--allow-private-network",
            help="Let tasks reach this computer and its network (blocked by default; the internet stays open).",
        ),
    ] = False,
) -> None:
    """Run your Code Factory tasks on this computer until stopped (Ctrl-C)."""
    _logging()
    _execute(
        _up(_mode(mode), slots=slots, yes=yes, gateway=gateway, share=share_cli_logins, private=allow_private_network)
    )


@app.command()
def run(
    task_id: Annotated[str, typer.Option("--id", help="The task to run (its id from Superfill or codefactory tasks).")],
    mode: Annotated[str | None, typer.Option("--mode", help="docker or host (see codefactory up).")] = None,
    gateway: Annotated[str | None, typer.Option("--gateway", hidden=True)] = None,
    share_cli_logins: Annotated[
        bool, typer.Option("--share-cli-logins", help="See codefactory up --share-cli-logins.")
    ] = False,
    allow_private_network: Annotated[
        bool,
        typer.Option(
            "--allow-private-network",
            help="Let tasks reach this computer and its network (blocked by default; the internet stays open).",
        ),
    ] = False,
) -> None:
    """Run one queued task on this computer now, and show its progress."""
    _logging()
    _execute(
        _run_one(task_id, mode=_mode(mode), gateway=gateway, share=share_cli_logins, private=allow_private_network)
    )


def _mode(value: str | None) -> MachineMode | None:
    if value is None:
        return None
    if value not in ("docker", "host"):
        raise typer.BadParameter("--mode is docker or host")
    return "docker" if value == "docker" else "host"


def _confirm_host(mode: MachineMode, yes: bool) -> None:
    if mode != "host" or in_isolated_container() or yes:
        return
    warn("Host mode: the coding agent will run commands directly on this computer, as you, in a folder of its own.")
    warn("Whatever you can read, it can read: your files, your credentials, this computer's Code Factory key. A")
    warn("repository's content can steer an agent. Use Docker mode (or the codefactory-machine image) to keep tasks")
    warn("in containers. Run tasks directly on this computer anyway?")
    if not sys.stdin.isatty() or not typer.confirm("Continue", default=False):
        raise ConfigError("host_not_confirmed", "Not confirmed. Pass --yes to run in host mode without asking.")


async def _up(
    requested: MachineMode | None, *, slots: int, yes: bool, gateway: str | None, share: bool, private: bool
) -> int:
    home = MachineHome.default()
    config, key = home.load()
    mode = await pick_mode(requested)
    _confirm_host(mode, yes)
    say(f"codefactory {cli_version()} · {config.machine_name} · {mode} mode · {slots} task(s) at a time")
    apps = local_apps(mode, owner=sandbox_owner(config.machine_id), say=say)
    try:
        return await _take_tasks(
            home, config, key, mode, slots=slots, gateway=gateway, share=share, private=private, apps=apps
        )
    finally:
        if apps is not None:
            await apps.stop_all()


async def _take_tasks(
    home: MachineHome,
    config: MachineConfig,
    key: MachineKey,
    mode: MachineMode,
    *,
    slots: int,
    gateway: str | None,
    share: bool,
    private: bool,
    apps: LocalApps | None,
) -> int:
    """Connected, and again after each break, until stopped. The apps of finished tasks outlive a connection."""
    stop = asyncio.Event()
    _on_signals(stop)
    slot = ExecutorSlot()
    delay = 1.0
    swept = False
    while not stop.is_set():
        executor: MachineExecutor | None = None
        slot.clear()
        try:
            connection = GatewayConnection(
                config,
                key,
                role="runner",
                version=cli_version(),
                platform=machine_platform(in_container=in_isolated_container()),
                mode=mode,
                slots=slots,
                connect_url=gateway,
                on_run=slot.on_run,
                on_cancel=slot.on_cancel,
                on_unreadable=slot.on_unreadable,
            )
            welcome = await connection.open()
            runtime = build_runtime(
                mode=mode,
                sandbox_image=welcome.sandbox_image,
                runs_dir=ensure_runs_dir(home.runs_dir),
                sandboxes_dir=home.sandboxes_dir,
                gateway_url=config.gateway_url,
                slots=slots,
                native_logins=share,
                allow_private_network=private,
            )
            if not swept:
                with contextlib.suppress(Exception):
                    if await sweep_leftovers(runtime, owner=sandbox_owner(config.machine_id)):
                        say("Removed what an earlier run left behind.")
                swept = True
            executor = MachineExecutor(
                settings=runtime.settings,
                sandboxes=runtime.sandboxes,
                engine=runtime.engine,
                mode=mode,
                runs_dir=home.runs_dir,
                machine_id=config.machine_id,
                git_url=welcome.git_url,
                share_cli_logins=share,
                slots=slots,
                apps=apps,
            )
            executor.bind(connection)
            slot.set(executor)
            say(f"Connected to Code Factory. Waiting for tasks ({_now()}).")
            delay = 1.0
            await _first(connection.closed, stop)
            if stop.is_set():
                say("Stopping: running tasks go back to the queue.")
            await connection.close()
            await executor.stop_all()
            await _close_sandboxes(runtime.sandboxes)
            if connection.bye is not None and connection.bye.code in ("revoked", "replaced"):
                warn(connection.bye.message)
                return EXIT_CONFIG if connection.bye.code == "revoked" else 0
            if not stop.is_set():
                warn(f"Disconnected from Code Factory ({_now()}); reconnecting.")
        except ConnectError as error:
            if error.permanent:
                raise
            warn(f"{error.message} Retrying in {delay:.0f}s.")
        if executor is not None:
            await executor.stop_all()
        if not stop.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=delay * random.uniform(0.8, 1.2))  # noqa: S311
            delay = min(delay * 2, RECONNECT_MAX_S)
    return 0


async def _run_one(task_id: str, *, mode: MachineMode | None, gateway: str | None, share: bool, private: bool) -> int:
    home = MachineHome.default()
    config, key = home.load()
    chosen = await pick_mode(mode)
    _confirm_host(chosen, yes=False)
    slot = ExecutorSlot()

    connection = GatewayConnection(
        config,
        key,
        role="runner",
        version=cli_version(),
        platform=machine_platform(in_container=in_isolated_container()),
        mode=chosen,
        slots=1,
        only_task=task_id,
        connect_url=gateway,
        on_run=slot.on_run,
        on_cancel=slot.on_cancel,
        on_unreadable=slot.on_unreadable,
    )
    welcome = await connection.open()
    runtime = build_runtime(
        mode=chosen,
        sandbox_image=welcome.sandbox_image,
        runs_dir=ensure_runs_dir(home.runs_dir),
        sandboxes_dir=home.sandboxes_dir,
        gateway_url=config.gateway_url,
        native_logins=share,
        allow_private_network=private,
    )
    with contextlib.suppress(Exception):
        await sweep_leftovers(runtime, owner=sandbox_owner(config.machine_id))
    # Somebody who watches can open the task's app and end it with Ctrl-C; a script waits for the task only.
    apps = local_apps(chosen, owner=sandbox_owner(config.machine_id), say=say, keeps=sys.stdout.isatty())
    executor = MachineExecutor(
        settings=runtime.settings,
        sandboxes=runtime.sandboxes,
        engine=runtime.engine,
        mode=chosen,
        runs_dir=home.runs_dir,
        machine_id=config.machine_id,
        git_url=welcome.git_url,
        console=True,
        share_cli_logins=share,
        slots=1,
        apps=apps,
    )
    executor.bind(connection)
    slot.set(executor)
    stop = asyncio.Event()
    _on_signals(stop)
    try:
        taken = await connection.call("task_take", {"task_id": task_id})
        say(f'Running "{taken["task"]["title"]}" on {config.machine_name} ({chosen} mode).')
        waiting = asyncio.create_task(executor.finished.get())
        await _first(waiting, connection.closed, stop)
        if waiting.done():
            result = waiting.result()
            say(f"Finished: {result.status.value}" + (f" · {result.error.message}" if result.error else ""))
            if result.summary:
                say("")
                say(result.summary)
            if apps is not None and apps.running:
                say("")
                say("Press Ctrl-C to stop the app.")
                await _first(apps.none_running, stop)
            return 0 if result.status is TaskStatus.succeeded else EXIT_FAILED
        waiting.cancel()
        if stop.is_set():
            say("Stopped; the task goes back to the queue.")
            return EXIT_INTERRUPTED
        warn("The connection to Code Factory closed; the task goes back to the queue.")
        return EXIT_FAILED
    finally:
        await connection.close()
        await executor.stop_all()
        if apps is not None:
            await apps.stop_all()
        await _close_sandboxes(runtime.sandboxes)


async def _close_sandboxes(sandboxes: Any) -> None:
    close = getattr(sandboxes, "close", None)
    if close is not None:
        with contextlib.suppress(Exception):
            await close()


# ---------------------------------------------------------------------------------------------------------- commands


@app.command()
def tasks(limit: Annotated[int, typer.Option("--limit", min=1, max=50)] = 10) -> None:
    """Your recent tasks."""
    _logging()
    _execute(_tasks(limit))


async def _tasks(limit: int) -> int:
    config, key = MachineHome.default().load()
    async with _client(config, key) as connection:
        data = await connection.call("tasks_list", {"limit": limit})
    rows = cast(list[dict[str, Any]], data.get("tasks") or [])
    if not rows:
        say("No tasks yet.")
        return 0
    for row in rows:
        where = (
            "this machine"
            if row.get("machine_id") == config.machine_id
            else ("a machine" if row.get("machine_id") else "cloud")
        )
        say(f"{row['id']}  {row['status']:<18} {where:<12} {row.get('repository') or '-':<28} {row['title'][:60]}")
    return 0


@app.command()
def logs(
    task_id: Annotated[str, typer.Option("--id", help="The task.")],
    follow: Annotated[bool, typer.Option("--follow", "-f", help="Keep showing new steps until it ends.")] = False,
) -> None:
    """A task's steps."""
    _logging()
    _execute(_logs(task_id, follow))


async def _logs(task_id: str, follow: bool) -> int:
    config, key = MachineHome.default().load()
    after = 0
    async with _client(config, key) as connection:
        while True:
            data = await connection.call("task_get", {"task_id": task_id, "after_seq": after})
            events = cast(list[dict[str, Any]], data.get("events") or [])
            for event in events:
                after = max(after, int(event["seq"]))
                say(f"{event['at'][11:19]}  {event['kind']:<14} {event['summary']}")
            if events and (not follow or len(events) >= 100):
                continue  # they come in parts: there may be more
            task = data["task"]
            done = task["status"] in {s.value for s in TaskStatus if s.is_terminal} | {"awaiting_approval"}
            if not follow or done:
                say(f"Status: {task['status']}" + (f" · {task['pr_url']}" if task.get("pr_url") else ""))
                return 0
            await asyncio.sleep(2)


@app.command()
def approve(task_id: Annotated[str, typer.Option("--id", help="The task waiting for approval.")]) -> None:
    """Approve a finished task: Code Factory pushes it."""
    _logging()
    _execute(_simple("task_approve", task_id, "Approved; pushing."))


@app.command()
def cancel(task_id: Annotated[str, typer.Option("--id", help="The task.")]) -> None:
    """Stop a task."""
    _logging()
    _execute(_simple("task_cancel", task_id, "Cancel requested."))


async def _simple(method: str, task_id: str, done: str) -> int:
    config, key = MachineHome.default().load()
    async with _client(config, key) as connection:
        data = await connection.call(method, {"task_id": task_id})
    say(f"{done} ({data['task']['status']})")
    return 0


# ---------------------------------------------------------------------------------------------------------- helpers


def _client(config: MachineConfig, key: MachineKey) -> GatewayConnection:
    return GatewayConnection(
        config,
        key,
        role="client",
        version=cli_version(),
        platform=machine_platform(in_container=in_isolated_container()),
        connect_url=os.environ.get("CODEFACTORY_GATEWAY") or None,
    )


def _on_signals(stop: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()
    signals = [signal.SIGINT, signal.SIGTERM]
    if signal.getsignal(signal.SIGHUP) is not signal.SIG_IGN:  # the terminal was closed; nohup ignores that
        signals.append(signal.SIGHUP)
    for sig in signals:
        with contextlib.suppress(NotImplementedError, RuntimeError):
            loop.add_signal_handler(sig, stop.set)


async def _first(*waits: asyncio.Event | asyncio.Task[Any]) -> None:
    """Return once the first of these events is set or tasks is done (tasks given are left running)."""
    own = [asyncio.create_task(w.wait()) for w in waits if isinstance(w, asyncio.Event)]
    given = [w for w in waits if isinstance(w, asyncio.Task)]
    try:
        await asyncio.wait([*own, *given], return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in own:
            task.cancel()


def _now() -> str:
    return datetime.now().strftime("%H:%M:%S")


def main() -> None:
    app()
