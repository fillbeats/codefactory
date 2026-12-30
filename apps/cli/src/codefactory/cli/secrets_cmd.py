"""``cf secrets``: workspace secrets for a repository's checks (step 5), encrypted with ``CF_VAULT_KEY``.

Values are read from standard input (or a hidden prompt), never from the command line, so they stay out of shell
history and process lists. They go to the check commands only, never to the agent.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Awaitable, Callable
from typing import Annotated

import typer

from codefactory.cli.output import Output
from codefactory.core import CodeFactoryError, ConfigError, Settings, configure_logging
from codefactory.store import PostgresTaskStore, TaskStore, async_database_url
from codefactory.store.user_tokens import new_keys
from codefactory.store.vault import Vault, check_name

secrets_app = typer.Typer(no_args_is_help=True, help="Workspace secrets for checks (encrypted with CF_VAULT_KEY).")

Owner = Annotated[str, typer.Option("--owner", help="Superfill user id the workspace belongs to.")]
Repo = Annotated[str, typer.Option("--repo", help="owner/name of the GitHub repository.")]


def _run(body: Callable[[Settings, TaskStore, Output], Awaitable[int]], *, needs_vault: bool) -> None:
    out = Output()
    try:
        settings = Settings()
        configure_logging(settings)
        if settings.database_url is None:
            raise ConfigError("database_not_configured", "Set CF_DATABASE_URL to the Code Factory database.")
        if needs_vault and settings.vault_key is None:
            raise ConfigError("vault_not_configured", "Set CF_VAULT_KEY (cf secrets keygen makes one).")
        url = async_database_url(settings.database_url.get_secret_value())

        async def main() -> int:
            store = PostgresTaskStore.connect(url)
            try:
                return await body(settings, store, out)
            finally:
                await store.close()

        code = asyncio.run(main())
    except ConfigError as error:
        out.error(error.message)
        code = 2
    except CodeFactoryError as error:
        out.error(error.message)
        code = 1
    raise typer.Exit(code)


@secrets_app.command("keygen")
def keygen(
    user_tokens: Annotated[
        bool, typer.Option("--user-tokens", help="The pair of keys that lets users save their own Vizhi token.")
    ] = False,
) -> None:
    """Print a new CF_VAULT_KEY. Keep it with your other secrets; losing it makes stored secrets unreadable."""
    if user_tokens:
        private, public = new_keys()
        print(f"CF_USER_TOKENS_KEY={private}\nCF_USER_TOKENS_PUBLIC_KEY={public}")
        return
    print(Vault.generate_key())


@secrets_app.command("set")
def set_secret(
    name: Annotated[str, typer.Argument(help="Variable name, e.g. NPM_TOKEN.")], owner: Owner, repo: Repo
) -> None:
    """Create or replace a secret. The value is read from stdin (or a hidden prompt)."""
    check_name(name)
    value = typer.prompt(f"Value for {name}", hide_input=True) if sys.stdin.isatty() else sys.stdin.read()
    value = value.rstrip("\n")
    if not value:
        raise typer.BadParameter("the value is empty")

    async def body(settings: Settings, store: TaskStore, out: Output) -> int:
        if settings.vault_key is None:  # checked by _run already
            raise ConfigError("vault_not_configured", "Set CF_VAULT_KEY.")
        await Vault(settings.vault_key).put(store, owner=owner, repository=repo, name=name, value=value)
        out.line(f"Saved {name} for {repo}.")
        return 0

    _run(body, needs_vault=True)


@secrets_app.command("ls")
def list_secrets(owner: Owner, repo: Repo) -> None:
    """Names of the secrets of a workspace (never the values)."""

    async def body(_settings: Settings, store: TaskStore, out: Output) -> int:
        names = await store.list_secret_names(owner=owner, repository=repo)
        out.line("\n".join(sorted(names)) if names else f"No secrets for {repo}.")
        return 0

    _run(body, needs_vault=False)


@secrets_app.command("rm")
def remove_secret(name: Annotated[str, typer.Argument(help="Variable name.")], owner: Owner, repo: Repo) -> None:
    """Delete a secret."""

    async def body(_settings: Settings, store: TaskStore, out: Output) -> int:
        removed = await store.delete_secret(owner=owner, repository=repo, name=name)
        out.line(f"Removed {name}." if removed else f"{name} was not set.")
        return 0 if removed else 1

    _run(body, needs_vault=False)
