"""Unit tests for BitTrim bitrate math, overhead, HDR, portrait scaling, and retries."""

from bittrim.core import compressor
from bittrim.core.ffmpeg import Capabilities, VideoInfo

FULL_CAPS = Capabilities(
    encoders=frozenset({"libx264", "libx265", "libvpx-vp9", "libsvtav1", "libopus", "aac", "aac_at"}),
    filters=frozenset({"hqdn3d", "libvmaf"}),
    platform="darwin",
)

MINIMAL_CAPS = Capabilities(
    encoders=frozenset({"libx264", "aac"}),
    filters=frozenset(),
    platform="linux",
)


def _info(**kwargs) -> VideoInfo:
    defaults = dict(
        duration=30.0,
        width=1920,
        height=1080,
        has_audio=True,
        size_bytes=50_000_000,
        fps=30.0,
        video_codec="h264",
        audio_codec="aac",
        audio_channels=2,
        pix_fmt="yuv420p",
    )
    defaults.update(kwargs)
    return VideoInfo(**defaults)


def test_long_video_1mb_does_not_exceed_budget_math():
    info = _info(duration=90.0, size_bytes=80_000_000)
    target_bytes = compressor.mb_to_bytes(1.0)
    plan = compressor.build_plan(info, target_bytes=target_bytes, codec_key="h264", caps=FULL_CAPS)

    total_est_bytes = (
        (plan.video_bitrate_kbps + plan.audio_bitrate_kbps) * 1000 * info.duration / 8
        + plan.overhead_bytes
    )
    assert total_est_bytes <= target_bytes
    assert plan.audio_channels == 1  # mono downmix at tight bitrate


def test_size_targets_1_to_5_mb_scale_monotonically():
    info = _info(duration=20.0)
    bitrates = []
    for mb in (1.0, 2.0, 3.0, 4.0, 5.0):
        plan = compressor.build_plan(info, target_bytes=compressor.mb_to_bytes(mb), caps=FULL_CAPS)
        bitrates.append(plan.video_bitrate_kbps)
    assert bitrates == sorted(bitrates)
    assert bitrates[0] < bitrates[-1]


def test_portrait_short_edge_scaling_matches_landscape():
    land = _info(width=1920, height=1080, duration=20.0)
    port = _info(width=1080, height=1920, duration=20.0)
    target = compressor.mb_to_bytes(1.0)

    p_land = compressor.build_plan(land, target_bytes=target, caps=FULL_CAPS)
    p_port = compressor.build_plan(port, target_bytes=target, caps=FULL_CAPS)

    assert p_land.target_short_edge == p_port.target_short_edge
    assert p_port.is_portrait is True
    lw, lh = p_land.estimated_output_dimensions
    pw, ph = p_port.estimated_output_dimensions
    assert (pw, ph) == (lh, lw)


def test_60fps_caps_to_30_or_24_under_tight_budget():
    info = _info(duration=30.0, fps=60.0)
    plan = compressor.build_plan(info, target_bytes=compressor.mb_to_bytes(1.0), caps=FULL_CAPS)
    assert plan.target_fps in (24, 30)
    assert plan.fps_capped is True


def test_hdr_preserved_on_h265_and_warns_on_h264_without_zscale():
    hdr = _info(pix_fmt="yuv420p10le", color_transfer="smpte2084", color_primaries="bt2020")

    p265 = compressor.build_plan(hdr, target_bytes=compressor.mb_to_bytes(2.0), codec_key="h265", caps=FULL_CAPS)
    assert p265.preserve_10bit is True

    p264 = compressor.build_plan(hdr, target_bytes=compressor.mb_to_bytes(2.0), codec_key="h264", caps=FULL_CAPS)
    assert p264.preserve_10bit is False
    assert any("HDR" in w for w in p264.warnings)


def test_missing_codec_falls_back_cleanly_to_h264():
    info = _info(duration=10.0)
    plan = compressor.build_plan(
        info, target_bytes=compressor.mb_to_bytes(2.0), codec_key="av1", caps=MINIMAL_CAPS
    )
    assert plan.codec_key == "h264"
    assert any("falling back" in w for w in plan.warnings)


def test_retry_tightener_always_reduces_bitrate():
    info = _info(duration=20.0)
    target = compressor.mb_to_bytes(1.0)
    plan = compressor.build_plan(info, target_bytes=target, caps=FULL_CAPS)
    tighter = compressor._tighten_plan_for_retry(plan, target, int(target * 1.12), retry_index=0)
    assert tighter.video_bitrate_kbps < plan.video_bitrate_kbps

    tighter2 = compressor._tighten_plan_for_retry(tighter, target, int(target * 1.08), retry_index=1)
    assert tighter2.video_bitrate_kbps < tighter.video_bitrate_kbps


def test_recompute_plan_for_audio_increases_video_budget():
    info = _info(duration=20.0)
    target = compressor.mb_to_bytes(1.0)
    with_audio = compressor.build_plan(info, target_bytes=target, audio_mode="auto", caps=FULL_CAPS)
    no_audio = compressor.recompute_plan_for_audio(with_audio, "none", info, caps=FULL_CAPS)
    assert no_audio.has_audio is False
    assert no_audio.video_bitrate_kbps > with_audio.video_bitrate_kbps
