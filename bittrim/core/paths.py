"""Cross-platform path sanitization and output naming helpers."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Optional

_POSIX_ESCAPE_RE = re.compile(r"\\([ \t'\"()\[\]{}&;!$`])")


def sanitize_input_path(raw: str) -> Path:
    """Normalize a user-provided or drag-and-dropped file path.

    Handles common terminal drag-and-drop artifacts on macOS, Linux, and Windows:
    * Leading/trailing whitespace and newlines
    * Matching surrounding single or double quotes (e.g. ``'/Users/me/My Video.mp4'``)
    * POSIX backslash-escaped spaces and shell punctuation (e.g. ``My\\ Video.mov``)
    * Leading ``~`` home directory expansion
    """
    text = raw.strip()
    if not text:
        return Path("")

    # Strip matching surrounding quotes (Finder / Windows Explorer drag-and-drop).
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        text = text[1:-1]
    elif os.name != "nt":
        # Unescape shell-escaped characters only when unquoted on POSIX systems
        # so Windows backslash separators are never mangled.
        text = _POSIX_ESCAPE_RE.sub(r"\1", text)

    text = text.strip()
    if not text:
        return Path("")

    return Path(text).expanduser()


def default_output_path(
    input_path: Path,
    extension: str = ".mp4",
    suffix_label: Optional[str] = None,
) -> Path:
    """Build a clean, non-colliding default output path beside ``input_path``.

    Examples:
        ``clip.mov`` + ``target 1MB`` -> ``clip-bittrim-1mb.mp4``
        ``clip.mp4`` + ``gif``        -> ``clip-bittrim.gif``
    """
    ext = extension if extension.startswith(".") else f".{extension}"
    label = f"-{suffix_label}" if suffix_label else ""
    candidate = input_path.with_name(f"{input_path.stem}-bittrim{label}{ext}")
    if candidate.resolve() == input_path.resolve():
        candidate = input_path.with_name(f"{input_path.stem}-bittrim-out{ext}")
    return candidate


def format_size_slug(target_mb: float) -> str:
    """Return a compact filename slug for a target MB value (e.g. ``1mb``, ``2.5mb``)."""
    if float(target_mb).is_integer():
        return f"{int(target_mb)}mb"
    return f"{target_mb:g}mb".replace(".", "p")
