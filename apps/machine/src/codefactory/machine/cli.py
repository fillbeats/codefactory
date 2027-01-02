"""The ``codefactory`` command (D-44).

    codefactory login [--server URL] [--name NAME]   connect this computer to your Code Factory account
    codefactory up [--mode docker|host] [--slots N]  run your tasks here until stopped (reconnects by itself)
    codefactory run --id TASK                        run one queued task here now, showing its progress
    codefactory --id TASK                            the same
    codefactory tasks | logs --id | approve --id | cancel --id
    codefactory service install | status | restart | uninstall    run "up" again after a reboot (D-105)
    codefactory status | logout

Exit codes: 0 done (run: the task succeeded), 1 failed, 2 not logged in or misconfigured, 130 interrupted.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import random
import shutil
import signal
import sys
import time
import webbrowser
from collections.abc import Callable, Coroutine, Mapping
from datetime import datetime
from functools import partial
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Annotated, Any, cast

import typer

from codefactory.contracts import TaskStatus
from codefactory.contracts.machines import MAX_SLOTS, MachineMode, Welcome, clean_label, sandbox_owner
from codefactory.core import CodeFactoryError, ConfigError, SandboxError, Settings, configure_logging, printable
from codefactory.core.machine_keys import MachineKey
from codefactory.machine.claude import CREDENTIAL_ENV, ClaudeCode, bind_host, bridge_command, credential
from codefactory.machine.config import DEFAULT_SERVER, SERVER_ENV, MachineConfig, MachineHome
from codefactory.machine.connection import CallFailed, ConnectError, GatewayConnection
from codefactory.machine.executor import TASK_ID, ExecutorSlot, MachineExecutor, ensure_runs_dir
from codefactory.machine.local_apps import LocalApps
from codefactory.machine.login import (
    DeviceLogin,
    LoginError,
    config_from_approval,
    default_machine_name,
    machine_platform,
)
from codefactory.machine.passed_env import passed_env
from codefactory.machine.room import Room, room_for
from codefactory.machine.runtime import (
    build_runtime,
    disk_folders,
    in_isolated_container,
    local_apps,
    pick_mode,
    remove_runs,
    sweep_leftovers,
    tidy_docker,
)
from codefactory.machine.service import Service, environment
from codefactory.machine.update import install, newer_build
from codefactory.sandbox.images import has_image, pull_image

EXIT_FAILED = 1
EXIT_CONFIG = 2
EXIT_INTERRUPTED = 130
NO_LOGIN = {"machine_not_logged_in", "machine_config_invalid", "machine_key_exposed", "machine_key_invalid"}
LOGIN_POLL_S = 2.0
LOOK_AGAIN_S = 3600.0
ROOM_POLL_S = 30.0
DEBUG_ENV = "CODEFACTORY_DEBUG"
RECONNECT_MAX_S = 60.0
TURNED_AWAY_MAX = 8
"""How often a command that was connected tries again when it is told that it still is: about four minutes."""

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


Work = Coroutine[Any, Any, int]


def _execute(work: Work | Callable[[], Work]) -> None:
    """Run a coroutine (or what makes one, after asking the user something) with the command's error handling and exit
    code."""
    try:
        code = asyncio.run(work() if callable(work) else work)
    except (KeyboardInterrupt, typer.Abort):  # Ctrl-C while it runs; Ctrl-C or Ctrl-D at a question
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
    except OSError as error:  # a full disk, a folder that cannot be read: the user's to fix, so what and where
        if os.environ.get(DEBUG_ENV):
            raise
        where = f" ({error.filename})" if error.filename else ""
        warn(f"{error.strerror or type(error).__name__}{where}")
        code = EXIT_FAILED
    except Exception as error:  # never a traceback for the user; with CODEFACTORY_DEBUG=1 for whoever looks into it
        if os.environ.get(DEBUG_ENV):
            raise
        warn(f"codefactory hit an error it did not expect: {type(error).__name__}: {str(error)[:300]}")
        warn(f"Run it again with {DEBUG_ENV}=1 to see where.")
        code = EXIT_FAILED
    raise typer.Exit(code)


def _logging() -> None:
    settings = Settings(_env_file=None, log_level="WARNING")  # pyright: ignore[reportCallIssue]
    configure_logging(settings, tracebacks=bool(os.environ.get(DEBUG_ENV)))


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
        _execute(
            _ask_first(
                None,
                False,
                lambda m: _run_one(task_id, mode=m, gateway=None, share=False, claude=False, private=False, passed={}),
            )
        )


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
    earlier: tuple[MachineConfig, MachineKey] | None = None
    with contextlib.suppress(ConfigError, OSError):  # none, or a damaged one: replaced by the new one
        earlier = home.load() if home.logged_in() else None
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
    if earlier is not None:  # only now: until here it still worked
        old = earlier[0].machine_name
        try:
            await _remove_from_account(*earlier)
            say(f'Its earlier login ("{old}") was removed from your account.')
        except (ConnectError, CallFailed) as error:
            if not (isinstance(error, ConnectError) and error.code == "auth_failed"):  # that one was removed before
                warn(f'Its earlier login ("{old}") may still be on your account: remove it on the plugin page.')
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
def update() -> None:
    """Install the version of codefactory that your Code Factory has now."""
    _logging()
    _execute(_update())


async def _update() -> int:
    if in_isolated_container():
        warn("In the machine image: docker pull the new image, then make the container again. Your login stays.")
        return EXIT_CONFIG
    config, _key = MachineHome.default().load()
    say(f"Updating from {config.gateway_url} ...")
    code = await install(config.gateway_url)
    if code != 0:
        return EXIT_FAILED
    if sys.platform in ("darwin", "linux") and Service.here().installed():
        say("Start the new version: codefactory service restart")
    else:
        say("If codefactory up is running, stop it (Ctrl-C) and start it again.")
    return 0


async def _say_if_outdated(gateway_url: str, said: set[str]) -> None:
    """Once for each build the server gets: a redeployed server reconnects every computer, which looks again."""
    build = await newer_build(gateway_url)
    if build is None or build in said:
        return
    said.add(build)
    how = "pull the new machine image" if in_isolated_container() else "run: codefactory update"
    say(f"Your Code Factory has another version of codefactory than this computer. To update, {how}")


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
    use_claude_login: Annotated[
        bool,
        typer.Option(
            "--use-claude-login",
            help="Tasks on a Claude profile use your Claude subscription; the login stays on this computer (Docker "
            "mode). For Claude Code as the whole agent, set CLAUDE_CODE_OAUTH_TOKEN (from claude setup-token).",
        ),
    ] = False,
    use_anthropic_key: Annotated[
        bool,
        typer.Option(
            "--use-anthropic-key",
            help="Tasks whose agent is Claude Code use your ANTHROPIC_API_KEY, which stays on this computer and is "
            "billed to you (Docker mode).",
        ),
    ] = False,
    allow_private_network: Annotated[
        bool,
        typer.Option(
            "--allow-private-network",
            help="Let tasks reach this computer and its network (blocked by default; the internet stays open).",
        ),
    ] = False,
    pass_env: Annotated[
        list[str] | None,
        typer.Option(
            "--pass-env",
            metavar="NAME",
            help="Give tasks this variable of your shell, e.g. NPM_TOKEN (repeatable). The agent can read it.",
        ),
    ] = None,
) -> None:
    """Run your Code Factory tasks on this computer until stopped (Ctrl-C)."""
    _logging()
    passed = _passed(pass_env)

    def work(chosen: MachineMode) -> Work:
        return _up(
            chosen,
            slots=slots,
            gateway=gateway,
            share=share_cli_logins,
            claude=use_claude_login,
            anthropic_key=use_anthropic_key,
            private=allow_private_network,
            passed=passed,
        )

    chosen = _mode(mode)
    _execute(_up_and_stay(chosen, work) if in_isolated_container() else _ask_first(chosen, yes, work))


service_app = typer.Typer(
    name="service",
    help="Keep codefactory up running: started again after a reboot or a crash.",
    add_completion=False,
    no_args_is_help=True,
)
app.add_typer(service_app)


def service_command(
    program: str, *, mode: MachineMode, slots: int, share: bool, claude_login: bool, private: bool
) -> list[str]:
    """What the service runs. ``--yes``: nobody is there to be asked (host mode was confirmed at install)."""
    command = [program, "up", "--mode", mode, "--slots", str(slots), "--yes"]
    flags = {"--share-cli-logins": share, "--use-claude-login": claude_login, "--allow-private-network": private}
    return command + [flag for flag, wanted in flags.items() if wanted]


@service_app.command("install")
def service_install(
    mode: Annotated[str, typer.Option("--mode", help="docker or host (see codefactory up).")] = "docker",
    slots: Annotated[int, typer.Option("--slots", min=1, max=MAX_SLOTS, help="Tasks at the same time.")] = 1,
    yes: Annotated[bool, typer.Option("--yes", help="Needed with --mode host: tasks run directly here.")] = False,
    share_cli_logins: Annotated[
        bool, typer.Option("--share-cli-logins", help="See codefactory up --share-cli-logins.")
    ] = False,
    use_claude_login: Annotated[
        bool,
        typer.Option(
            "--use-claude-login",
            help="See codefactory up. For Claude profiles of the Beats agent only: a setup token is not saved.",
        ),
    ] = False,
    allow_private_network: Annotated[
        bool, typer.Option("--allow-private-network", help="See codefactory up --allow-private-network.")
    ] = False,
) -> None:
    """Start codefactory up now, and again after each reboot, with these options."""
    _logging()
    chosen = _mode(mode) or "docker"
    if chosen == "host" and not yes:
        warn("In host mode tasks run with your rights and nobody is asked after a reboot. Add --yes if you mean it.")
        raise typer.Exit(EXIT_CONFIG)

    program = shutil.which("codefactory") or str(Path(sys.argv[0]).absolute())

    async def install_it() -> int:
        if in_isolated_container():
            warn("In a container the restart policy does this: docker run --restart unless-stopped.")
            return EXIT_CONFIG
        MachineHome.default().load()  # logged in, or it would only fail again and again
        command = service_command(
            program,
            mode=chosen,
            slots=slots,
            share=share_cli_logins,
            claude_login=use_claude_login,
            private=allow_private_network,
        )
        service = Service.here()
        say("If codefactory up is already running somewhere, stop it: one computer connects once.")
        await service.install(command, environment(os.environ))
        say(f"Installed and started. It says what it does in: {service.log}")
        if service.mac:
            say("It starts again when you log in. Keep Docker Desktop set to start at login.")
        else:
            say("To start it at boot without logging in, run once: loginctl enable-linger")
        say("API keys and setup tokens are not saved, so a service does not run Claude Code as the agent.")
        return 0

    _execute(install_it())


@service_app.command("status")
def service_status() -> None:
    """Whether the service is there and running."""
    _logging()

    async def look() -> int:
        service = Service.here()
        if not service.installed():
            say("No service. Make one with: codefactory service install")
            return EXIT_FAILED
        running = await service.running()
        say(f"{'Running' if running else 'Installed, not running'}. Log: {service.log}")
        return 0 if running else EXIT_FAILED

    _execute(look())


@service_app.command("restart")
def service_restart() -> None:
    """Stop and start it again, for example after codefactory update."""
    _logging()

    async def again() -> int:
        await Service.here().restart()
        say("Restarted.")
        return 0

    _execute(again())


@service_app.command("uninstall")
def service_uninstall() -> None:
    """Stop the service and remove it. Your login stays."""
    _logging()

    async def remove() -> int:
        say("Removed." if await Service.here().uninstall() else "There was no service.")
        return 0

    _execute(remove())


@app.command()
def run(
    task_id: Annotated[str, typer.Option("--id", help="The task to run (its id from Superfill or codefactory tasks).")],
    mode: Annotated[str | None, typer.Option("--mode", help="docker or host (see codefactory up).")] = None,
    yes: Annotated[
        bool, typer.Option("--yes", help="Do not ask before running the task directly on this computer.")
    ] = False,
    gateway: Annotated[str | None, typer.Option("--gateway", hidden=True)] = None,
    share_cli_logins: Annotated[
        bool, typer.Option("--share-cli-logins", help="See codefactory up --share-cli-logins.")
    ] = False,
    use_claude_login: Annotated[
        bool, typer.Option("--use-claude-login", help="See codefactory up --use-claude-login.")
    ] = False,
    use_anthropic_key: Annotated[
        bool, typer.Option("--use-anthropic-key", help="See codefactory up --use-anthropic-key.")
    ] = False,
    allow_private_network: Annotated[
        bool,
        typer.Option(
            "--allow-private-network",
            help="Let tasks reach this computer and its network (blocked by default; the internet stays open).",
        ),
    ] = False,
    pass_env: Annotated[
        list[str] | None, typer.Option("--pass-env", metavar="NAME", help="See codefactory up --pass-env.")
    ] = None,
) -> None:
    """Run one queued task on this computer now, and show its progress."""
    _logging()
    passed = _passed(pass_env)

    def work(chosen: MachineMode) -> Work:
        return _run_one(
            task_id,
            mode=chosen,
            gateway=gateway,
            share=share_cli_logins,
            claude=use_claude_login,
            anthropic_key=use_anthropic_key,
            private=allow_private_network,
            passed=passed,
        )

    _execute(_ask_first(_mode(mode), yes, work))


def _passed(names: list[str] | None) -> dict[str, str]:
    try:
        passed = passed_env(names or [], os.environ)
    except ConfigError as error:
        warn(error.message)
        raise typer.Exit(EXIT_CONFIG) from None
    if passed:
        say(f"Tasks get {', '.join(passed)} from your shell. The agent can read them, and so can the code it runs.")
    return passed


def _mode(value: str | None) -> MachineMode | None:
    if value is None:
        return None
    if value not in ("docker", "host"):
        raise typer.BadParameter("--mode is docker or host")
    return "docker" if value == "docker" else "host"


def _ask_first(requested: MachineMode | None, yes: bool, work: Callable[[MachineMode], Work]) -> Callable[[], Work]:
    """The question comes before anything runs: in the middle of it, Ctrl-C would not be heard."""

    def ask() -> Work:
        MachineHome.default().load()  # not logged in: said before anything is asked
        mode = asyncio.run(pick_mode(requested))
        _confirm_host(mode, yes)
        return work(mode)

    return ask


def _confirm_host(mode: MachineMode, yes: bool) -> None:
    if mode != "host" or in_isolated_container() or yes:
        return
    warn("Host mode: the coding agent will run commands directly on this computer, as you, in a folder of its own.")
    warn("Whatever you can read, it can read: your files, your credentials, this computer's Code Factory key. A")
    warn("repository's content can steer an agent. Use Docker mode (or the codefactory-machine image) to keep tasks")
    warn("in containers. Run tasks directly on this computer anyway?")
    if not sys.stdin.isatty() or not typer.confirm("Continue", default=False):
        raise ConfigError("host_not_confirmed", "Not confirmed. Pass --yes to run in host mode without asking.")


async def _up_and_stay(requested: MachineMode | None, work: Callable[[MachineMode], Work]) -> int:
    """``up`` in the machine image. Docker is told to start that container again whenever it ends (``--restart
    unless-stopped``), so one that nobody is logged in to would start and knock on Code Factory for ever. It stays
    instead, and goes on when ``codefactory login`` puts a login into its volume."""
    home = MachineHome.default()
    while True:
        login = home.mark()
        try:
            home.load()
            code = await work(await pick_mode(requested))
            if code != EXIT_CONFIG:
                return code
        except ConfigError as error:
            if error.code not in NO_LOGIN:
                raise
            warn(error.message)
        except ConnectError as error:
            if error.code not in ("revoked", "auth_failed"):
                raise
            warn(error.message)
        say(
            "Waiting for a login: run this container's image with `login` and the same volume. Or remove the container."
        )
        if not await _another_login(home, login):
            return 0


async def _another_login(home: MachineHome, before: bytes) -> bool:
    """Wait until there is a login other than this one, or for an hour. False: told to stop."""
    stop = asyncio.Event()
    _on_signals(stop)
    until = time.monotonic() + LOOK_AGAIN_S
    while not stop.is_set():
        now = home.mark()
        if (now and now != before) or time.monotonic() > until:
            return True
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=LOGIN_POLL_S)
    return False


def _no_credential_passed(claude: bool, passed: Mapping[str, str]) -> None:
    """``--pass-env`` would put into the sandbox what Claude's pass-through is there to keep out of it."""
    names = [name for name in passed if name in CREDENTIAL_ENV.values()]
    if claude and names:
        raise ConfigError(
            "claude_credential_passed",
            f"--pass-env {names[0]} would give tasks your Claude credential. Leave it out: Claude in a task works "
            "without it.",
        )


