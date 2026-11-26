"""Step a motion-vector JSON scenario and assemble the frames.

The model writes the JSON. This module does not invent a scene.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path


FORMAT_VERSION = 1


class MotionError(ValueError):
    """The scenario JSON cannot be stepped."""


def program_version():
    path = Path(__file__).resolve().parents[1] / "VERSION"
    if path.is_file():
        return path.read_text(encoding="utf-8").strip()
    return "0.1.0"


def parse_scenario(source):
    if isinstance(source, dict):
        data = source
    else:
        text = source
        if not isinstance(text, str):
            text = Path(source).read_text(encoding="utf-8")
        data = json.loads(text)
    if not isinstance(data, dict):
        raise MotionError("scenario must be a JSON object")
    version = int(data.get("version") or FORMAT_VERSION)
    if version != FORMAT_VERSION:
        raise MotionError("unsupported motion version {0}".format(version))
    objects = data.get("objects")
    frames = data.get("frames")
    if not isinstance(objects, list) or not objects:
        raise MotionError("objects must be a non-empty array")
    if not isinstance(frames, list) or not frames:
        raise MotionError("frames must contain at least one move")
    return data


def _color(value, label):
    if not isinstance(value, (list, tuple)) or len(value) < 3:
        raise MotionError("{0} must be [r, g, b]".format(label))
    return tuple(max(0, min(255, int(channel))) for channel in value[:3])


def _pair(value, label):
    if not isinstance(value, (list, tuple)) or len(value) < 2:
        raise MotionError("{0} must be [x, y]".format(label))
    return float(value[0]), float(value[1])


def _size(value):
    if isinstance(value, (list, tuple)):
        if len(value) < 2:
            raise MotionError("size pair must be [width, height]")
        return float(value[0]), float(value[1])
    number = float(value)
    return number, number


def initial_state(data):
    state = {}
    specs = {}
    for item in data["objects"]:
        if not isinstance(item, dict) or not item.get("id"):
            raise MotionError("each object needs an id")
        oid = str(item["id"])
        pos = _pair(item.get("at") or [0, 0], "at")
        state[oid] = {"pos": pos, "prev": None, "vel": (0.0, 0.0)}
        specs[oid] = item
    return state, specs


def step_frame(state, move):
    """Apply [id, dx, dy] vectors. A missing id repeats its previous vector."""
    named = {}
    for item in move or []:
        if not isinstance(item, (list, tuple)) or len(item) < 3:
            raise MotionError("vector must be [id, dx, dy]")
        named[str(item[0])] = (float(item[1]), float(item[2]))
    for oid, body in state.items():
        delta = named.get(oid, body["vel"])
        prev = body["pos"]
        body["prev"] = prev
        body["pos"] = (prev[0] + delta[0], prev[1] + delta[1])
        body["vel"] = delta
    return state


def tracks(data):
    """One position map per picture, starting at `at` before the first vector."""
    state, _specs = initial_state(data)
    frames = [{oid: body["pos"] for oid, body in state.items()}]
    for frame in data["frames"]:
        move = frame.get("move") if isinstance(frame, dict) else frame
        step_frame(state, move or [])
        frames.append({oid: body["pos"] for oid, body in state.items()})
    return frames


def _canvas(data):
    size = data.get("size") or [640, 360]
    width, height = _pair(size, "size")
    width = max(2, int(width))
    height = max(2, int(height))
    if max(width, height) > 1280:
        scale = 1280 / float(max(width, height))
        width = max(2, int(width * scale))
        height = max(2, int(height * scale))
    if width % 2:
        width += 1
    if height % 2:
        height += 1
    return width, height


def _draw_frame(draw, state, specs):
    for oid, body in state.items():
        spec = specs.get(oid)
        if spec is None:
            continue
        color = _color(spec.get("color") or [255, 255, 255], "color")
        width, height = _size(spec.get("size") or 16)
        x, y = body["pos"]
        shape = str(spec.get("shape") or "circle")
        if shape == "rect":
            draw.rectangle([x, y, x + width, y + height], fill=color)
        else:
            radius = width / 2.0
            draw.ellipse([x - radius, y - radius, x + radius, y + radius], fill=color)


def render_motion(scenario, output=None, seconds=None):
    """Rasterize the model's vectors and assemble an mp4. No scene is added."""
    from PIL import Image, ImageDraw

    from grok_fm import assemble_video

    data = parse_scenario(scenario)
    width, height = _canvas(data)
    _state, specs = initial_state(data)
    background = _color(data.get("background") or [0, 0, 0], "background")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    folder = Path.home() / ".grok-fm" / "frames" / "motion-{0}".format(stamp)
    folder.mkdir(parents=True, exist_ok=True)
    state, _specs = initial_state(data)
    paths = []
    sequence = [None] + list(data["frames"])
    for index, frame in enumerate(sequence):
        if frame is not None:
            move = frame.get("move") if isinstance(frame, dict) else frame
            step_frame(state, move or [])
        image = Image.new("RGB", (width, height), background)
        _draw_frame(ImageDraw.Draw(image), state, specs)
        path = folder / "f{0:04d}.png".format(index)
        image.save(path)
        paths.append(path)
    length = seconds if seconds is not None else data.get("seconds")
    print("motion version={0} frames={1}".format(program_version(), len(paths)), flush=True)
    return assemble_video(paths, output=output, seconds=length)


def self_test():
    data = {
        "version": 1,
        "objects": [
            {"id": "a", "shape": "circle", "color": [0, 160, 40], "size": 8, "at": [10, 10]}
        ],
        "frames": [{"move": [["a", 2, -1]]}, {"move": []}],
    }
    points = tracks(data)
    assert points[0]["a"] == (10.0, 10.0), points
    assert points[1]["a"] == (12.0, 9.0), points
    assert points[2]["a"] == (14.0, 8.0), points
    print("grok_fm.motion self-test passed")
    return 0


def main(argv):
    if "--self-test" in argv:
        return self_test()
    if not argv:
        raise SystemExit("usage: python3 -m grok_fm.motion scenario.json [--seconds N]")
    seconds = None
    path = None
    index = 0
    while index < len(argv):
        item = argv[index]
        if item == "--seconds":
            seconds = float(argv[index + 1])
            index += 2
            continue
        path = item
        index += 1
    if path is None:
        raise SystemExit("scenario json is required")
    print(render_motion(Path(path).read_text(encoding="utf-8"), seconds=seconds))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except MotionError as exc:
        raise SystemExit("motion: {0}".format(exc))
