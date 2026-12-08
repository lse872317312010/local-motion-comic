"""Plan and render a motion comic with local, reusable assets."""

import argparse
from contextlib import contextmanager
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import time
from urllib.request import build_opener, ProxyHandler, Request
from uuid import uuid4


ROOT = Path(__file__).resolve().parent
STATE = ROOT / ".studio"
H3_IMAGE = "minimax-h3-comfyui:cu128"
MOTIONS = ("hold", "push", "pan", "h3", "draw")
COMPOSE = ("docker", "compose", "--project-directory", str(ROOT))


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def run(*command, check=True, **kwargs):
    env = os.environ | {"COMIC_UID": str(os.getuid()), "COMIC_GID": str(os.getgid())}
    return subprocess.run(command, check=check, text=True, cwd=ROOT, env=env, **kwargs)


def slug(value):
    return re.sub(r"[^a-zA-Z0-9_-]+", "-", value).strip("-_")


def validate(episode):
    if not isinstance(episode, dict):
        raise ValueError("Episode must be a JSON object")
    if not isinstance(episode.get("title"), str) or not episode["title"].strip():
        raise ValueError("Episode needs a title")
    size = episode.get("size", [1920, 1080])
    if not isinstance(size, list) or len(size) != 2 or any(
        type(side) is not int or side < 2 or side % 2 for side in size
    ):
        raise ValueError("size must contain two positive even integers")
    fps = episode.get("fps", 24)
    if type(fps) is not int or not 1 <= fps <= 60:
        raise ValueError("fps must be an integer from 1 to 60")
    characters = episode.get("characters", {})
    if not isinstance(characters, dict):
        raise ValueError("characters must be a map of names to character objects")
    for name, character in characters.items():
        if not isinstance(character, dict) or any(
            field in character and not isinstance(character[field], str)
            for field in ("description", "reference")
        ):
            raise ValueError(f"Character {name} needs string description and reference fields")
    shots = episode.get("shots")
    if not isinstance(shots, list) or not shots:
        raise ValueError("Episode needs at least one shot")
    used_ids = set()
    for shot in shots:
        if not isinstance(shot, dict):
            raise ValueError("Each shot must be a JSON object")
        name = shot.get("id")
        if not isinstance(name, str) or not name or slug(name) != name or name in used_ids:
            raise ValueError(f"Shot ID must be unique and use ASCII letters, digits, hyphens or underscores: {name}")
        used_ids.add(name)
        if shot.get("motion") not in MOTIONS:
            raise ValueError(f"{name}: motion must be one of {', '.join(MOTIONS)}")
        if type(shot.get("frames")) is not int or shot["frames"] < 1:
            raise ValueError(f"{name}: frames must be a positive integer")
        cast = shot.get("characters", [])
        if not isinstance(cast, list) or any(not isinstance(person, str) or person not in characters for person in cast):
            raise ValueError(f"{name}: characters must refer to entries in the episode's character map")
        for field in ("image", "end_image", "prompt", "subtitle", "audio", "speaker"):
            if field in shot and not isinstance(shot[field], str):
                raise ValueError(f"{name}: {field} must be a string")
        if shot.get("speaker") and shot["speaker"] not in cast:
            raise ValueError(f"{name}: speaker must be one of the shot's characters")
        seed = shot.get("seed", 0)
        if type(seed) is not int or not 0 <= seed < 2**64:
            raise ValueError(f"{name}: seed must be an unsigned 64-bit integer")
        guides = shot.get("guides", [])
        if not isinstance(guides, list) or (guides and shot["motion"] != "h3"):
            raise ValueError(f"{name}: guides must be a list on an H3 action shot")
        guide_frames = set()
        for guide in guides:
            if not isinstance(guide, dict):
                raise ValueError(f"{name}: each guide needs frame and image")
            frame = guide.get("frame")
            if (type(frame) is not int or not 0 < frame < shot["frames"] - 1
                    or frame in guide_frames or not isinstance(guide.get("image"), str)
                    or not guide["image"].strip()):
                raise ValueError(f"{name}: guides need unique intermediate frames and image paths")
            guide_frames.add(frame)
    return size, fps