async def _claude(
    login: bool, api_key: bool, mode: MachineMode, environ: Mapping[str, str]
) -> tuple[str | None, ClaudeCode | None]:
    """What the user lets tasks use of Claude: where sandboxes reach it as the Beats agent's model (D-102), and Claude
    Code as the whole agent with what it is billed to (D-104). Neither unless asked for."""
    if not login and not api_key:
        return None, None
    flags = "--use-claude-login and --use-anthropic-key"
    if mode != "docker" or in_isolated_container():
        raise ConfigError(
            "claude_needs_docker_mode", f"{flags} work with codefactory up on your computer itself, in Docker mode."
        )
    agent = credential("api_key", environ) if api_key else None
    if api_key and agent is None:
        raise ConfigError(
            "claude_key_missing", f"--use-anthropic-key needs {CREDENTIAL_ENV['api_key']} set in this shell."
        )
    subscription = credential("subscription", environ) if login else None
    if agent is not None and subscription is not None:
        raise ConfigError(
            "claude_choose_one",
            "Claude Code as the agent is billed to your API key or to your subscription, not both: leave out "
            f"--use-claude-login or {CREDENTIAL_ENV['subscription']}.",
        )
    agent = agent or subscription
    host = await asyncio.to_thread(bind_host, needs_node=login)
    if login:
        await bridge_command(MachineHome.default().root, environ)  # installed now: a task should not wait, or fail
        say(
            "Tasks on a Claude profile use this computer's Claude Code login. It stays here, and uses your Claude "
            "limits."
        )
        warn(
            "Anthropic's terms do not clearly allow using a Claude subscription through another product. The risk to "
            "your Claude account is yours. --use-anthropic-key uses an API key instead."
        )
        if subscription is None:
            say(f"Claude Code as the whole agent is off: set {CREDENTIAL_ENV['subscription']} (claude setup-token).")
    if agent is not None:
        billed = "your Anthropic API key, billed to you" if agent.auth == "api_key" else "your Claude subscription"
        say(f"Tasks whose agent is Claude Code use {billed}. It stays on this computer.")
    return host if login else None, ClaudeCode(host, agent) if agent is not None else None


