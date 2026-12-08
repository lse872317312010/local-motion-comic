"""Export original and RIFE-doubled clips from one cached H3 shot."""

import argparse
from fractions import Fraction
from pathlib import Path
import sys

import av
import numpy as np
from PIL import Image


def export(path, images, fps):
    height, width = images[0].shape[:2]
    with av.open(str(path), "w", options={"movflags": "+faststart"}) as video:
        stream = video.add_stream("libx264", rate=fps, options={"crf": "14"})
        stream.width, stream.height, stream.pix_fmt = width, height, "yuv420p"
        for index, image in enumerate(images):
            frame = av.VideoFrame.from_ndarray(image, format="rgb24")
            frame.pts, frame.time_base = index, Fraction(1, fps)
            for packet in stream.encode(frame):
                video.mux(packet)
        for packet in stream.encode():
            video.mux(packet)


def compare(inputs, model, output, fps):
    # ComfyUI's built-in interpolation node runs in the CPU container.
    sys.path.insert(0, "/opt/ComfyUI")
    sys.argv = [sys.argv[0], "--cpu", "--base-directory", "/data"]
    import comfy.options
    comfy.options.enable_args_parsing()
    import folder_paths
    import torch
    from comfy_extras.nodes_frame_interpolation import FrameInterpolate, FrameInterpolationModelLoader

    torch.set_num_threads(4)
    paths = sorted(inputs.glob("frame_*.png"))
    if len(paths) < 2:
        raise ValueError("Select an H3 shot with at least two cached frames")
    frames = []
    for path in paths:
        with Image.open(path) as image:
            frames.append(np.asarray(image.convert("RGB")))
    source = np.stack(frames)
    folder_paths.add_model_folder_path("frame_interpolation", str(model.parent), is_default=True)
    with torch.inference_mode():
        patcher, = FrameInterpolationModelLoader.execute(model.name).result
        tensor = torch.from_numpy(source).float().div_(255)
        result, = FrameInterpolate.execute(patcher, tensor, 2).result
        doubled = result.mul_(255).round_().to(torch.uint8).numpy()
    # Preserve the duration of the final source frame at double the frame rate.
    doubled = np.concatenate((doubled, source[-1:]))
    if len(doubled) != len(source) * 2 or not np.array_equal(doubled[::2], source):
        raise RuntimeError("RIFE did not preserve the original frames")
    output.mkdir(parents=True, exist_ok=True)
    export(output / "original.mp4", source, fps)
    export(output / "rife-2x.mp4", doubled, fps * 2)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("frames", type=Path)
    parser.add_argument("model", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--fps", type=int, default=24)
    args = parser.parse_args()
    compare(args.frames, args.model, args.output, args.fps)
