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
        for field in ("image", "end_image", "prompt", "subtitle"):
            if field in shot and not isinstance(shot[field], str):
                raise ValueError(f"{name}: {field} must be a string")
    return size, fps


def draft(story_path, model, output):
    story = story_path.read_text(encoding="utf-8").strip()
    if not story:
        raise ValueError("Story is empty")
    client = build_opener(ProxyHandler({}))
    service = "http://127.0.0.1:11434/api/"
    with client.open(service + "tags", timeout=5) as response:
        names = {entry["name"] for entry in json.load(response)["models"]}
    if model not in names:
        raise ValueError(f"{model} is not installed in local Ollama. Installed: {', '.join(sorted(names)) or 'none'}")
    instruction = (
        "Turn the story into a vertical motion-comic shot list. Reply with a JSON object only, "
        "containing title, size [1080,1920], fps 24, characters (name -> object with description), "
        "and shots. Each shot must have a unique ASCII id, a positive integer frames, a characters "
        "array naming visible characters, an English visual prompt, and an optional subtitle in the input language. "
        "Set motion to draw for still illustrations or h3 for essential action. "
        "Use short shots and describe camera, action, and composition. Do not invent filesystem paths."
    )
    request = Request(service + "chat", data=json.dumps({
        "model": model, "format": "json", "stream": False, "keep_alive": 0,
        "options": {"temperature": 0.2, "num_gpu": 0},
        "messages": [{"role": "system", "content": instruction}, {"role": "user", "content": story}],
    }).encode(), headers={"Content-Type": "application/json"})
    with client.open(request, timeout=600) as response:
        episode = json.loads(json.load(response)["message"]["content"])
    validate(episode)
    with output.open("x", encoding="utf-8") as handle:
        json.dump(episode, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    print(output)


def import_image(name, directory):
    if not name:
        return None
    source = (directory / name).resolve()
    if not source.is_file():
        raise ValueError(f"Image does not exist: {source}")
    data = source.read_bytes()
    target = STATE / "input" / (sha256(data).hexdigest() + source.suffix.lower())
    if not target.exists():
        temporary = target.with_suffix(".tmp")
        temporary.write_bytes(data)
        temporary.replace(target)
    return target


def make_graph(template, shot, first, last, size, fps, preset):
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
        characters = [casts[person] for person in original.get("characters", [])]
        reference = characters[0].get("reference") if len(characters) == 1 else None
        first = import_image(original.get("image") or reference, episode_path.parent)
        if shot["motion"] in ("h3", "draw"):
            last = import_image(original.get("end_image"), episode_path.parent)
            descriptions = [character.get("description", "") for character in characters]
            shot["prompt"] = " ".join(filter(None, [*descriptions, original.get("prompt", "")]))
            if not shot["prompt"]:
                raise ValueError(f"{shot['id']}: H3 needs a visual prompt or character description")
            graph, length = make_graph(template, shot, first, last, size, fps, preset)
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
    plan = commands.add_parser("plan", help="Turn a story into JSON using an installed Ollama model")
    plan.add_argument("story", type=Path)
    plan.add_argument("--model", required=True)
    plan.add_argument("--output", type=Path, required=True)
    movie = commands.add_parser("render", help="Render an episode JSON to MP4")
    movie.add_argument("episode", type=Path)
    movie.add_argument("--preset", choices=("preview", "quality"), default="quality")
    args = parser.parse_args()
    if args.command == "plan":
        draft(args.story, args.model, args.output)
    else:
        print(render(args.episode.resolve(), args.preset))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        raise SystemExit(str(error)) from None
