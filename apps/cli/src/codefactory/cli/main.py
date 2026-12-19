"""The `cf` command. Commands arrive in M6 (brief 01 §4.7); M1 only provides the entry point."""

from importlib.metadata import version
from typing import Annotated

import typer

app = typer.Typer(
    name="cf",
    help="Code Factory: run a coding agent on a repository in an isolated sandbox.",
    no_args_is_help=True,
    add_completion=False,
)


def _show_version(value: bool) -> None:
    if value:
        typer.echo(f"cf {version('codefactory-cli')}")
        raise typer.Exit


@app.callback()
def main(
    _version: Annotated[
        bool,
        typer.Option("--version", callback=_show_version, is_eager=True, help="Show the version and exit."),
    ] = False,
) -> None:
    """Code Factory command line."""
