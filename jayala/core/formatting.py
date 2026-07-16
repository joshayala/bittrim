"""Small formatting helpers shared across commands."""

from __future__ import annotations


def human_size(num_bytes: float) -> str:
    """Format a byte count as a human-readable string (e.g. ``0.92 MB``)."""
    value = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(value)} {unit}"
            return f"{value:.2f} {unit}"
        value /= 1024
    return f"{value:.2f} TB"


def reduction_percent(original_bytes: int, compressed_bytes: int) -> float:
    """Return the size reduction as a percentage (0–100)."""
    if original_bytes <= 0:
        return 0.0
    return (1 - compressed_bytes / original_bytes) * 100
