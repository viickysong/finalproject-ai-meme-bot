"""Assemble vertical short-form video with ffmpeg (cuts + slight zoom)."""

from __future__ import annotations

import logging
import shutil
import subprocess
from pathlib import Path

from PIL import Image

logger = logging.getLogger(__name__)


def _ffmpeg_executable() -> str | None:
    path = shutil.which("ffmpeg")
    if path:
        return path
    try:
        import imageio_ffmpeg  # type: ignore

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def ffmpeg_available() -> bool:
    return _ffmpeg_executable() is not None


def gif_first_frame_to_png(src: Path, dest: Path) -> None:
    ffmpeg = _ffmpeg_executable()
    if not ffmpeg:
        raise RuntimeError("ffmpeg not found in PATH and imageio-ffmpeg is unavailable")
    dest.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            ffmpeg,
            "-y",
            "-i",
            str(src),
            "-vframes",
            "1",
            str(dest),
        ],
        check=True,
        capture_output=True,
    )


def build_vertical_meme_video(
    image_paths: list[Path],
    out_path: Path,
    *,
    total_duration: float = 12.0,
    segment_durations: list[float] | None = None,
    size: tuple[int, int] = (1080, 1920),
) -> None:
    """Low-motion vertical video: one subtle zoom segment per image."""
    if not image_paths:
        raise ValueError("No frames")
    ffmpeg = _ffmpeg_executable()
    if not ffmpeg:
        raise RuntimeError("ffmpeg not found in PATH and imageio-ffmpeg is unavailable")

    w, h = size
    fps = 24
    n = len(image_paths)
    if segment_durations and len(segment_durations) == n:
        # Keep storyboard timing but enforce sane minimum per segment.
        durations = [max(0.25, float(d)) for d in segment_durations]
    else:
        seg_dur = total_duration / n
        durations = [seg_dur] * n

    out_path.parent.mkdir(parents=True, exist_ok=True)
    seg_files: list[Path] = []
    work = out_path.parent

    for i, (img, seg_dur) in enumerate(zip(image_paths, durations)):
        segf = work / f"_seg_{i:02d}.mp4"
        zoom = "min(zoom+0.0010,1.06)"
        frames = max(2, int(round(seg_dur * fps)))
        vf = (
            f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,"
            f"zoompan=z='{zoom}':d={frames}:"
            f"x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s={w}x{h}:fps={fps}"
        )
        cmd = [
            ffmpeg,
            "-y",
            "-loop",
            "1",
            "-i",
            str(img),
            "-vf",
            vf,
            "-t",
            str(seg_dur),
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(segf),
        ]
        logger.info("Running ffmpeg segment: %s", " ".join(cmd))
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr or proc.stdout or "ffmpeg segment failed")
        seg_files.append(segf)

    concat_list = work / "_concat.txt"
    lines = [f"file '{p.resolve()}'" for p in seg_files]
    concat_list.write_text("\n".join(lines), encoding="utf-8")
    proc = subprocess.run(
        [
            ffmpeg,
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_list),
            "-c",
            "copy",
            str(out_path),
        ],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr or proc.stdout or "ffmpeg concat failed")


