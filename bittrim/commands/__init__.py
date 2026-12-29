"""Command registry for BitTrim.

Each command module exposes ``register(app: typer.Typer)``.
Add new command modules to ``COMMAND_MODULES`` to expose them on the CLI.
"""

from __future__ import annotations

from bittrim.commands import compress, wizard

COMMAND_MODULES = [
    wizard,
    compress,
]

__all__ = ["COMMAND_MODULES"]
