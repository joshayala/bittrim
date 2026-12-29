"""Main CLI entry point for BitTrim.

Running ``bittrim`` with no arguments opens the friendly interactive wizard.
Power users can run ``bittrim compress <INPUT> [OPTIONS]`` directly.
"""

from __future__ import annotations

import typer

from bittrim import __version__
from bittrim.commands import COMMAND_MODULES
from bittrim.commands.wizard import run_wizard

app = typer.Typer(
    name="bittrim",
    help="BitTrim — shrink any video to the exact size you need.",
    no_args_is_help=False,
    add_completion=False,
    rich_markup_mode="rich",
)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"bittrim {__version__}")
        raise typer.Exit()


@app.callback(invoke_without_command=True)
def main(
    ctx: typer.Context,
    _version: bool = typer.Option(
        False,
        "--version",
        "-V",
        help="Show the BitTrim version and exit.",
        callback=_version_callback,
        is_eager=True,
    ),
) -> None:
    """BitTrim root command — launches the guided wizard when run without a subcommand."""
    if ctx.invoked_subcommand is None:
        run_wizard()


for module in COMMAND_MODULES:
    module.register(app)


if __name__ == "__main__":  # pragma: no cover
    app()
