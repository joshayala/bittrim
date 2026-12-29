"""Shared Rich presentation and progress-bar helpers for BitTrim commands."""

from __future__ import annotations

from typing import Optional

from rich.console import Console
from rich.panel import Panel
from rich.progress import (
    BarColumn,
    Progress,
    SpinnerColumn,
    TaskProgressColumn,
    TextColumn,
    TimeElapsedColumn,
)
from rich.table import Table

from bittrim.core import compressor
from bittrim.core.ffmpeg import VideoInfo
from bittrim.core.formatting import format_duration, format_mb, human_size, reduction_percent
from bittrim.core.presets import CODEC_SPECS

console = Console()
error_console = Console(stderr=True)


def print_banner() -> None:
    console.print(
        Panel(
            "[bold cyan]BitTrim[/bold cyan]\n"
            "[dim]Shrink any video to the exact size you need.[/dim]",
            border_style="cyan",
            expand=False,
            padding=(0, 3),
        )
    )


def print_video_info(name: str, info: VideoInfo) -> None:
    orient = "Portrait" if info.is_portrait else "Landscape"
    res = f"{info.display_width}×{info.display_height} ({orient})"
    fps_str = f"{info.fps:g} fps"
    audio_str = (
        f"Yes ({info.audio_codec or 'audio'}, {info.audio_channels or '?'}ch)"
        if info.has_audio
        else "None"
    )
    codec_str = info.video_codec.upper()
    if info.is_hdr:
        codec_str += " · [yellow]HDR[/yellow]"
    elif info.is_10bit:
        codec_str += " · 10-bit"

    table = Table.grid(padding=(0, 2))
    table.add_column(justify="right", style="dim")
    table.add_column()
    table.add_row("File", f"[bold]{name}[/bold]")
    table.add_row("Current size", f"[bold]{human_size(info.size_bytes)}[/bold]")
    table.add_row("Duration", format_duration(info.duration))
    table.add_row("Resolution", res)
    table.add_row("Frame rate", fps_str)
    table.add_row("Codec", codec_str)
    table.add_row("Audio", audio_str)
    console.print(Panel(table, title="Video details", border_style="blue", expand=False))


def print_plan(info: VideoInfo, plan: compressor.CompressionPlan) -> None:
    out_w, out_h = plan.estimated_output_dimensions
    if plan.scaled:
        res = f"{info.display_width}×{info.display_height} → {out_w}×{out_h}"
    else:
        res = f"{info.display_width}×{info.display_height} (original)"

    if plan.fps_capped and plan.target_fps is not None:
        fps_str = f"{info.fps:g} → {plan.target_fps} fps"
    else:
        fps_str = f"{info.fps:g} fps (original)"

    if plan.mode == "gif":
        codec_str = "Animated GIF (2-step palette)"
        video_row = ("Quality", f"Lanczos scaling, {fps_str}")
        target_row = (
            ("Target size", f"≤ {format_mb(plan.target_bytes)}")
            if plan.target_bytes
            else ("Target size", "Best quality GIF")
        )
    else:
        spec = CODEC_SPECS.get(plan.codec_key)
        codec_str = spec.label if spec else plan.video_encoder
        if plan.mode == "crf":
            video_row = ("Quality", f"CRF {plan.crf} ({plan.quality_profile})")
            target_row = ("Target size", "Quality-based (no hard cap)")
        else:
            video_row = (
                "Video bitrate",
                f"{plan.video_bitrate_kbps} kbps ({plan.quality_profile})",
            )
            target_row = ("Target size", f"≤ {format_mb(plan.target_bytes or 0)}")

    if plan.has_audio and plan.audio_bitrate_kbps > 0:
        ch = "mono" if plan.audio_channels == 1 else "stereo"
        audio_str = f"{plan.audio_bitrate_kbps} kbps {plan.audio_encoder} ({ch})"
    else:
        audio_str = "None (removed)"

    table = Table.grid(padding=(0, 2))
    table.add_column(justify="right", style="dim")
    table.add_column()
    table.add_row("Codec", codec_str)
    table.add_row("Resolution", res)
    table.add_row("Frame rate", fps_str)
    table.add_row(*video_row)
    table.add_row("Audio", audio_str)
    if plan.denoise:
        table.add_row("Denoise", "Light (hqdn3d)")
    if plan.tune and plan.tune != "none" and plan.codec_key == "h264":
        table.add_row("Tune", plan.tune)
    if plan.preserve_10bit:
        table.add_row("Color", "10-bit / HDR preserved")
    table.add_row(*target_row)

    console.print(Panel(table, title="Compression plan", border_style="cyan", expand=False))

    for warning in plan.warnings:
        console.print(f"[yellow]Note:[/yellow] {warning}")


