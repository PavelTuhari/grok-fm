"""Assemble frames the model already wrote. This module does not draw them."""

from __future__ import annotations

import math
import os
import subprocess
import tempfile
import time
from pathlib import Path

FRAME_SUFFIXES = {".png", ".jpg", ".jpeg", ".ppm", ".bmp"}
MIN_SECONDS = 3
MAX_SECONDS = 10
FPS = 12
MAX_SIDE = 1280


def assemble_video(frames, output=None, seconds=None):
    """Join image files into an mp4 of 3 to 10 seconds. Existing files stay put."""
    paths = collect_frames(frames)
    if len(paths) < 2:
        raise SystemExit("assemble_video: need at least 2 frames from the model")
    length = clip_seconds(seconds)
    out = output_path(output)
    ffmpeg = find_ffmpeg()
    ffprobe = find_ffprobe(ffmpeg)
    fps, holds = frame_clock(len(paths), length)
    width, height = canvas_size([image_size(ffprobe, path) for path in paths])
    with tempfile.TemporaryDirectory(prefix="grok-fm-asm-") as temporary:
        folder = Path(temporary)
        normalized = [
            normalize_frame(ffmpeg, path, folder / "n{0:04d}.png".format(index), width, height)
            for index, path in enumerate(paths)
        ]
        listing = folder / "list.txt"
        lines = []
        for path, copies in zip(normalized, holds):
            lines.extend("file '{0}'".format(path.resolve().as_posix()) for _ in range(copies))
        listing.write_text("\n".join(lines) + "\n", encoding="utf-8")
        result = subprocess.run(
            [
                ffmpeg,
                "-y",
                "-loglevel",
                "error",
                "-f",
                "concat",
                "-safe",
                "0",
                "-r",
                str(fps),
                "-i",
                str(listing),
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-r",
                str(fps),
                "-movflags",
                "+faststart",
                str(out),
            ],
            capture_output=True,
            text=True,
        )
    if result.returncode != 0 or not out.is_file() or out.stat().st_size < 500:
        err = (result.stderr or "").strip()
        raise SystemExit("assemble_video: ffmpeg failed: {0}".format(err[:400]))
    rate, duration, count = probe_video(ffprobe, out)
    if rate < 8 or count < 2 or duration < MIN_SECONDS - 0.05:
        raise SystemExit(
            "assemble_video: unplayable fps={0} frames={1} duration={2}".format(rate, count, duration)
        )
    print("ASSEMBLED {0}".format(out), flush=True)
    return str(out)


def frame_clock(count, length):
    """Repeat each model frame so the file is a normal 12 fps movie. No frame is dropped."""
    fps = FPS
    if count > int(length * fps):
        fps = min(30, int(math.ceil(count / length)))
    ticks = max(count, int(round(length * fps)))
    base, extra = divmod(ticks, count)
    holds = [base + (1 if index < extra else 0) for index in range(count)]
    return fps, holds


def image_size(ffprobe, path):
    result = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height",
            "-of",
            "csv=p=0",
            str(path),
        ],
        capture_output=True,
        text=True,
    )
    parts = (result.stdout or "").strip().split(",")
    if result.returncode != 0 or len(parts) != 2:
        raise SystemExit("assemble_video: cannot read frame {0}".format(path))
    width, height = int(parts[0]), int(parts[1])
    if width < 1 or height < 1:
        raise SystemExit("assemble_video: empty frame {0}".format(path))
    return width, height


def canvas_size(sizes):
    """One even size for every frame. Mixed sizes otherwise make a broken mp4."""
    width = max(item[0] for item in sizes)
    height = max(item[1] for item in sizes)
    long_side = max(width, height)
    if long_side > MAX_SIDE:
        scale = MAX_SIDE / float(long_side)
        width = max(2, int(width * scale))
        height = max(2, int(height * scale))
    if width % 2:
        width += 1
    if height % 2:
        height += 1
    return width, height