async def _up(
    mode: MachineMode,
    *,
    slots: int,
    gateway: str | None,
    share: bool,
    claude: bool = False,
    anthropic_key: bool = False,
    private: bool,
    passed: Mapping[str, str],
) -> int:
    home = MachineHome.default()
    config, key = home.load()
    say(f"codefactory {cli_version()} · {config.machine_name} · {mode} mode · {slots} task(s) at a time")
    _no_credential_passed(claude or anthropic_key, passed)
    claude_host, claude_code = await _claude(claude, anthropic_key, mode, os.environ)
    room = await asyncio.to_thread(room_for, mode, disk_folders(home.root))
    apps = local_apps(mode, owner=sandbox_owner(config.machine_id), say=say, room=room)
    try:
        return await _take_tasks(
            home,
            config,
            key,
            mode,
            slots=slots,
            gateway=gateway,
            share=share,
            claude_host=claude_host,
            claude_code=claude_code,
            private=private,
            passed=passed,
            apps=apps,
            room=room,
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
    claude_host: str | None = None,
    claude_code: ClaudeCode | None = None,
    private: bool,
    passed: Mapping[str, str],
    apps: LocalApps | None,
    room: Room,
) -> int:
    """Connected, and again after each break, until stopped. The apps of finished tasks outlive a connection."""
    stop = asyncio.Event()
    _on_signals(stop)
    slot = ExecutorSlot()
    delay = 1.0
    swept = worked = False
    turned_away = 0
    told: set[str] = set()  # builds of the server's that an update was already mentioned for
    if not await _wait_for_room(room, stop):
        return 0
    with contextlib.suppress(ConnectError):  # not reachable now: tried again below, with this
        await _get_image(config, key, mode, gateway=gateway, stop=stop)
    while not stop.is_set():
        executor: MachineExecutor | None = None
        slot.clear()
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
        try:
            if worked:
                await _able(mode, room)  # else a task could be sent here in the moment before it is missed
            welcome = await _open(connection, stop)
            if welcome is None:
                break
            if mode == "docker" and not await has_image(welcome.sandbox_image):
                await connection.close()  # no task is sent here meanwhile
                await _download(welcome.sandbox_image, stop)
                continue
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
                    if await sweep_leftovers(runtime, owner=sandbox_owner(config.machine_id), runs_dir=home.runs_dir):
                        say("Removed what an earlier run left behind.")
                swept = True
            with contextlib.suppress(Exception):
                await tidy_docker(runtime)
            executor = MachineExecutor(
                settings=runtime.settings,
                sandboxes=runtime.sandboxes,
                engine=runtime.engine,
                mode=mode,
                runs_dir=home.runs_dir,
                machine_id=config.machine_id,
                git_url=welcome.git_url,
                share_cli_logins=share,
                claude_host=claude_host,
                claude_code=claude_code,
                slots=slots,
                apps=apps,
                pass_env=passed,
                able=partial(_able, mode, room),
                no_room=room.runs_out,
            )
            executor.bind(connection)
            slot.set(executor)
            say(f"Connected to Code Factory. Waiting for tasks ({_now()}).")
            await _say_if_outdated(gateway or config.gateway_url, told)
            delay = 1.0
            worked = True
            turned_away = TURNED_AWAY_MAX
            await _first(connection.closed, stop)
            if stop.is_set():
                say("Stopping: running tasks go back to the queue.")
            await connection.close()
            await executor.stop_all()
            await _close_sandboxes(runtime.sandboxes)
            if connection.bye is not None and connection.bye.code in ("revoked", "replaced"):
                warn(connection.bye.message)
                if connection.bye.code == "revoked":
                    await asyncio.to_thread(remove_runs, home.runs_dir)
                    return EXIT_CONFIG
                return 0
            if not stop.is_set():
                warn(f"Disconnected from Code Factory ({_now()}); reconnecting.")
        except ConnectError as error:
            if error.code == "already_connected" and turned_away > 0:
                # This very command was connected before. Its connection broke, and Code Factory still waits for it.
                turned_away -= 1
                warn("Code Factory has not noticed yet that the earlier connection of this command is gone.")
            elif error.permanent:
                if error.code == "revoked":  # no task of this machine will ever continue here
                    await asyncio.to_thread(remove_runs, home.runs_dir)
                raise
            else:
                warn(error.message)
            warn(f"Trying again in {delay:.0f}s.")
        except (SandboxError, ConfigError, OSError) as error:
            # Docker restarts for an update, or wakes up later than this command; a new image cannot be downloaded now.
            await connection.close()  # no task is sent here meanwhile
            if not worked:
                raise
            warn(error.message if isinstance(error, CodeFactoryError) else f"{type(error).__name__}: {error}"[:300])
            warn(f"Trying again in {delay:.0f}s.")
        if executor is not None:
            await executor.stop_all()
        if not stop.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=delay * random.uniform(0.8, 1.2))  # noqa: S311
            delay = min(delay * 2, RECONNECT_MAX_S)
    return 0