def execute_with_progress(
    input_path,
    output_path,
    plan: compressor.CompressionPlan,
    info: VideoInfo,
    *,
    max_attempts: int = compressor.DEFAULT_MAX_ATTEMPTS,
    compute_vmaf_score: bool = False,
) -> compressor.CompressionResult:
    """Run ``compress_to_target`` with a clean Rich progress bar."""
    progress = Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TaskProgressColumn(),
        TimeElapsedColumn(),
        console=console,
    )

    state: dict = {
        "pass1": None,
        "pass2": None,
        "p2_started": False,
        "vmaf": None,
    }

    with progress:
        def on_attempt(
            attempt: int,
            total_attempts: int,
            cur_plan: compressor.CompressionPlan,
            prev_size: Optional[int],
        ) -> None:
            if attempt > 1 and prev_size is not None and cur_plan.target_bytes is not None:
                progress.console.print(
                    f"[yellow]Attempt {attempt}/{total_attempts}:[/yellow] "
                    f"previous try was {format_mb(prev_size)} "
                    f"(over {format_mb(cur_plan.target_bytes)}) — tightening bitrate automatically…"
                )
            label_prefix = f"[dim]Try {attempt}[/dim] · " if attempt > 1 else ""
            state["p2_started"] = False
            if cur_plan.mode == "gif":
                p1_label = f"{label_prefix}Pass 1/2 · palette  "
                p2_label = f"{label_prefix}Pass 2/2 · encoding "
                state["pass1"] = progress.add_task(p1_label, total=cur_plan.duration)
                state["pass2"] = progress.add_task(p2_label, total=cur_plan.duration, start=False)
            elif cur_plan.two_pass and not cur_plan.is_hardware and cur_plan.mode == "target":
                p1_label = f"{label_prefix}Pass 1/2 · analyzing"
                p2_label = f"{label_prefix}Pass 2/2 · encoding "
                state["pass1"] = progress.add_task(p1_label, total=cur_plan.duration)
                state["pass2"] = progress.add_task(p2_label, total=cur_plan.duration, start=False)
            else:
                state["pass1"] = None
                state["pass2"] = progress.add_task(
                    f"{label_prefix}Encoding video    ", total=cur_plan.duration
                )
                state["p2_started"] = True

        def on_pass1(seconds: float) -> None:
            task_id = state["pass1"]
            if task_id is not None:
                progress.update(task_id, completed=min(seconds, info.duration))

        def on_pass2(seconds: float) -> None:
            p1_id = state["pass1"]
            p2_id = state["pass2"]
            if p1_id is not None:
                progress.update(p1_id, completed=info.duration)
            if p2_id is not None:
                if not state["p2_started"]:
                    progress.start_task(p2_id)
                    state["p2_started"] = True
                progress.update(p2_id, completed=min(seconds, info.duration))

        def on_vmaf(seconds: float) -> None:
            if state["vmaf"] is None:
                state["vmaf"] = progress.add_task(
                    "Checking VMAF quality", total=info.duration
                )
            progress.update(state["vmaf"], completed=min(seconds, info.duration))

        result = compressor.compress_to_target(
            input_path=input_path,
            output_path=output_path,
            plan=plan,
            info=info,
            max_attempts=max_attempts,
            compute_vmaf_score=compute_vmaf_score,
            on_attempt=on_attempt,
            on_pass1_progress=on_pass1,
            on_pass2_progress=on_pass2,
            on_vmaf_progress=on_vmaf,
        )

        if state["pass1"] is not None:
            progress.update(state["pass1"], completed=info.duration)
        if state["pass2"] is not None:
            progress.update(state["pass2"], completed=info.duration)
        if state["vmaf"] is not None:
            progress.update(state["vmaf"], completed=info.duration)

    return result


def print_result(result: compressor.CompressionResult) -> None:
    pct = reduction_percent(result.original_bytes, result.compressed_bytes)
    pct_label = (
        f"[green]({pct:.1f}% smaller)[/green]"
        if pct >= 0
        else f"[yellow]({abs(pct):.1f}% larger)[/yellow]"
    )

    lines = [
        f"Original:   [bold]{human_size(result.original_bytes)}[/bold]",
        f"Compressed: [bold]{human_size(result.compressed_bytes)}[/bold]  {pct_label}",
    ]
    if result.target_bytes is not None:
        status = (
            f"[green]✔ Under {format_mb(result.target_bytes)}[/green]"
            if result.within_target
            else f"[yellow]Over {format_mb(result.target_bytes)}[/yellow]"
        )
        lines.append(f"Target:     {status}")
    if result.attempts > 1:
        lines.append(f"Attempts:   {result.attempts} (auto-tightened to hit target)")
    if result.vmaf_score is not None:
        lines.append(f"VMAF score: [bold]{result.vmaf_score:.1f} / 100[/bold]")
    lines.append(f"Output:     [bold]{result.output_path}[/bold]")

    style = "green" if result.within_target else "yellow"
    title = "✔ Done" if result.within_target else "⚠ Done (over target)"
    console.print(Panel("\n".join(lines), title=title, border_style=style, expand=False))

    if not result.within_target and result.target_bytes is not None:
        console.print(
            f"[yellow]Tip:[/yellow] This clip could not fit under "
            f"{format_mb(result.target_bytes)} even after {result.attempts} attempts. "
            "Try removing audio, picking a larger size target, switching to H.265/VP9/AV1, "
            "or trimming the clip shorter."
        )
