"""End-to-end FFmpeg integration tests using synthetic generated clips.

Verifies real encoding across H.264, H.265, VP9, AV1, CRF social preset, and
GIF, asserting every target-size output lands strictly <= target bytes.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from bittrim.core import compressor
from bittrim.core.ffmpeg import detect_capabilities, probe_video

pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="ffmpeg/ffprobe required for integration tests",
)


@pytest.fixture(scope="module")
def sample_video(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Generate a noisy 4-second 720p 60fps clip with stereo audio."""
    out = tmp_path_factory.mktemp("media") / "noisy_sample.mp4"
    cmd = [
        "ffmpeg", "-y",
        "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=60:duration=4",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18",
        "-c:a", "aac", "-b:a", "128k", "-ac", "2",
        "-pix_fmt", "yuv420p",
        str(out),
    ]
    subprocess.run(cmd, check=True, capture_output=True)
    return out


@pytest.mark.parametrize("codec_key", ["h264", "h265", "vp9", "av1"])
def test_target_size_under_1mb_all_codecs(sample_video: Path, tmp_path: Path, codec_key: str):
    caps = detect_capabilities()
    from bittrim.core.presets import CODEC_SPECS

    spec = CODEC_SPECS[codec_key]
    if not caps.has_encoder(spec.video_encoder):
        pytest.skip(f"{spec.video_encoder} unavailable")

    info = probe_video(sample_video)
    target_bytes = compressor.mb_to_bytes(1.0)
    plan = compressor.build_plan(
        info,
        target_bytes=target_bytes,
        codec_key=codec_key,
        quality_profile="fast",
        caps=caps,
    )
    out = tmp_path / f"out-{codec_key}{plan.extension}"
    result = compressor.compress_to_target(sample_video, out, plan, info=info)

    assert out.exists()
    assert result.within_target is True
    assert out.stat().st_size <= target_bytes
    probed = probe_video(out)
    assert probed.duration > 3.5


def test_social_crf_and_gif_presets(sample_video: Path, tmp_path: Path):
    caps = detect_capabilities()
    info = probe_video(sample_video)

    # Social CRF mode
    social_plan = compressor.build_plan(
        info, mode="crf", codec_key="h264", crf=26, quality_profile="fast", caps=caps
    )
    social_out = tmp_path / "social.mp4"
    res_social = compressor.compress_to_target(sample_video, social_out, social_plan, info=info)
    assert social_out.exists()
    assert res_social.compressed_bytes > 0

    # Animated GIF mode
    gif_plan = compressor.build_plan(
        info, mode="gif", max_fps=10, resolution_override=320, caps=caps
    )
    gif_out = tmp_path / "clip.gif"
    res_gif = compressor.compress_to_target(sample_video, gif_out, gif_plan, info=info)
    assert gif_out.exists()
    assert res_gif.compressed_bytes > 0