async def _able(mode: MachineMode, room: Room) -> None:
    """Whether a task can run here now: Docker is there, and room on the disk."""
    await pick_mode(mode)
    await asyncio.to_thread(room.check)


async def _wait_for_room(room: Room, stop: asyncio.Event) -> bool:
    """A command somebody typed ends and says why. In the machine image it waits: Docker would start it again and again.
    False: told to stop."""
    said = False
    while not stop.is_set():
        try:
            await asyncio.to_thread(room.check)
        except ConfigError as error:
            if not in_isolated_container():
                raise
            if not said:
                warn(error.message)
            said = True
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=ROOM_POLL_S)
            continue
        return True
    return False


async def _run_one(
    task_id: str,
    *,
    mode: MachineMode,
    gateway: str | None,
    share: bool,
    claude: bool = False,
    anthropic_key: bool = False,
    private: bool,
    passed: Mapping[str, str],
) -> int:
    task_id = _task_id(task_id)
    _no_credential_passed(claude or anthropic_key, passed)
    claude_host, claude_code = await _claude(claude, anthropic_key, mode, os.environ)
    home = MachineHome.default()
    config, key = home.load()
    slot = ExecutorSlot()
    stop = asyncio.Event()
    _on_signals(stop)
    room = await asyncio.to_thread(room_for, mode, disk_folders(home.root))
    room.check()
    await _get_image(config, key, mode, gateway=gateway, stop=stop)
    if stop.is_set():
        return EXIT_INTERRUPTED

    connection = GatewayConnection(
        config,
        key,
        role="runner",
        version=cli_version(),
        platform=machine_platform(in_container=in_isolated_container()),
        mode=mode,
        slots=1,
        only_task=task_id,
        connect_url=gateway,
        on_run=slot.on_run,
        on_cancel=slot.on_cancel,
        on_unreadable=slot.on_unreadable,
    )
    welcome = await _open(connection, stop)
    if welcome is None:
        return EXIT_INTERRUPTED
    await _say_if_outdated(gateway or config.gateway_url, set())
    runtime = build_runtime(
        mode=mode,
        sandbox_image=welcome.sandbox_image,
        runs_dir=ensure_runs_dir(home.runs_dir),
        sandboxes_dir=home.sandboxes_dir,
        gateway_url=config.gateway_url,
        native_logins=share,
        allow_private_network=private,
    )
    with contextlib.suppress(Exception):
        await sweep_leftovers(runtime, owner=sandbox_owner(config.machine_id), runs_dir=home.runs_dir)
    # Somebody who watches can open the task's app and end it with Ctrl-C; a script waits for the task only.
    apps = local_apps(mode, owner=sandbox_owner(config.machine_id), say=say, room=room, keeps=sys.stdout.isatty())
    executor = MachineExecutor(
        settings=runtime.settings,
        sandboxes=runtime.sandboxes,
        engine=runtime.engine,
        mode=mode,
        runs_dir=home.runs_dir,
        machine_id=config.machine_id,
        git_url=welcome.git_url,
        console=True,
        share_cli_logins=share,
        claude_host=claude_host,
        claude_code=claude_code,
        slots=1,
        apps=apps,
        pass_env=passed,
        no_room=room.runs_out,
    )
    executor.bind(connection)
    slot.set(executor)
    try:
        taken = await connection.call("task_take", {"task_id": task_id})
        say(f'Running "{taken["task"]["title"]}" on {config.machine_name} ({mode} mode).')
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