def build_interaction_meme_video(
    image_a: Path,
    image_b: Path,
    out_path: Path,
    *,
    total_duration: float = 12.0,
    size: tuple[int, int] = (1080, 1920),
) -> None:
    """
    Two-subject interaction scene in one vertical frame.

    Unlike slideshow output, both inputs stay on screen together and move with
    opposing offsets so it feels like a shared interaction shot.
    """
    ffmpeg = _ffmpeg_executable()
    if not ffmpeg:
        raise RuntimeError("ffmpeg not found in PATH and imageio-ffmpeg is unavailable")

    w, h = size
    fps = 24
    duration = max(2.0, float(total_duration))
    out_path.parent.mkdir(parents=True, exist_ok=True)

    # Left/right panels with mirrored motion to mimic interaction dynamics.
    filter_graph = (
        f"[0:v]scale=500:980:force_original_aspect_ratio=decrease,"
        f"pad=500:980:(ow-iw)/2:(oh-ih)/2,format=rgba[left];"
        f"[1:v]scale=500:980:force_original_aspect_ratio=decrease,"
        f"pad=500:980:(ow-iw)/2:(oh-ih)/2,format=rgba[right];"
        f"color=c=black:s={w}x{h}:d={duration}:r={fps}[bg];"
        f"[bg][left]overlay="
        f"x='60+30*sin(2*PI*t/3)':"
        f"y='(H-h)/2+18*sin(2*PI*t/2.5)'[tmp];"
        f"[tmp][right]overlay="
        f"x='W-w-60-30*sin(2*PI*t/3+PI)':"
        f"y='(H-h)/2+18*sin(2*PI*t/2.2+PI/2)'[v]"
    )

    cmd = [
        ffmpeg,
        "-y",
        "-loop",
        "1",
        "-t",
        str(duration),
        "-i",
        str(image_a),
        "-loop",
        "1",
        "-t",
        str(duration),
        "-i",
        str(image_b),
        "-filter_complex",
        filter_graph,
        "-map",
        "[v]",
        "-r",
        str(fps),
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        str(out_path),
    ]
    logger.info("Running ffmpeg interaction scene: %s", " ".join(cmd))
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr or proc.stdout or "ffmpeg interaction render failed")


def compose_two_subject_base(
    image_a: Path,
    image_b: Path,
    out_path: Path,
    *,
    size: tuple[int, int] = (1080, 1920),
) -> None:
    """Create one vertical scene with both uploaded subjects side-by-side."""
    w, h = size
    out_path.parent.mkdir(parents=True, exist_ok=True)

    canvas = Image.new("RGB", (w, h), color=(20, 20, 24))
    pane_w, pane_h = 500, 980
    top_y = (h - pane_h) // 2

    with Image.open(image_a) as a_img:
        left = a_img.convert("RGB")
        left.thumbnail((pane_w, pane_h), Image.Resampling.LANCZOS)
    with Image.open(image_b) as b_img:
        right = b_img.convert("RGB")
        right.thumbnail((pane_w, pane_h), Image.Resampling.LANCZOS)

    lx = 60 + (pane_w - left.width) // 2
    ly = top_y + (pane_h - left.height) // 2
    rx = w - 60 - pane_w + (pane_w - right.width) // 2
    ry = top_y + (pane_h - right.height) // 2

    canvas.paste(left, (lx, ly))
    canvas.paste(right, (rx, ry))
    canvas.save(out_path, format="PNG")


def build_video_from_frames(
    frames: list[Path],
    out_path: Path,
    *,
    total_duration: float = 12.0,
    fps: int = 24,
) -> None:
    """Render MP4 from ordered frame images."""
    if not frames:
        raise ValueError("No frames provided")
    ffmpeg = _ffmpeg_executable()
    if not ffmpeg:
        raise RuntimeError("ffmpeg not found in PATH and imageio-ffmpeg is unavailable")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    work = out_path.parent
    seq_dir = work / "_ai_frames"
    seq_dir.mkdir(parents=True, exist_ok=True)

    for i, src in enumerate(frames):
        dest = seq_dir / f"frame_{i:03d}.png"
        shutil.copy2(src, dest)

    in_fps = max(1.0, len(frames) / max(0.5, float(total_duration)))
    cmd = [
        ffmpeg,
        "-y",
        "-framerate",
        f"{in_fps:.4f}",
        "-i",
        str(seq_dir / "frame_%03d.png"),
        "-vf",
        f"fps={fps},format=yuv420p",
        "-r",
        str(fps),
        "-c:v",
        "libx264",
        str(out_path),
    ]
    logger.info("Running ffmpeg frame render: %s", " ".join(cmd))
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr or proc.stdout or "ffmpeg frame render failed")
