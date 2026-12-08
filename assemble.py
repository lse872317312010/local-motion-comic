"""Compose CPU camera moves and lossless H3 frames into an MP4 and SRT."""

from fractions import Fraction
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import av
import numpy as np
from PIL import Image, ImageOps


DATA = Path("/data")
LANCZOS = Image.Resampling.LANCZOS


def fitted(path, size):
    with Image.open(path) as image:
        return ImageOps.fit(ImageOps.exif_transpose(image).convert("RGB"), size, LANCZOS)


def shot_frames(shot, size):
    source = DATA / shot["source"]
    count, motion = shot["frames"], shot["motion"]
    if motion in ("h3", "draw"):
        images = sorted(source.glob("frame_*.png"))
        if not images:
            raise ValueError(f"{shot['id']}: no rendered images")
        if motion == "draw":
            image = fitted(images[len(images) // 2], size)
            yield from (image for _ in range(count))
        else:
            for index in range(count):
                position = round(index * (len(images) - 1) / max(1, count - 1))
                yield fitted(images[position], size)
        return

    if motion == "hold":
        image = fitted(source, size)
        yield from (image for _ in range(count))
        return

    width, height = size
    canvas = fitted(source, (round(width * 1.12), round(height * 1.12)))
    for index in range(count):
        progress = index / max(1, count - 1)
        progress = progress * progress * (3 - 2 * progress)
        if motion == "push":
            scale = 1 / (1 + 0.10 * progress)
            crop_width = min(canvas.width, round(canvas.width * scale))
            crop_height = min(canvas.height, round(canvas.height * scale))
            left, top = (canvas.width - crop_width) // 2, (canvas.height - crop_height) // 2
        else:
            crop_width, crop_height = width, height
            left = round((canvas.width - width) * progress)
            top = (canvas.height - height) // 2
        yield canvas.crop((left, top, left + crop_width, top + crop_height)).resize(size, LANCZOS)


def timestamp(frames, fps):
    milliseconds = round(1000 * frames / fps)
    seconds, milliseconds = divmod(milliseconds, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02},{milliseconds:03}"


def assemble(timeline):
    episode = json.loads(timeline.read_text(encoding="utf-8"))
    size, fps = tuple(episode["size"]), episode["fps"]
    expected = sum(shot["frames"] for shot in episode["shots"])
    offset, captions = 0, []
    with TemporaryDirectory(dir=timeline.parent) as folder:
        video = Path(folder) / "episode.mp4"
        with av.open(str(video), "w", options={"movflags": "+faststart"}) as target:
            stream = target.add_stream("libx264", rate=fps, options={"crf": "14", "preset": "medium"})
            stream.width, stream.height = size
            stream.pix_fmt = "yuv420p"
            for shot in episode["shots"]:
                caption = shot["subtitle"].strip()
                if caption:
                    start = timestamp(offset, fps)
                    end = timestamp(offset + shot["frames"], fps)
                    captions.append(f"{len(captions) + 1}\n{start} --> {end}\n{caption}\n")
                for image in shot_frames(shot, size):
                    frame = av.VideoFrame.from_ndarray(np.asarray(image), format="rgb24")
                    frame.pts = offset
                    frame.time_base = Fraction(1, fps)
                    for packet in stream.encode(frame):
                        target.mux(packet)
                    offset += 1
            for packet in stream.encode():
                target.mux(packet)

        with av.open(str(video)) as target:
            stream = target.streams.video[0]
            decoded = sum(1 for _ in target.decode(video=0))
            if (stream.width, stream.height, stream.average_rate, decoded) != (*size, fps, expected):
                raise RuntimeError("Exported MP4 does not match the storyboard")
        video.replace(timeline.parent / video.name)
    (timeline.parent / "episode.srt").write_text("\n".join(captions), encoding="utf-8")
    print(f"{size[0]} × {size[1]}, {fps} fps, {decoded} frames, {decoded / fps:.3f} seconds")


if __name__ == "__main__":
    assemble(Path(sys.argv[1]))