async def _open(connection: GatewayConnection, stop: asyncio.Event) -> Welcome | None:
    """Connected, or None when the user stopped it first: a server that accepts a connection and then says nothing
    would hold Ctrl-C up."""
    opening = asyncio.create_task(connection.open())
    await _first(opening, stop)
    if opening.done():
        return await opening
    opening.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await opening
    return None


async def _get_image(
    config: MachineConfig, key: MachineKey, mode: MachineMode, *, gateway: str | None, stop: asyncio.Event
) -> None:
    """Before this computer says that it takes tasks: the image they run in (Docker mode)."""
    if mode != "docker":
        return
    connection = _client(config, key, gateway=gateway)
    welcome = await _open(connection, stop)
    await connection.close()
    if welcome is not None and not await has_image(welcome.sandbox_image):
        await _download(welcome.sandbox_image, stop)


async def _download(image: str, stop: asyncio.Event) -> None:
    say(f"Downloading {image}, which tasks run in. This happens once and can take a while.")
    if await pull_image(image, say=say, stop=stop):
        say("Downloaded.")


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
    """With ``follow`` a connection that breaks (Code Factory restarts, the computer slept) is made again, and the steps
    go on after the last one shown."""
    task_id = _task_id(task_id)
    config, key = MachineHome.default().load()
    after = 0
    delay, worked, lost = 1.0, False, False
    while True:
        try:
            async with _client(config, key) as connection:
                while True:
                    data = await connection.call("task_get", {"task_id": task_id, "after_seq": after})
                    if lost:
                        warn("Connected again.")
                    delay, worked, lost = 1.0, True, False
                    events = cast(list[dict[str, Any]], data.get("events") or [])
                    for event in events:
                        after = max(after, int(event["seq"]))
                        at = datetime.fromisoformat(event["at"]).astimezone()  # the reader's own time
                        say(f"{at:%H:%M:%S}  {event['kind']:<14} {event['summary']}")
                    if events and (not follow or len(events) >= 100):
                        continue  # they come in parts: there may be more
                    task = data["task"]
                    done = task["status"] in {s.value for s in TaskStatus if s.is_terminal} | {"awaiting_approval"}
                    if not follow or done:
                        say(f"Status: {task['status']}" + (f" · {task['pr_url']}" if task.get("pr_url") else ""))
                        return 0
                    await asyncio.sleep(2)
        except (ConnectError, CallFailed) as error:
            passing = error.code in _PASSING_FAILURES if isinstance(error, CallFailed) else not error.permanent
            if not (follow and worked and passing):
                raise
            if not lost:
                warn(f"{error.message} Trying again; Ctrl-C ends it.")
            lost = True
        await asyncio.sleep(delay)
        delay = min(delay * 2, RECONNECT_MAX_S)


