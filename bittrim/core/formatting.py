"""Small formatting helpers shared across BitTrim commands.

All file-size displays use decimal MB (1,000,000 bytes = 1 MB) so reported
sizes always agree with the target-size math and macOS/web upload validators.
"""

from __future__ import annotations

BYTES_PER_KB = 1_000
BYTES_PER_MB = 1_000_000
BYTES_PER_GB = 1_000_000_000
BYTES_PER_TB = 1_000_000_000_000


def human_size(num_bytes: float) -> str:
    """Format a byte count using decimal SI units (e.g. ``0.94 MB``)."""
    value = float(max(num_bytes, 0))
    for unit, threshold in (
        ("TB", BYTES_PER_TB),
        ("GB", BYTES_PER_GB),
        ("MB", BYTES_PER_MB),
        ("KB", BYTES_PER_KB),
    ):
        if value >= threshold:
            return f"{value / threshold:.2f} {unit}"
    return f"{int(value)} B"


def format_mb(num_bytes: float) -> str:
    """Always format a byte count in decimal MB (e.g. ``0.94 MB``)."""
    return f"{max(num_bytes, 0) / BYTES_PER_MB:.2f} MB"


def reduction_percent(original_bytes: int, compressed_bytes: int) -> float:
    """Return the size reduction as a percentage (can be negative if larger)."""
    if original_bytes <= 0:
        return 0.0
    return (1 - compressed_bytes / original_bytes) * 100


def format_duration(seconds: float) -> str:
    """Format seconds as a friendly duration string (e.g. ``12.4s`` or ``2:05``)."""
    if seconds < 60:
        return f"{seconds:.1f}s"
    total = int(round(seconds))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"
