"""Main CLI entry point for jayala.

This module is intentionally thin: it only wires subcommands into the root
Typer application. All real work lives in the ``jayala.commands`` and
``jayala.core`` packages, keeping the entry point decoupled from tool logic.

To add a new subcommand (e.g. ``jayala format-image``):
    1. Create a module under ``jayala/commands/`` exposing ``register(app)``.
    2. Add it to ``COMMAND_MODULES`` in ``jayala/commands/__init__.py``.
That's it — no changes to this file are required.
"""

from __future__ import annotations

import typer

from jayala import __version__
from jayala.commands import COMMAND_MODULES

app = typer.Typer(
    name="jayala",
    help="jayala — a modular local media & dev CLI toolkit.",
    no_args_is_help=True,
    add_completion=False,
    rich_markup_mode="rich",
)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"jayala {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    _version: bool = typer.Option(
        False,
        "--version",
        "-V",
        help="Show the jayala version and exit.",
        callback=_version_callback,
        is_eager=True,
    ),
) -> None:
    """jayala root command group."""


# Auto-register every command module. This is the extensibility seam.
for module in COMMAND_MODULES:
    module.register(app)


if __name__ == "__main__":  # pragma: no cover
    app()