_PASSING_FAILURES = frozenset({"timeout", "internal_error", "busy"})
"""A call the gateway did not answer now, its database being away for example."""


@app.command()
def approve(
    task_id: Annotated[str, typer.Option("--id", help="The task waiting for approval.")],
    yes: Annotated[bool, typer.Option("--yes", help="Also when the change seems to contain a key.")] = False,
) -> None:
    """Approve a finished task: Code Factory pushes it."""
    _logging()
    _execute(_approve_after_a_look(task_id, yes))


def _approve_after_a_look(task_id: str, yes: bool) -> Callable[[], Work]:
    """The question comes when no connection is open: it can stay on the screen for as long as it likes."""

    def ask() -> Work:
        task = asyncio.run(_call("task_get", {"task_id": _task_id(task_id)}))["task"]
        keys = cast(list[str], task.get("keys") or [])
        named = bool(keys or task.get("keys_unsearched"))
        if task["status"] == "awaiting_approval" and named:
            if keys:
                warn("The change seems to contain a key or password:")
                for place in keys:
                    warn(f"  {place}")
                warn("Everyone who can read the repository will see it.")
            if task.get("keys_unsearched"):
                warn("Not all of the change could be searched for keys and passwords.")
            if not yes and (not sys.stdin.isatty() or not typer.confirm("Push it all the same", default=False)):
                raise ConfigError("keys_not_confirmed", "Not approved. Pass --yes to approve it without being asked.")
        return _simple("task_approve", task_id, "Approved; pushing.", **({"keys_shown": True} if named else {}))

    return ask


async def _call(method: str, params: dict[str, Any]) -> dict[str, Any]:
    config, key = MachineHome.default().load()
    async with _client(config, key) as connection:
        return await connection.call(method, params)


@app.command()
def cancel(task_id: Annotated[str, typer.Option("--id", help="The task.")]) -> None:
    """Stop a task."""
    _logging()
    _execute(_simple("task_cancel", task_id, "Cancel requested."))


async def _simple(method: str, task_id: str, done: str, **more: Any) -> int:
    data = await _call(method, {"task_id": _task_id(task_id), **more})
    say(f"{done} ({data['task']['status']})")
    return 0


# ---------------------------------------------------------------------------------------------------------- helpers


def _task_id(text: str) -> str:
    text = text.strip()
    if not TASK_ID.fullmatch(text):
        raise ConfigError("bad_task_id", "That is no task id. Copy it from Superfill or from: codefactory tasks")
    return text


def _client(config: MachineConfig, key: MachineKey, *, gateway: str | None = None) -> GatewayConnection:
    return GatewayConnection(
        config,
        key,
        role="client",
        version=cli_version(),
        platform=machine_platform(in_container=in_isolated_container()),
        connect_url=gateway or os.environ.get("CODEFACTORY_GATEWAY") or None,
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
