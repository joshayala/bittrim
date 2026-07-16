"""Command registry for jayala.

Each command module must expose a ``register(app: typer.Typer)`` function.
Add new command modules to ``COMMAND_MODULES`` to make them available on the
CLI — the root app in ``jayala.cli`` iterates this list automatically.
"""

from __future__ import annotations

from jayala.commands import compress

# The single source of truth for available subcommands.
COMMAND_MODULES = [
    compress,
]

__all__ = ["COMMAND_MODULES"]