def normalize_frame(ffmpeg, source, dest, width, height):
    result = subprocess.run(
        [
            ffmpeg,
            "-y",
            "-loglevel",
            "error",
            "-i",
            str(source),
            "-vf",
            "scale={0}:{1}:force_original_aspect_ratio=decrease,pad={0}:{1}:(ow-iw)/2:(oh-ih)/2:black,setsar=1".format(
                width, height
            ),
            str(dest),
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0 or not dest.is_file():
        err = (result.stderr or "").strip()
        raise SystemExit("assemble_video: frame normalize failed: {0}".format(err[:300]))
    return dest


def probe_video(ffprobe, path):
    result = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=avg_frame_rate,nb_frames:format=duration",
            "-of",
            "default=nw=1",
            str(path),
        ],
        capture_output=True,
        text=True,
    )
    values = {}
    for line in (result.stdout or "").splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            values[key] = value
    return fraction(values.get("avg_frame_rate", "0")), float(values.get("duration", "0") or 0), int(
        values.get("nb_frames", "0") or 0
    )


def fraction(text):
    if "/" in text:
        num, den = text.split("/", 1)
        den_value = float(den)
        if den_value == 0:
            return 0
        return float(num) / den_value
    try:
        return float(text)
    except ValueError:
        return 0


def images_in(folder):
    return sorted(
        path
        for path in Path(folder).iterdir()
        if path.is_file() and path.suffix.lower() in FRAME_SUFFIXES
    )


def frame_path(item):
    """A path the model already wrote. A description dict is not a frame."""
    if isinstance(item, (str, Path)):
        return Path(item)
    if isinstance(item, dict):
        for key in ("path", "file", "image"):
            value = item.get(key)
            if isinstance(value, (str, Path)):
                return Path(value)
    return None


def collect_frames(frames):
    found = []
    if isinstance(frames, (str, Path)):
        folder = Path(frames)
        if folder.is_dir():
            found = images_in(folder)
    elif isinstance(frames, (list, tuple)):
        for item in frames:
            path = frame_path(item)
            if path is not None and path.is_file() and path.suffix.lower() in FRAME_SUFFIXES:
                found.append(path)
    if len(found) >= 2:
        return found
    # The model sometimes saves files beside the script and names another folder.
    beside = images_in(Path.cwd()) if Path.cwd().is_dir() else []
    if len(beside) >= 2:
        return beside
    return found


def clip_seconds(seconds):
    if seconds is None:
        raw = os.environ.get("GROK_FM_VIDEO_SECONDS")
        seconds = raw if raw else 5
    try:
        value = float(seconds)
    except (TypeError, ValueError):
        value = 5
    if value < MIN_SECONDS:
        return MIN_SECONDS
    if value > MAX_SECONDS:
        return MAX_SECONDS
    return value


def output_path(output):
    directory = Path.home() / ".grok-fm" / "video"
    directory.mkdir(parents=True, exist_ok=True)
    if output:
        path = Path(output)
        if not path.is_absolute():
            path = Path.cwd() / path
    else:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        path = directory / "vid-{0}.mp4".format(stamp)
    if path.exists():
        path = path.with_name("{0}-{1}{2}".format(path.stem, os.getpid(), path.suffix))
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def find_ffmpeg():
    for candidate in ("/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg"):
        if os.access(candidate, os.X_OK):
            return candidate
    return "ffmpeg"


def find_ffprobe(ffmpeg):
    sibling = str(Path(ffmpeg).with_name("ffprobe"))
    if os.access(sibling, os.X_OK):
        return sibling
    return "ffprobe"


def window_bin():
    chosen = os.environ.get("GROK_FM_WINDOW")
    if chosen:
        return chosen
    return str(Path.home() / "grok-fm" / "bin" / "fm-window")


def show_frames(draw, fps=15, seconds=None):
    """Show frames from draw(n). Nothing is written to disk."""
    viewer = window_bin()
    if not os.access(viewer, os.X_OK):
        raise SystemExit("show_frames: окно не собрано")
    delay = 1.0 / max(1, min(30, int(fps)))
    deadline = time.monotonic() + float(seconds) if seconds else None
    proc = subprocess.Popen([viewer], stdin=subprocess.PIPE)
    index = 0
    try:
        while proc.poll() is None:
            if deadline is not None and time.monotonic() >= deadline:
                break
            image = draw(index).convert("RGB")
            width, height = image.size
            if width < 1 or height < 1 or width > 1920 or height > 1920:
                raise SystemExit("show_frames: кадр вне 1...1920")
            proc.stdin.write(width.to_bytes(4, "little"))
            proc.stdin.write(height.to_bytes(4, "little"))
            proc.stdin.write(image.tobytes())
            proc.stdin.flush()
            index += 1
            time.sleep(delay)
    except (BrokenPipeError, OSError):
        pass
    finally:
        if proc.stdin:
            try:
                proc.stdin.close()
            except OSError:
                pass
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
