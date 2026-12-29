"""Unit tests for BitTrim path sanitization and decimal MB formatting."""

from pathlib import Path

from bittrim.core.formatting import format_duration, format_mb, human_size, reduction_percent
from bittrim.core.paths import default_output_path, format_size_slug, sanitize_input_path


def test_sanitize_quoted_path():
    assert sanitize_input_path("'/tmp/my video clip.mov'") == Path("/tmp/my video clip.mov")
    assert sanitize_input_path('"/tmp/my video clip.mov"') == Path("/tmp/my video clip.mov")


def test_sanitize_posix_escaped_spaces():
    assert sanitize_input_path(r"/tmp/my\ video\ \(1\).mp4") == Path("/tmp/my video (1).mp4")


def test_sanitize_blank_and_tilde():
    assert sanitize_input_path("   ") == Path("")
    expanded = sanitize_input_path("~/movie.mp4")
    assert expanded.name == "movie.mp4"
    assert "~" not in str(expanded)


def test_default_output_path_and_slugs():
    src = Path("/tmp/demo.mov")
    assert default_output_path(src, ".mp4", "1mb") == Path("/tmp/demo-bittrim-1mb.mp4")
    assert default_output_path(src, ".gif") == Path("/tmp/demo-bittrim.gif")
    assert format_size_slug(1.0) == "1mb"
    assert format_size_slug(2.5) == "2p5mb"


def test_decimal_mb_formatting():
    assert human_size(1_000_000) == "1.00 MB"
    assert format_mb(950_000) == "0.95 MB"
    assert reduction_percent(10_000_000, 1_000_000) == 90.0
    assert format_duration(12.4) == "12.4s"
    assert format_duration(125) == "2:05"
