"""Interactive, beginner-friendly CLI wizard for BitTrim.

Launched automatically when a user runs ``bittrim`` with no arguments (or
``bittrim start``). Uses ``questionary`` arrow-key menus in interactive
terminals and gracefully falls back to numbered Typer prompts if unavailable.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, List, Optional, Sequence, Tuple

import typer

from bittrim.commands._ui import (
    console,
    error_console,
    execute_with_progress,
    print_banner,
    print_plan,
    print_result,
    print_video_info,
)
from bittrim.core import compressor
from bittrim.core.ffmpeg import (
    Capabilities,
    FFmpegError,
    VideoInfo,
    detect_capabilities,
    ensure_dependencies,
    probe_video,
)
from bittrim.core.formatting import format_mb, human_size
from bittrim.core.paths import default_output_path, format_size_slug, sanitize_input_path
from bittrim.core.presets import (
    CODEC_SPECS,
    PRESETS,
    RESOLUTION_PRESETS,
    SIZE_TARGETS_MB,
    available_codecs,
)

try:
    import questionary
    from questionary import Choice, Style

    _Q_STYLE = Style(
        [
            ("qmark", "fg:#00bcd4 bold"),
            ("question", "bold"),
            ("answer", "fg:#4caf50 bold"),
            ("pointer", "fg:#00bcd4 bold"),
            ("highlighted", "fg:#00bcd4 bold"),
            ("selected", "fg:#4caf50"),
            ("instruction", "fg:#888888"),
        ]
    )
except ImportError:  # pragma: no cover
    questionary = None  # type: ignore[assignment]
    Choice = None  # type: ignore[assignment]
    _Q_STYLE = None  # type: ignore[assignment]


def register(app: typer.Typer) -> None:
    """Register ``bittrim start`` as an explicit alias for the wizard."""
    app.command("start")(start)


def start() -> None:
    """Launch the friendly guided BitTrim wizard."""
    run_wizard()


def _use_questionary() -> bool:
    return questionary is not None and sys.stdin.isatty() and sys.stdout.isatty()


def _select(title: str, choices: Sequence[Tuple[str, Any]], default: Any = None) -> Any:
    """Prompt with arrow-key menu (questionary) or numbered fallback."""
    if _use_questionary():
        q_choices = [Choice(title=label, value=val) for label, val in choices]
        default_val = default if any(v == default for _, v in choices) else choices[0][1]
        answer = questionary.select(
            title,
            choices=q_choices,
            default=default_val,
            style=_Q_STYLE,
            use_indicator=True,
        ).ask()
        if answer is None:
            raise KeyboardInterrupt
        return answer

    console.print(f"\n[bold]{title}[/bold]")
    default_idx = 1
    for idx, (label, val) in enumerate(choices, 1):
        marker = " [cyan](default)[/cyan]" if val == default else ""
        if val == default:
            default_idx = idx
        console.print(f"  [bold]{idx}[/bold]) {label}{marker}")
    while True:
        raw = typer.prompt(f"Choose [1-{len(choices)}]", default=str(default_idx))
        try:
            picked = int(raw)
            if 1 <= picked <= len(choices):
                return choices[picked - 1][1]
        except ValueError:
            pass
        console.print(f"[red]Please enter a number from 1 to {len(choices)}.[/red]")


def _confirm(title: str, default: bool = True) -> bool:
    if _use_questionary():
        answer = questionary.confirm(title, default=default, style=_Q_STYLE).ask()
        if answer is None:
            raise KeyboardInterrupt
        return bool(answer)
    return typer.confirm(title, default=default)


def _prompt_text(title: str, default: str = "") -> str:
    if _use_questionary():
        answer = questionary.text(title, default=default, style=_Q_STYLE).ask()
        if answer is None:
            raise KeyboardInterrupt
        return str(answer)
    return str(typer.prompt(title, default=default))


def run_wizard() -> None:
    """Main interactive loop guiding a non-coder from file path to output."""
    try:
        ensure_dependencies()
    except FFmpegError as exc:
        error_console.print(f"[bold red]Error:[/bold red] {exc}")
        raise typer.Exit(code=1)

    caps = detect_capabilities()
    console.print()
    print_banner()
    console.print(
        "[dim]Tip: You can drag and drop a video file directly from Finder/Explorer into this window.[/dim]\n"
    )

    try:
        while True:
            _run_single_session(caps)
            console.print()
            if not _confirm("Compress another video?", default=False):
                console.print("[cyan]Goodbye![/cyan]")
                break
            console.print()
    except KeyboardInterrupt:  # pragma: no cover
        error_console.print("\n[yellow]Aborted by user.[/yellow]")
        raise typer.Exit(code=130)


def _ask_video_path() -> tuple[Path, VideoInfo]:
    while True:
        raw = _prompt_text("Drag & drop your video file here (or type its path):")
        path = sanitize_input_path(raw)
        if not str(path):
            console.print("[yellow]Please enter a video file path.[/yellow]")
            continue
        if not path.exists() or not path.is_file():
            console.print(f"[red]File not found:[/red] {path}\n[dim]Try dragging the file into Terminal again.[/dim]")
            continue
        try:
            console.print(f"[cyan]Inspecting[/cyan] {path.name} …")
            info = probe_video(path)
            return path, info
        except FFmpegError as exc:
            console.print(f"[red]{exc}[/red]\n[dim]Please pick a valid video file.[/dim]")


def _ask_goal_and_target(info: VideoInfo) -> tuple[str, Optional[float], Optional[str]]:
    """Return ``(preset_key, target_mb, suffix_label)``."""
    choices: List[Tuple[str, tuple[str, Optional[float]]]] = []
    for size in SIZE_TARGETS_MB:
        label = f"Under {size:g} MB"
        if size == 1.0:
            label += "  (web default)"
        choices.append((label, ("target", size)))

    choices.extend(
        [
            ("Custom file size (enter any MB)…", ("custom", None)),
            ("Email Attachment  (≤ 20 MB · Gmail / Outlook safe)", ("email", 20.0)),
            ("Hero / Background Web Loop  (silent, 30 fps cap)", ("hero-loop", None)),
            ("Social Media / Mobile  (quality-targeted 1080p)", ("social", None)),
            ("Animated GIF  (PRs, READMEs, Slack · best ≤ 15s)", ("gif", None)),
        ]
    )

    picked_key, picked_mb = _select(
        "What do you want to create?", choices, default=("target", 1.0)
    )

    if picked_key == "custom":
        target_mb = _ask_custom_mb()
        return ("target", target_mb, format_size_slug(target_mb))

    if picked_key == "hero-loop":
        loop_mb = _select(
            "Target size for Hero / Background Loop:",
            [
                ("Under 2 MB", 2.0),
                ("Under 3 MB (recommended)", 3.0),
                ("Under 4 MB", 4.0),
                ("Under 5 MB", 5.0),
            ],
            default=3.0,
        )
        return ("hero-loop", loop_mb, f"loop-{format_size_slug(loop_mb)}")

    if picked_key == "target":
        return ("target", picked_mb, format_size_slug(picked_mb or 1.0))

    preset = PRESETS[picked_key]
    return (picked_key, picked_mb, preset.suffix_label)


def _ask_custom_mb() -> float:
    while True:
        raw = _prompt_text("Enter target maximum size in MB (e.g. 2.5, 8, 15):")
        try:
            value = float(raw.strip())
            if value >= 0.05:
                return value
        except ValueError:
            pass
        console.print("[red]Please enter a number of 0.05 MB or greater.[/red]")


def _ask_codec(preset_key: str, caps: Capabilities) -> str:
    preset = PRESETS[preset_key]
    if preset.mode == "gif":
        return "h264"

    codecs = available_codecs(caps)
    choices: List[Tuple[str, str]] = []
    for spec in codecs:
        tag = "  (recommended)" if spec.key == preset.default_codec else ""
        choices.append((f"{spec.label} — {spec.description}{tag}", spec.key))

    default_key = preset.default_codec
    if not any(val == default_key for _, val in choices):
        default_key = choices[0][1]

    return _select("Choose output format / codec:", choices, default=default_key)


def _ask_audio(
    info: VideoInfo,
    preset_key: str,
    target_bytes: Optional[int],
    codec_key: str,
    caps: Capabilities,
) -> str:
    preset = PRESETS[preset_key]
    if not info.has_audio or preset.mode == "gif":
        return "none"
    if preset_key == "hero-loop":
        return "none"

    if target_bytes is not None:
        keep_plan = compressor.build_plan(
            info, target_bytes=target_bytes, codec_key=codec_key, audio_mode="auto", caps=caps
        )
        no_audio_plan = compressor.build_plan(
            info, target_bytes=target_bytes, codec_key=codec_key, audio_mode="none", caps=caps
        )
        bonus = max(0, no_audio_plan.video_bitrate_kbps - keep_plan.video_bitrate_kbps)
        bonus_txt = f"  (+{bonus} kbps for sharper video)" if bonus > 0 else ""
        mono_plan = compressor.build_plan(
            info, target_bytes=target_bytes, codec_key=codec_key, audio_mode="mono", caps=caps
        )
        mono_bonus = max(0, mono_plan.video_bitrate_kbps - keep_plan.video_bitrate_kbps)
        mono_txt = f"  (+{mono_bonus} kbps)" if mono_bonus > 0 else ""
    else:
        bonus_txt = ""
        mono_txt = ""

    return _select(
        "Audio track:",
        [
            ("Keep audio (smart bitrate)", "auto"),
            (f"Mono audio (clear speech, smaller){mono_txt}", "mono"),
            (f"Remove audio{bonus_txt}", "none"),
        ],
        default=preset.default_audio_mode,
    )


def _ask_resolution(info: VideoInfo, plan: compressor.CompressionPlan) -> tuple[Optional[int], bool]:
    """Return ``(resolution_override, keep_resolution)``."""
    if plan.mode == "gif":
        edge = _select(
            "GIF size (short edge):",
            [
                ("480p (recommended — balanced)", 480),
                ("360p (smaller file)", 360),
                ("720p (crisp, larger file)", 720),
                (f"Original ({info.display_width}×{info.display_height})", None),
            ],
            default=480 if info.short_edge > 480 else None,
        )
        return (edge, edge is None)

    if not plan.scaled:
        return (None, False)

    out_w, out_h = plan.estimated_output_dimensions
    choices: List[Tuple[str, Optional[int]]] = []
    for label, edge in RESOLUTION_PRESETS.items():
        if edge < info.short_edge:
            marker = "  (recommended)" if edge == plan.target_short_edge else ""
            extra = f" (~{out_w}×{out_h})" if edge == plan.target_short_edge else ""
            choices.append((f"{label}{extra}{marker}", edge))
    choices.append((f"Keep original ({info.display_width}×{info.display_height})", None))

    picked = _select(
        f"Recommended resolution for this budget is {plan.target_short_edge}p. Which do you prefer?",
        choices,
        default=plan.target_short_edge,
    )
    return (picked, picked is None)


def _ask_advanced_tweaks(codec_key: str, preset_mode: str, caps: Capabilities) -> tuple[str, str, bool, bool]:
    """Return ``(quality_profile, tune, denoise, compute_vmaf)``."""
    want_custom = _select(
        "Quality settings:",
        [
            ("Recommended (balanced speed & quality)", False),
            ("Customize quality tweaks (slower/sharper, tune, denoise, VMAF)…", True),
        ],
        default=False,
    )
    if not want_custom:
        return ("balanced", "none", False, False)

    quality_profile = _select(
        "Encoding speed vs. quality:",
        [
            ("Balanced (default — slow preset)", "balanced"),
            ("Maximum quality (slower encode, sharpest result)", "max"),
            ("Fast (quicker encode, slightly larger/softer)", "fast"),
        ],
        default="balanced",
    )

    tune = "none"
    if preset_mode != "gif" and codec_key == "h264":
        tune = _select(
            "Content type (optimizes H.264 quality):",
            [
                ("General / mixed", "none"),
                ("Live-action / camera footage (film)", "film"),
                ("Screen recording / UI / text", "screen"),
                ("Animation / cartoon / motion graphics", "animation"),
            ],
            default="none",
        )

    denoise = False
    if caps.has_filter("hqdn3d"):
        denoise = _confirm(
            "Apply light denoise? (helps grainy phone/webcam videos look cleaner)",
            default=False,
        )

    compute_vmaf = False
    if preset_mode != "gif" and caps.has_vmaf:
        compute_vmaf = _confirm(
            "Compute VMAF quality score after encoding? (adds a few seconds)",
            default=False,
        )

    return (quality_profile, tune, denoise, compute_vmaf)


def _run_single_session(caps: Capabilities) -> None:
    input_path, info = _ask_video_path()
    console.print()
    print_video_info(input_path.name, info)
    console.print()

    while True:
        preset_key, target_mb, suffix_label = _ask_goal_and_target(info)
        target_bytes = compressor.mb_to_bytes(target_mb) if target_mb is not None else None
        if target_bytes is not None and info.size_bytes <= target_bytes:
            action = _select(
                f"This video is already {human_size(info.size_bytes)} (under {format_mb(target_bytes)}). What would you like to do?",
                [
                    ("Pick a smaller size or different preset", "repick"),
                    ("Re-encode anyway", "continue"),
                    ("Skip this video", "skip"),
                ],
                default="repick",
            )
            if action == "repick":
                continue
            if action == "skip":
                return
        break

    preset = PRESETS[preset_key]
    codec_key = _ask_codec(preset_key, caps)
    audio_mode = _ask_audio(info, preset_key, target_bytes, codec_key, caps)
    quality_profile, tune, denoise, compute_vmaf = _ask_advanced_tweaks(codec_key, preset.mode, caps)

    plan = compressor.build_plan(
        info,
        target_bytes=target_bytes,
        mode=preset.mode,
        codec_key=codec_key,
        audio_mode=audio_mode,
        max_fps=preset.default_max_fps,
        crf=preset.default_crf,
        quality_profile=quality_profile,
        tune=tune,
        denoise=denoise,
        caps=caps,
    )

    res_override, keep_res = _ask_resolution(info, plan)
    if res_override is not None or keep_res:
        plan = compressor.build_plan(
            info,
            target_bytes=target_bytes,
            mode=preset.mode,
            codec_key=codec_key,
            audio_mode=audio_mode,
            resolution_override=res_override,
            keep_resolution=keep_res,
            max_fps=preset.default_max_fps,
            crf=preset.default_crf,
            quality_profile=quality_profile,
            tune=tune,
            denoise=denoise,
            caps=caps,
        )

    out_default = default_output_path(input_path, extension=plan.extension, suffix_label=suffix_label)
    custom_out = _prompt_text("Save output as:", default=str(out_default))
    output_path = sanitize_input_path(custom_out)
    if not str(output_path):
        output_path = out_default
    if output_path.suffix.lower() != plan.extension:
        output_path = output_path.with_suffix(plan.extension)
    if output_path.resolve() == input_path.resolve():
        output_path = default_output_path(input_path, extension=plan.extension, suffix_label="out")
        console.print(f"[yellow]Output must differ from input; using {output_path.name}[/yellow]")

    if output_path.exists():
        if not _confirm(f"{output_path.name} already exists. Overwrite?", default=False):
            console.print("[yellow]Cancelled.[/yellow]")
            return

    console.print()
    print_plan(info, plan)
    if not _confirm("Start compressing?", default=True):
        console.print("[yellow]Cancelled.[/yellow]")
        return

    console.print()
    result = execute_with_progress(
        input_path=input_path,
        output_path=output_path,
        plan=plan,
        info=info,
        compute_vmaf_score=compute_vmaf,
    )
    console.print()
    print_result(result)