def draft_schema(shot_count):
    string = {"type": "string"}
    integer = {"type": "integer"}
    shot = {
        "id": string, "frames": integer, "motion": {"enum": ["draw", "h3"]},
        "characters": {"type": "array", "items": string}, "prompt": string,
        "speaker": string, "subtitle": string,
    }
    shots = {
        "type": "array", "minItems": shot_count or 1,
        "items": {"type": "object", "properties": shot, "required": list(shot),
                  "additionalProperties": False},
    }
    if shot_count:
        shots["maxItems"] = shot_count
    fields = {
        "title": string, "size": {"type": "array", "items": integer, "minItems": 2, "maxItems": 2},
        "fps": {"const": 24},
        "characters": {"type": "object", "additionalProperties": {
            "type": "object", "properties": {"description": string}, "required": ["description"],
            "additionalProperties": False,
        }},
        "shots": shots,
    }
    return {"type": "object", "properties": fields, "required": list(fields),
            "additionalProperties": False}


def draft(story_path, model, output, backend="ollama", shot_frames=None):
    story = story_path.read_text(encoding="utf-8").strip()
    if not story:
        raise ValueError("Story is empty")
    if shot_frames and any(count < 1 for count in shot_frames):
        raise ValueError("Each shot needs at least one frame")
    client = build_opener(ProxyHandler({}))
    instruction = (
        "Turn the story into a motion-comic shot list. Reply with a JSON object only, "
        "containing title, size (default [1080,1920]), fps 24, characters (name -> object with description), "
        "and shots. Each shot must have a unique ASCII id, a positive integer frames, a characters "
        "array naming visible characters, an English visual prompt, and an optional subtitle in the input language. "
        "Set motion to draw for still illustrations or h3 for essential action. "
        "For dialogue, put the exact spoken words in subtitle and the name in speaker. "
        "Include both fields as empty strings in a shot without speech. "
        "Keep dialogue and camera instructions for the same shot together. Do not split them into separate shots. "
        "Keep every visible character in each shot's characters array. Use h3 for actions such as a character ringing a bell. "
        "Honor the story's shot count, sequence and durations when given. Convert seconds to frames at 24 fps. "
        "Use short action shots and describe camera, action, and composition. Do not invent filesystem paths."
    )
    if shot_frames:
        instruction += f" Use exactly {len(shot_frames)} shots with frame counts {shot_frames}, in that order."
    messages = [{"role": "system", "content": instruction}, {"role": "user", "content": story}]
    if backend == "ollama":
        service = "http://127.0.0.1:11434/api/"
        with client.open(service + "tags", timeout=5) as response:
            names = {entry["name"] for entry in json.load(response)["models"]}
        if model not in names:
            raise ValueError(f"{model} is not installed in local Ollama. Installed: {', '.join(sorted(names)) or 'none'}")
        url = service + "chat"
        payload = {
            "model": model, "format": "json", "stream": False, "keep_alive": 0,
            "options": {"temperature": 0.2, "num_gpu": 0}, "messages": messages,
        }
    else:
        url = "http://127.0.0.1:8080/v1/chat/completions"
        payload = {
            "model": model, "stream": False,
            "response_format": {"type": "json_object", "schema": draft_schema(len(shot_frames or []))},
            "temperature": 0.2, "messages": messages, "max_tokens": 2048,
        }
    request = Request(url, data=json.dumps(payload).encode(),
                      headers={"Content-Type": "application/json"})
    with client.open(request, timeout=600) as response:
        data = json.load(response)
    message = data["message"] if backend == "ollama" else data["choices"][0]["message"]
    episode = json.loads(message["content"])
    validate(episode)
    if shot_frames:
        if len(episode["shots"]) != len(shot_frames):
            raise ValueError(f"The draft must have exactly {len(shot_frames)} shots")
        episode["fps"] = 24
        for shot, count in zip(episode["shots"], shot_frames):
            shot["frames"] = count
    with output.open("x", encoding="utf-8") as handle:
        json.dump(episode, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    print(output)


def import_asset(name, directory):
    if not name:
        return None
    source = (directory / name).resolve()
    if not source.is_file():
        raise ValueError(f"Asset does not exist: {source}")
    data = source.read_bytes()
    target = STATE / "input" / (sha256(data).hexdigest() + source.suffix.lower())
    if not target.exists():
        temporary = target.with_suffix(".tmp")
        temporary.write_bytes(data)
        temporary.replace(target)
    return target


def voice(episode_path, model, output):
    episode = read_json(episode_path)
    validate(episode)
    if output.exists():
        raise ValueError(f"Output already exists: {output}")
    config = model.with_suffix(model.suffix + ".json")
    if not model.is_file() or not config.is_file():
        raise ValueError("Piper needs a local ONNX model and its adjacent .onnx.json file")
    if not (STATE / "piper" / "piper").is_dir():
        raise ValueError("Install the offline Piper wheels into .studio/piper first")
    voices = STATE / "voices"
    voices.mkdir(parents=True, exist_ok=True)
    model_key = sha256(sha256(model.read_bytes()).digest() + config.read_bytes()).hexdigest()

    def rebase(item, *fields):
        for field in fields:
            if item.get(field):
                source = (episode_path.parent / item[field]).resolve()
                item[field] = os.path.relpath(source, output.parent)

    for character in episode.get("characters", {}).values():
        rebase(character, "reference")
    for shot in episode["shots"]:
        rebase(shot, "image", "end_image", "audio")
        for guide in shot.get("guides", []):
            rebase(guide, "image")
        subtitle = shot.get("subtitle", "").strip()
        if not (subtitle and shot.get("speaker")) or shot.get("audio"):
            continue
        key = sha256((model_key + subtitle).encode()).hexdigest()
        audio = voices / f"{key}.wav"
        if not audio.is_file():
            with TemporaryDirectory(dir=voices) as folder:
                wav = Path(folder) / "speech.wav"
                run(*COMPOSE, "run", "--rm", "--pull", "never", "-T",
                    "-e", "PYTHONPATH=/data/piper", "-v", f"{model}:/voice.onnx:ro",
                    "-v", f"{config}:/voice.onnx.json:ro",
                    "tools", "-m", "piper",
                    "-m", "/voice.onnx", "-f", "/data/" + str(wav.relative_to(STATE)),
                    "--volume", "0.8", "--sentence-silence", "0.18", input=subtitle + "\n")
                wav.replace(audio)
        shot["audio"] = os.path.relpath(audio, output.parent)
    with output.open("x", encoding="utf-8") as handle:
        json.dump(episode, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    print(output)


def make_graph(template, shot, first, last, guides, size, fps, preset):
    graph = json.loads(template)
    upright = size[1] > size[0]
    if preset == "preview":
        width, height, steps = (192, 352, 8) if upright else (352, 192, 8)
    else:
        width, height, steps = (768, 1344, 20) if upright else (1344, 768, 20)
    needed = 5 if shot["motion"] == "draw" else max(5, (shot["frames"] * 24 + fps - 1) // fps)
    length = 5 + ((needed - 5 + 16) // 17) * 17
    graph["8"]["inputs"].update(width=width, height=height, length=length, prompt=shot["prompt"])
    graph["11"]["inputs"]["steps"] = steps
    graph["12"]["inputs"]["noise_seed"] = shot.get("seed", 0)
    for field, source, loader, scaler in (
        ("first_frame", first, "17", "19"),
        ("last_frame", last, "18", "23"),
    ):
        if source is None:
            graph["8"]["inputs"].pop(field)
            graph.pop(loader)
            graph.pop(scaler)
        else:
            graph[loader]["inputs"]["image"] = source.name
            graph[scaler]["inputs"].update(width=width, height=height)
    conditioning = ["8", 0]
    anchored = set()
    for index, (frame, image) in enumerate(guides, 100):
        model_frame = round(frame * (length - 1) / (shot["frames"] - 1))
        if model_frame in anchored or not 0 < model_frame < length - 1:
            raise ValueError(f"{shot['id']}: two anchors share an H3 frame at this output rate")
        anchored.add(model_frame)
        loader, scaler, guide = (str(index * 3 + offset) for offset in range(3))
        graph[loader] = {"class_type": "LoadImage", "inputs": {"image": image.name}}
        graph[scaler] = {"class_type": "ImageScale", "inputs": {
            "image": [loader, 0], "upscale_method": "lanczos",
            "width": width, "height": height, "crop": "center",
        }}
        graph[guide] = {"class_type": "MiniMaxH3AddGuide", "inputs": {
            "positive": conditioning, "vae": ["4", 0], "latent": ["8", 1],
            "image": [scaler, 0], "frame_idx": model_frame,
        }}
        conditioning = [guide, 0]
    graph["9"]["inputs"]["conditioning"] = conditioning
    return graph, length


@contextmanager
def h3_service():
    name = "local-motion-comic-h3-" + uuid4().hex[:10]
    run(*COMPOSE, "run", "--rm", "--pull", "never", "-d", "-T", "--name", name, "h3")
    try:
        deadline = time.monotonic() + 150
        while time.monotonic() < deadline:
            health = run("docker", "inspect", "--format", "{{.State.Health.Status}}", name,
                         capture_output=True).stdout.strip()
            if health == "healthy":
                break
            if health == "unhealthy":
                raise RuntimeError("H3 failed its health check")
            time.sleep(2)
        else:
            raise RuntimeError("H3 startup timed out")
        yield name
    except Exception:
        subprocess.run(["docker", "logs", "--tail", "40", name], check=False)
        raise
    finally:
        subprocess.run(["docker", "stop", "--timeout", "10", name], check=False)


def render(episode_path, preset):
    episode = read_json(episode_path)
    size, fps = validate(episode)
    for directory in ("input", "user", "h3-output", "cache", "jobs"):
        (STATE / directory).mkdir(parents=True, exist_ok=True)
    with (STATE / "render.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return render_serial(episode, episode_path, size, fps, preset)


def render_serial(episode, episode_path, size, fps, preset):
    job = STATE / "jobs" / uuid4().hex[:12]
    job.mkdir()
    result = {"size": size, "fps": fps, "shots": []}
    template = (ROOT / "workflows/h3-frames.json").read_text(encoding="utf-8")
    casts = episode.get("characters", {})
    pending = {}
    needs_h3 = any(shot["motion"] in ("h3", "draw") for shot in episode["shots"])
    backend = run("docker", "image", "inspect", "--format", "{{.Id}}", H3_IMAGE,
                  capture_output=True).stdout.strip() if needs_h3 else ""

    for original in episode["shots"]:
        shot = {key: original[key] for key in ("id", "frames", "motion")}
        shot["subtitle"] = original.get("subtitle", "")
        shot["speaker"] = original.get("speaker", "")
        audio = import_asset(original.get("audio"), episode_path.parent)
        if audio is not None:
            shot["audio"] = str(audio.relative_to(STATE))
        characters = [casts[person] for person in original.get("characters", [])]
        reference = characters[0].get("reference") if len(characters) == 1 else None
        first = import_asset(original.get("image") or reference, episode_path.parent)
        if shot["motion"] in ("h3", "draw"):
            last = import_asset(original.get("end_image"), episode_path.parent)
            guides = [(entry["frame"], import_asset(entry["image"], episode_path.parent))
                      for entry in sorted(original.get("guides", []), key=lambda entry: entry["frame"])]
            shot["seed"] = original.get("seed", 0)
            descriptions = [character.get("description", "") for character in characters]
            shot["prompt"] = " ".join(filter(None, [*descriptions, original.get("prompt", "")]))
            if not shot["prompt"]:
                raise ValueError(f"{shot['id']}: H3 needs a visual prompt or character description")
            graph, length = make_graph(template, shot, first, last, guides, size, fps, preset)
            key = sha256((backend + json.dumps(graph, sort_keys=True)).encode()).hexdigest()
            cache = STATE / "cache" / key
            if len(list(cache.glob("frame_*.png"))) != length:
                pending.setdefault(key, (graph, cache, shot["id"], length))
            else:
                print(f"{shot['id']}: 使用已有分镜", flush=True)
            shot["source"] = str(cache.relative_to(STATE))
        else:
            if first is None:
                raise ValueError(f"{shot['id']}: add image or a single character reference")
            shot["source"] = str(first.relative_to(STATE))
        result["shots"].append(shot)

    if pending:
        with h3_service() as container:
            for graph, cache, shot_id, length in pending.values():
                with TemporaryDirectory(dir=STATE / "h3-output") as scratch:
                    frames = Path(scratch)
                    graph["16"]["inputs"]["filename_prefix"] = f"{frames.name}/frame"
                    workflow = job / f"{shot_id}.json"
                    write_json(workflow, graph)
                    print(f"{shot_id}: H3 生成 {length} 帧", flush=True)
                    response = run("docker", "exec", container, "/opt/h3-venv/bin/python",
                                   "/opt/h3/submit_workflow.py", "/data/" + str(workflow.relative_to(STATE)),
                                   capture_output=True, check=False)
                    if response.returncode:
                        raise RuntimeError(response.stderr.strip() or response.stdout.strip())
                    if len(list(frames.glob("frame_*.png"))) != length:
                        raise RuntimeError(f"{shot_id}: H3 did not produce the expected frame count")
                    if cache.exists():
                        cache.rename(STATE / "h3-output" / f"incomplete-{uuid4().hex}")
                    frames.rename(cache)

    timeline = job / "timeline.json"
    write_json(timeline, result)
    run(*COMPOSE, "run", "--rm", "--pull", "never", "-T", "assemble",
        "/data/" + str(timeline.relative_to(STATE)))
    export = ROOT / "exports" / (slug(episode_path.stem) or "episode") / preset
    export.mkdir(parents=True, exist_ok=True)
    for filename in ("episode.mp4", "episode.srt"):
        source = job / filename
        source.replace(export / filename)
    return export / "episode.mp4"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("plan", help="Turn a story into JSON using a local language model")
    plan.add_argument("story", type=Path)
    plan.add_argument("--model", required=True)
    plan.add_argument("--backend", choices=("ollama", "llama.cpp"), default="ollama")
    plan.add_argument("--frames", nargs="+", type=int, help="Optional exact shot lengths at 24 fps")
    plan.add_argument("--output", type=Path, required=True)
    tts = commands.add_parser("voice", help="Synthesize labeled subtitles with an offline Piper voice")
    tts.add_argument("episode", type=Path)
    tts.add_argument("--model", type=Path, required=True)
    tts.add_argument("--output", type=Path, required=True)
    movie = commands.add_parser("render", help="Render an episode JSON to MP4")
    movie.add_argument("episode", type=Path)
    movie.add_argument("--preset", choices=("preview", "quality"), default="quality")
    args = parser.parse_args()
    if args.command == "plan":
        draft(args.story, args.model, args.output, args.backend, args.frames)
    elif args.command == "voice":
        voice(args.episode.resolve(), args.model.resolve(), args.output.resolve())
    else:
        print(render(args.episode.resolve(), args.preset))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        raise SystemExit(str(error)) from None
