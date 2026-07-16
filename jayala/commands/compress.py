"""``jayala compress`` — compress a video to a target size for the web.

This module only handles CLI concerns (argument parsing, terminal UX and error
presentation). The heavy lifting lives in ``jayala.core``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

import typer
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

from jayala.core import compressor
from jayala.core.ffmpeg import (
    FFmpegError,
    ensure_dependencies,
    probe_video,
)
from jayala.core.formatting import human_size, reduction_percent

console = Console()
error_console = Console(stderr=True)

# Default target: 1 MB expressed in bits, per the spec.
DEFAULT_TARGET_MB = 1.0

# Standard resolution presets available to the user.
RESOLUTION_PRESETS = {
    "1080p": 1080,
    "720p": 720,
    "480p": 480,
    "360p": 360,
}


def register(app: typer.Typer) -> None:
    """Attach this command to the root Typer app (extensibility seam)."""
    app.command("compress")(compress)


def compress(
    input_path: Path = typer.Argument(
        ...,
        exists=False,  # validated manually for a friendlier error message
        help="Path to the source video file.",
        metavar="INPUT",
    ),
    output: Optional[Path] = typer.Option(
        None,
        "--output",
        "-o",
        help="Output file path. Defaults to '<input>-compressed.mp4'.",
    ),
    target_mb: float = typer.Option(
        DEFAULT_TARGET_MB,
        "--target-mb",
        "-t",
        min=0.05,
        help="Target maximum output size in megabytes.",
    ),
    resolution: str = typer.Option(
        "auto",
        "--resolution",
        "-r",
        help="Output resolution: auto, 1080p, 720p, 480p, or 360p.",
    ),
    keep_resolution: bool = typer.Option(
        False,
        "--keep-resolution",
        help="Never downscale; keep the source resolution regardless of bitrate.",
    ),
    no_audio: bool = typer.Option(
        False,
        "--no-audio",
        help="Strip all audio from the output.",
    ),
    force: bool = typer.Option(
        False,
        "--force",
        "-f",
        help="Overwrite the output file if it already exists.",
    ),
) -> None:
    """Compress a video to a target size (default 1 MB) using two-pass H.264."""
    # Validate resolution choice early.
    res_lower = resolution.lower()
    if res_lower != "auto" and res_lower not in RESOLUTION_PRESETS:
        valid = ", ".join(["auto"] + list(RESOLUTION_PRESETS))
        error_console.print(
            f"[bold red]Error:[/bold red] Unknown resolution '{resolution}'. "
            f"Choose from: {valid}"
        )
        raise typer.Exit(code=1)

    try:
        _run(input_path, output, target_mb, res_lower, keep_resolution, no_audio, force)
    except FFmpegError as exc:
        error_console.print(f"[bold red]Error:[/bold red] {exc}")
        raise typer.Exit(code=1)
    except KeyboardInterrupt:  # pragma: no cover
        error_console.print("\n[yellow]Aborted by user.[/yellow]")
        raise typer.Exit(code=130)


def _run(
    input_path: Path,
    output: Optional[Path],
    target_mb: float,
    resolution: str,
    keep_resolution: bool,
    no_audio: bool,
    force: bool,
) -> None:
    # 1. Dependency + input validation ------------------------------------
    ensure_dependencies()

    if not input_path.exists() or not input_path.is_file():
        raise FFmpegError(f"Input file not found: {input_path}")

    output_path = output or input_path.with_name(f"{input_path.stem}-compressed.mp4")
    if output_path.suffix.lower() != ".mp4":
        output_path = output_path.with_suffix(".mp4")
    if output_path.resolve() == input_path.resolve():
        raise FFmpegError("Output path must differ from the input path.")
    if output_path.exists() and not force:
        raise FFmpegError(
            f"Output already exists: {output_path} (use --force to overwrite)."
        )

    # 2. Probe + plan ------------------------------------------------------
    console.print(f"[cyan]Probing[/cyan] {input_path.name} …")
    info = probe_video(input_path)

    target_bits = int(target_mb * 8_000_000)
    plan = compressor.build_plan(info, target_bits=target_bits)

    if keep_resolution:
        plan.target_height = None
    elif resolution != "auto":
        # User explicitly chose a resolution preset.
        chosen_height = RESOLUTION_PRESETS[resolution]
        if chosen_height >= info.height:
            plan.target_height = None  # never upscale
        else:
            plan.target_height = chosen_height
    elif plan.scaled:
        # Auto mode detected a downscale — offer interactive resolution picker.
        plan = _ask_resolution(info, plan)

    # Audio selection: --no-audio strips unconditionally; otherwise prompt.
    if no_audio:
        plan = compressor.strip_audio(plan)
    elif plan.has_audio:
        plan = _ask_audio(plan)

    _print_plan(info, plan, target_mb)

    # 3. Two-pass encode with live progress -------------------------------
    progress = Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TaskProgressColumn(),
        TimeElapsedColumn(),
        console=console,
    )
    with progress:
        pass1 = progress.add_task("Pass 1/2 · analyzing", total=info.duration)
        pass2 = progress.add_task("Pass 2/2 · encoding ", total=info.duration, start=False)

        def on_pass1(seconds: float) -> None:
            progress.update(pass1, completed=seconds)

        def on_pass2(seconds: float) -> None:
            if not progress.tasks[1].started:
                progress.start_task(pass2)
            progress.update(pass2, completed=seconds)

        compressor.compress(
            input_path=input_path,
            output_path=output_path,
            plan=plan,
            on_pass1_progress=on_pass1,
            on_pass2_progress=on_pass2,
        )
        progress.update(pass1, completed=info.duration)
        progress.update(pass2, completed=info.duration)

    # 4. Results -----------------------------------------------------------
    _print_result(input_path, output_path, info.size_bytes, target_mb)


def _ask_resolution(info, plan) -> "compressor.CompressionPlan":
    """Prompt the user to pick from standard resolutions or keep the original."""
    # Build the list of viable resolutions (only those smaller than source).
    options: list[tuple[str, int | None]] = []
    for label, height in RESOLUTION_PRESETS.items():
        if height < info.height:
            options.append((label, height))
    # Always offer keeping the original.
    options.append((f"original ({info.width}×{info.height})", None))

    # Mark the auto-recommended option.
    recommended_label = None
    for label, height in options:
        if height == plan.target_height:
            recommended_label = label
            break

    console.print()
    console.print(
        Panel(
            f"[bold yellow]Resolution change detected[/bold yellow]\n\n"
            f"  Source:      [bold]{info.width}×{info.height}[/bold]\n"
            f"  Recommended: [bold]auto×{plan.target_height}[/bold]  "
            f"[dim](to fit the {plan.video_bitrate_kbps} kbps budget)[/dim]\n\n"
            f"A higher resolution at this bitrate may produce a blockier result.",
            title="↕ Resolution",
            border_style="yellow",
            expand=False,
        )
    )

    # Display numbered menu.
    console.print()
    for idx, (label, _height) in enumerate(options, 1):
        marker = " [cyan](recommended)[/cyan]" if label == recommended_label else ""
        console.print(f"  [bold]{idx}[/bold]) {label}{marker}")
    console.print()

    # Default to the recommended (auto-selected) option.
    default_idx = next(
        (i for i, (l, _) in enumerate(options, 1) if l == recommended_label),
        1,
    )

    while True:
        raw = typer.prompt(
            f"Pick a resolution [1-{len(options)}]",
            default=str(default_idx),
        )
        try:
            choice = int(raw)
            if 1 <= choice <= len(options):
                break
        except ValueError:
            pass
        console.print(f"[red]Please enter a number between 1 and {len(options)}.[/red]")

    chosen_label, chosen_height = options[choice - 1]
    plan.target_height = chosen_height

    if chosen_height is None:
        console.print(f"[green]→ Keeping original resolution ({info.width}×{info.height}).[/green]\n")
    else:
        console.print(f"[green]→ Output resolution: {chosen_label}.[/green]\n")

    return plan


def _ask_audio(plan: "compressor.CompressionPlan") -> "compressor.CompressionPlan":
    """Prompt the user to keep or strip audio from the output."""
    console.print()
    console.print(
        Panel(
            "[bold yellow]Audio track detected[/bold yellow]\n\n"
            f"  Audio:  [bold]{plan.audio_bitrate_kbps} kbps AAC[/bold]\n\n"
            "Removing audio frees its bitrate budget for higher video quality.",
            title="♫ Audio",
            border_style="yellow",
            expand=False,
        )
    )

    console.print()
    console.print("  [bold]1[/bold]) Keep audio [cyan](recommended)[/cyan]")
    console.print("  [bold]2[/bold]) Remove audio")
    console.print()

    while True:
        raw = typer.prompt("Keep audio? [1-2]", default="1")
        try:
            choice = int(raw)
            if choice in (1, 2):
                break
        except ValueError:
            pass
        console.print("[red]Please enter 1 or 2.[/red]")

    if choice == 2:
        plan = compressor.strip_audio(plan)
        console.print("[green]→ Audio removed.[/green]\n")
    else:
        console.print("[green]→ Keeping audio.[/green]\n")

    return plan


def _print_plan(info, plan, target_mb: float) -> None:
    res = (
        f"{info.width}×{info.height}"
        if not plan.scaled
        else f"{info.width}×{info.height} → auto×{plan.target_height}"
    )
    audio = f"{plan.audio_bitrate_kbps} kbps AAC" if plan.has_audio else "none"
    table = Table.grid(padding=(0, 2))
    table.add_column(justify="right", style="dim")
    table.add_column()
    table.add_row("Duration", f"{info.duration:.1f}s")
    table.add_row("Resolution", res)
    table.add_row("Video bitrate", f"{plan.video_bitrate_kbps} kbps (H.264)")
    table.add_row("Audio", audio)
    table.add_row("Target size", f"≤ {target_mb:g} MB")
    console.print(Panel(table, title="Compression plan", border_style="cyan", expand=False))


def _print_result(
    input_path: Path, output_path: Path, original_bytes: int, target_mb: float
) -> None:
    compressed_bytes = output_path.stat().st_size
    pct = reduction_percent(original_bytes, compressed_bytes)
    within = compressed_bytes <= target_mb * 1_000_000

    summary = (
        f"Original:   [bold]{human_size(original_bytes)}[/bold]\n"
        f"Compressed: [bold]{human_size(compressed_bytes)}[/bold]  "
        f"[green]({pct:.1f}% reduction)[/green]\n"
        f"Output:     {output_path}"
    )
    style = "green" if within else "yellow"
    title = "✔ Done" if within else "⚠ Done (over target)"
    console.print(Panel(summary, title=title, border_style=style, expand=False))

    if not within:
        console.print(
            f"[yellow]Note:[/yellow] result exceeds {target_mb:g} MB. "
            "Try a longer allowed size, or the source may be very short/high-motion."
        )
