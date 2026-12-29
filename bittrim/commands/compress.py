"""``bittrim compress`` — scriptable video compression command.

Shares the exact same core engine and presentation helpers as the interactive
wizard, making BitTrim equally comfortable for non-coders and power users.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

import typer

from bittrim.commands._ui import (
    console,
    error_console,
    execute_with_progress,
    print_plan,
    print_result,
)
from bittrim.core import compressor
from bittrim.core.ffmpeg import (
    FFmpegError,
    detect_capabilities,
    ensure_dependencies,
    probe_video,
)
from bittrim.core.formatting import format_mb, human_size
from bittrim.core.paths import default_output_path, format_size_slug, sanitize_input_path
from bittrim.core.presets import (
    CODEC_SPECS,
    PRESETS,
    QUALITY_PROFILES,
    RESOLUTION_PRESETS,
    TUNE_OPTIONS,
)


def register(app: typer.Typer) -> None:
    """Attach ``compress`` to the root Typer app."""
    app.command("compress")(compress)


def compress(
    input_path: Path = typer.Argument(
        ...,
        exists=False,
        help="Path to the source video file.",
        metavar="INPUT",
    ),
    output: Optional[Path] = typer.Option(
        None,
        "--output",
        "-o",
        help="Output file path. Defaults to '<input>-bittrim-<target>.<ext>'.",
    ),
    target_mb: Optional[float] = typer.Option(
        None,
        "--target-mb",
        "-t",
        min=0.05,
        help="Target maximum output size in decimal MB (e.g. 1, 2, 3, 4, 5).",
    ),
    preset: str = typer.Option(
        "target",
        "--preset",
        "-p",
        help="Preset: target, email, hero-loop, social, or gif.",
    ),
    codec: Optional[str] = typer.Option(
        None,
        "--codec",
        "-c",
        help="Codec: h264, h265, vp9, av1, h264_hw, or h265_hw.",
    ),
    resolution: str = typer.Option(
        "auto",
        "--resolution",
        "-r",
        help="Output short-edge resolution: auto, 1080p, 720p, 480p, 360p, or original.",
    ),
    keep_resolution: bool = typer.Option(
        False,
        "--keep-resolution",
        help="Never downscale; keep the source resolution.",
    ),
    fps: str = typer.Option(
        "auto",
        "--fps",
        help="Output frame rate: auto, original, or a number (e.g. 30, 24, 15, 12).",
    ),
    audio: str = typer.Option(
        "auto",
        "--audio",
        help="Audio mode: auto, keep, mono, or none.",
    ),
    no_audio: bool = typer.Option(
        False,
        "--no-audio",
        help="Strip all audio (shortcut for --audio none).",
    ),
    quality: str = typer.Option(
        "balanced",
        "--quality",
        help="Encoding effort: fast, balanced, or max.",
    ),
    tune: str = typer.Option(
        "none",
        "--tune",
        help="H.264 content tune: none, film, animation, or screen.",
    ),
    denoise: bool = typer.Option(
        False,
        "--denoise",
        help="Apply light denoise (hqdn3d) for grainy footage.",
    ),
    vmaf: bool = typer.Option(
        False,
        "--vmaf",
        help="Compute VMAF quality score (0-100) after encoding.",
    ),
    max_attempts: int = typer.Option(
        compressor.DEFAULT_MAX_ATTEMPTS,
        "--max-attempts",
        min=1,
        max=6,
        help="Max encode attempts when auto-tightening to stay under target size.",
    ),
    force: bool = typer.Option(
        False,
        "--force",
        "-f",
        help="Overwrite the output file if it already exists.",
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Accept recommended defaults without interactive prompts.",
    ),
) -> None:
    """Compress a video to a strict target size or preset."""
    preset_key = preset.lower()
    if preset_key not in PRESETS:
        error_console.print(
            f"[bold red]Error:[/bold red] Unknown preset '{preset}'. "
            f"Choose from: {', '.join(PRESETS)}"
        )
        raise typer.Exit(code=1)

    res_lower = resolution.lower()
    if res_lower not in ("auto", "original") and res_lower not in RESOLUTION_PRESETS:
        valid = ", ".join(["auto", "original"] + list(RESOLUTION_PRESETS))
        error_console.print(
            f"[bold red]Error:[/bold red] Unknown resolution '{resolution}'. Choose from: {valid}"
        )
        raise typer.Exit(code=1)

    audio_mode = "none" if no_audio else audio.lower()
    if audio_mode not in ("auto", "keep", "mono", "none"):
        error_console.print(
            f"[bold red]Error:[/bold red] Unknown audio mode '{audio}'. "
            "Choose from: auto, keep, mono, none"
        )
        raise typer.Exit(code=1)

    quality_lower = quality.lower()
    if quality_lower not in QUALITY_PROFILES:
        error_console.print(
            f"[bold red]Error:[/bold red] Unknown quality '{quality}'. "
            f"Choose from: {', '.join(QUALITY_PROFILES)}"
        )
        raise typer.Exit(code=1)

    tune_lower = tune.lower()
    if tune_lower not in TUNE_OPTIONS:
        error_console.print(
            f"[bold red]Error:[/bold red] Unknown tune '{tune}'. "
            f"Choose from: {', '.join(TUNE_OPTIONS)}"
        )
        raise typer.Exit(code=1)

    codec_key = codec.lower() if codec else PRESETS[preset_key].default_codec
    if codec_key not in CODEC_SPECS:
        error_console.print(
            f"[bold red]Error:[/bold red] Unknown codec '{codec}'. "
            f"Choose from: {', '.join(CODEC_SPECS)}"
        )
        raise typer.Exit(code=1)

    try:
        _run(
            input_path=sanitize_input_path(str(input_path)),
            output=output,
            target_mb=target_mb,
            preset_key=preset_key,
            codec_key=codec_key,
            resolution=res_lower,
            keep_resolution=keep_resolution or res_lower == "original",
            fps_mode=fps.lower(),
            audio_mode=audio_mode,
            explicit_audio=no_audio or audio != "auto",
            quality=quality_lower,
            tune=tune_lower,
            denoise=denoise,
            vmaf=vmaf,
            max_attempts=max_attempts,
            force=force,
            yes=yes,
        )
    except FFmpegError as exc:
        error_console.print(f"[bold red]Error:[/bold red] {exc}")
        raise typer.Exit(code=1)
    except KeyboardInterrupt:  # pragma: no cover
        error_console.print("\n[yellow]Aborted by user.[/yellow]")
        raise typer.Exit(code=130)


def _run(
    *,
    input_path: Path,
    output: Optional[Path],
    target_mb: Optional[float],
    preset_key: str,
    codec_key: str,
    resolution: str,
    keep_resolution: bool,
    fps_mode: str,
    audio_mode: str,
    explicit_audio: bool,
    quality: str,
    tune: str,
    denoise: bool,
    vmaf: bool,
    max_attempts: int,
    force: bool,
    yes: bool,
) -> None:
    ensure_dependencies()
    caps = detect_capabilities()

    if not input_path.exists() or not input_path.is_file():
        raise FFmpegError(f"Input file not found: {input_path}")

    preset = PRESETS[preset_key]
    effective_target_mb = target_mb if target_mb is not None else preset.default_target_mb
    if preset.mode == "target" and effective_target_mb is None:
        effective_target_mb = compressor.DEFAULT_TARGET_MB
    target_bytes = (
        compressor.mb_to_bytes(effective_target_mb)
        if effective_target_mb is not None
        else None
    )

    if not explicit_audio and audio_mode == "auto":
        audio_mode = preset.default_audio_mode

    console.print(f"[cyan]Probing[/cyan] {input_path.name} …")
    info = probe_video(input_path)

    if target_bytes is not None and info.size_bytes <= target_bytes and not yes:
        console.print(
            f"[green]Note:[/green] {input_path.name} is already "
            f"{human_size(info.size_bytes)} (under {format_mb(target_bytes)})."
        )
        if not typer.confirm("Re-encode anyway?", default=False):
            return

    res_override = RESOLUTION_PRESETS.get(resolution) if resolution in RESOLUTION_PRESETS else None

    plan = compressor.build_plan(
        info,
        target_bytes=target_bytes,
        mode=preset.mode,
        codec_key=codec_key,
        audio_mode=audio_mode,
        resolution_override=res_override,
        keep_resolution=keep_resolution,
        fps_mode=fps_mode,
        max_fps=preset.default_max_fps,
        crf=preset.default_crf,
        quality_profile=quality,
        tune=tune,
        denoise=denoise,
        caps=caps,
    )

    if suffix_label := preset.suffix_label:
        slug = suffix_label
    elif effective_target_mb is not None:
        slug = format_size_slug(effective_target_mb)
    else:
        slug = None

    output_path = output or default_output_path(input_path, extension=plan.extension, suffix_label=slug)
    if output_path.suffix.lower() != plan.extension:
        output_path = output_path.with_suffix(plan.extension)
    if output_path.resolve() == input_path.resolve():
        raise FFmpegError("Output path must differ from the input path.")
    if output_path.exists() and not force:
        raise FFmpegError(
            f"Output already exists: {output_path} (use --force to overwrite)."
        )

    print_plan(info, plan)
    result = execute_with_progress(
        input_path=input_path,
        output_path=output_path,
        plan=plan,
        info=info,
        max_attempts=max_attempts,
        compute_vmaf_score=vmaf,
    )
    print_result(result)
