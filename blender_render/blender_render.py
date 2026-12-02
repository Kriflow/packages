"""The Blender render connector: a stdio MCP server that renders a Blender project's shots with the
Blender its install step put beside it (ADR 0015).

A project is a folder with a `render.json` (README.md, The project contract): its shots in order,
each a Blender Python script, optional quality presets and an optional finish command. Each shot
runs as its own Blender process, `blender -b --factory-startup -noaudio --python-exit-code 1
--python <script> -- <quality>`, writing PNG frames into a folder its environment names; the
package encodes each shot to an mp4, then the finish command makes the video from them, or with
none the shots are joined in order.

`blender_render` starts one render per idempotency key and answers with a long job;
`blender_render_status` reports its progress (shot n of m, waiting for the GPU, finishing). The
render runs in a detached process (`--job <file>`) so it outlives the MCP session; its state and
log live beside the output as hidden files. A shot whose stamp (its script, the project's shared
files, the quality) is unchanged and whose video is there is not rendered again. Once the video is
made, each shot's frames are deleted (its stamp and video stay); a failed render keeps them.
SIGTERM to the job (a cancel) kills the Blender it runs and fails the job.

`stills` renders chosen frames of one shot and answers with one labelled contact sheet, as an
image and its path: what a Build Session (blender_build's) looks at to check its work.

Each Blender process holds a Slot of the gpu Resource (Kriflow ADR 0030) while it runs, and
NVIDIA's shader disk cache is a folder of the stage, so only the first process of a stage compiles
shaders.

It is a Connector Package (ADR 0019): `kriflow-connector.toml` beside it is everything Kriflow
knows of it. It runs in the connector sandbox (ADR 0021), which also holds the shot scripts it
executes: it reads this folder, the world's Assets and the run's files, writes only its stage's
folder and its scratch folder, and reaches no network.
"""

import fcntl
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any

import fetch
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.utilities.types import Image

POLL = "blender_render_status"
TAIL = 40
VERSION = "SWARMIFY_BLENDER_VERSION"
DEFAULT_VERSION = "5.2.1"
PACKAGE = "blender_render"
WAITING = "Waiting for the GPU"
GRACE = 5.0
"""Seconds a cancelled job has to stop on SIGTERM before it is killed."""
FINISHING = "Finishing"
DEV = Path("/dev")
GPU = ("nvidia0", "dri/renderD*")
"""A GPU the sandbox handed this process (its Manifest's `permissions.gpu`)."""
NO_GPU = "No GPU here: Blender renders on the CPU, slowly"
NOT_SHARED = {"__pycache__", ".git", "node_modules", "renders", "output"}
"""Folders of a project that are not its shared files: what Python and tools leave behind, and
renders a project keeps of its own."""
STILLS = 24
"""The most frames one contact sheet shows."""
TILE = 480
"""The longer side of one frame on a contact sheet, in pixels."""
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
_SHOT = re.compile(r"^Shot (\d+)/(\d+): (\S+)", re.M)

mcp = MCPServer("blender_render")


class Cancelled(Exception):
    """SIGTERM reached the render job."""


def _now() -> str:
    return datetime.now(UTC).isoformat()


def project_folder(project: str) -> Path:
    """The project folder, which Kriflow gives as a full path: a world's Template it resolved
    from the stage's `project`, or a build folder of the run."""
    path = Path(project)
    if not path.is_absolute():
        raise ToolError(f"project must be a folder's full path, got {project!r}")
    if not path.is_dir():
        raise ToolError(f"the Blender project {path} does not exist")
    return path


def load(folder: Path) -> dict[str, Any]:
    """The project's `render.json`, checked: shots each with a plain `id` and a `script` inside
    the project, positive `fps`, `width` and `height`, `quality` presets by name, and `check` and
    `finish` each an argv."""
    try:
        spec = json.loads((folder / "render.json").read_text())
    except FileNotFoundError:
        raise ToolError(f"{folder} has no render.json") from None
    except ValueError as exc:
        raise ToolError(f"render.json is not JSON: {exc}") from None
    if not isinstance(spec, dict):
        raise ToolError("render.json must be an object")
    for key in ("fps", "width", "height"):
        if not isinstance(spec.get(key), int) or spec[key] < 1:
            raise ToolError(f"render.json needs `{key}`, a positive whole number")
    shots = spec.get("shots")
    if not isinstance(shots, list) or not shots:
        raise ToolError("render.json lists no `shots`")
    seen: set[str] = set()
    for shot in shots:
        sid = shot.get("id") if isinstance(shot, dict) else None
        if not isinstance(sid, str) or not _ID.fullmatch(sid) or sid in seen:
            raise ToolError(f"each shot needs a plain, unique `id`, got {sid!r}")
        seen.add(sid)
        script = (folder / str(shot.get("script", ""))).resolve()
        if not script.is_relative_to(folder.resolve()) or not script.is_file():
            raise ToolError(f"shot {sid}: its script {shot.get('script')!r} is not in the project")
    if not isinstance(spec.get("quality", {}), dict):
        raise ToolError("render.json's `quality` must be an object of presets by name")
    for key in ("check", "finish"):
        argv = spec.get(key)
        if argv is not None and not (
            isinstance(argv, list) and argv and all(isinstance(a, str) for a in argv)
        ):
            raise ToolError(f"render.json's `{key}` must be a command, as a list of strings")
    return spec


def quality_of(spec: dict[str, Any], quality: str) -> str:
    if not _ID.fullmatch(quality):
        raise ToolError(f"quality must be a plain name, got {quality!r}")
    presets = spec.get("quality")
    if presets and quality not in presets:
        raise ToolError(f"quality {quality} is not one of render.json's: {', '.join(presets)}")
    return quality


def blender() -> str:
    """The Blender a render runs: the Setup's version (a pinned one) the install step put in
    vendor/, else a `blender` on PATH."""
    version = os.environ.get(VERSION) or DEFAULT_VERSION
    if version not in fetch.BLENDER:
        pinned = ", ".join(fetch.BLENDER)
        raise ToolError(f"Blender {version} has no pinned checksum in blender_render: {pinned}")
    own = fetch.VENDOR / "blender" / version / "blender"
    found = str(own) if own.is_file() else shutil.which("blender")
    if not found:
        raise ToolError(f"no Blender {version}: reinstall blender_render")
    return found


def tool(name: str) -> str:
    """ffmpeg or ffprobe: the install step's, else one on PATH."""
    own = fetch.VENDOR / "bin" / name
    found = str(own) if own.is_file() else shutil.which(name)
    if not found:
        raise ToolError(f"no {name}: reinstall blender_render")
    return found


def assets_of(folder: Path) -> str:
    """The world's Assets folder for a project inside a world (a Template or a run's build)."""
    world = next((p for p in folder.parents if p.parent.name == "worlds"), None)
    return str(world / "assets") if world else ""


def _gpu_here() -> bool:
    return any(p.exists() for pattern in GPU for p in DEV.glob(pattern))


@contextmanager
def _gpu(log: Any) -> Iterator[None]:
    """The card to this process alone while it runs: a Slot of the gpu Resource, saying in the
    log when another GPU job holds it."""

    def waits() -> None:
        log.write(f"{WAITING}\n")
        log.flush()

    with _slot("gpu", waits):
        yield


def _locked(path: Path) -> IO[str] | None:
    """`path` opened and locked exclusively, or None when another process holds it."""
    f = open(path, "a")  # noqa: SIM115, the caller closes it to let go
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return f
    except BlockingIOError:
        f.close()
        return None


def _env(suffix: str) -> str | None:
    """A variable the core gives this process: `KRIFLOW_<suffix>`, else `SWARMIFY_<suffix>`, which
    cores from before the rename give alone (Kriflow/kriflow#595 sets both)."""
    return os.environ.get(f"KRIFLOW_{suffix}") or os.environ.get(f"SWARMIFY_{suffix}")


@contextmanager
def _slot(resource: str, waits: Callable[[], None]) -> Iterator[None]:
    """One Slot of a Kriflow Resource (ADR 0030) held while the block runs, by an exclusive
    flock on one of its slot files, so any exit frees it: each in turn, else a waiting note (held
    locked too) and another try every half second; `waits` is called once when none is free. A
    core from before Resources names only the gpu's lock (`KRIFLOW_GPU_LOCK`); with neither, no
    lock. A copy of kriflow_connectors.resources.hold, which packages cannot import."""
    name = f"RESOURCE_{resource.upper()}"
    old = _env("GPU_LOCK") if resource == "gpu" else None
    if not (folder := _env(name)):
        if not old:
            yield
            return
        with open(old, "a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                waits()
                fcntl.flock(lock, fcntl.LOCK_EX)
            yield
        return
    place, slots = Path(folder), int(_env(f"{name}_SLOTS") or 1)
    note = {
        "run": _env("RUN_ID"),
        "root": _env("RUN_ROOT"),
        "stage": _env("STAGE_ID"),
        "package": PACKAGE,
        "since": time.time(),
    }
    mine = place / "waiting" / f"{os.getpid()}-{secrets.token_hex(4)}.json"
    waiting: IO[str] | None = None
    try:
        while True:
            for i in range(slots):
                if (slot := _locked(place / f"{i}.lock")) is None:
                    continue
                if waiting:
                    waiting.close()
                    mine.unlink(missing_ok=True)
                    waiting = None
                holder = place / f"{i}.holder"
                holder.write_text(json.dumps({**note, "since": time.time()}))
                try:
                    yield
                finally:
                    holder.unlink(missing_ok=True)  # while still held, so never another's
                    slot.close()
                return
            mine.parent.mkdir(parents=True, exist_ok=True)
            if waiting is None and (waiting := _locked(mine)):
                waiting.write(json.dumps(note))
                waiting.flush()
                waits()
            time.sleep(0.5)
    finally:
        if waiting:
            waiting.close()
            mine.unlink(missing_ok=True)


def _run(argv: list[str], cwd: Path, env: dict[str, str], log: IO[str]) -> int:
    """One process, its output in `log` but Blender's per-frame status lines (`Fra:`); its exit
    code. Killed if this process is stopped while it runs."""
    try:
        child = subprocess.Popen(
            argv, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
        )
    except OSError as exc:
        log.write(f"could not start {argv[0]}: {exc}\n")
        return -1
    try:
        assert child.stdout is not None
        for line in child.stdout:
            if not line.startswith("Fra:"):
                log.write(line)
                log.flush()
        return child.wait()
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()


def render_shot(
    folder: Path,
    entry: dict[str, Any],
    quality: str,
    out: Path,
    frames: str,
    assets: str,
    cache: Path,
    log: IO[str],
) -> int:
    """One shot rendered by its own Blender process into `out` (all frames, or the comma-separated
    `frames`) while it holds the GPU; Blender's exit code."""
    out.mkdir(parents=True, exist_ok=True)
    cache.mkdir(parents=True, exist_ok=True)
    env = {
        **os.environ,
        "BLENDER_PROJECT": str(folder),
        "BLENDER_SHOT": entry["id"],
        "BLENDER_SHOT_OUT": str(out),
        "BLENDER_SHOT_QUALITY": quality,
        "BLENDER_SHOT_FRAMES": frames,
        "BLENDER_ASSETS": assets,
        # NVIDIA's compiled shaders, kept for the stage: a cold process spends about 11 s on them
        "__GL_SHADER_DISK_CACHE_PATH": str(cache),
        "__GL_SHADER_DISK_CACHE_SKIP_CLEANUP": "1",
    }
    script = str(folder / entry["script"])
    argv = [blender(), "-b", "--factory-startup", "-noaudio", "--python-exit-code", "1"]
    argv += ["--python", script, "--", quality]
    with _gpu(log):
        return _run(argv, folder, env, log)


def _tail(log: Path, start: int = 0) -> str:
    """The last TAIL lines of the log from byte `start` (a failed finish step's own output)."""
    with log.open("rb") if log.exists() else open(os.devnull, "rb") as f:
        f.seek(start)
        text = f.read().decode(errors="replace")
    return "\n".join(text.strip().splitlines()[-TAIL:])


# The render


def _hidden(output: Path, suffix: str) -> Path:
    return output.with_name(f".{output.name}.{suffix}")


def _read(job: Path) -> dict[str, Any]:
    return json.loads(job.read_text())


def _write(job: Path, state: dict[str, Any]) -> None:
    tmp = job.with_name(job.name + ".tmp")
    tmp.write_text(json.dumps(state, indent=2))
    os.replace(tmp, job)


def alive(pid: int) -> bool:
    if pid <= 0:  # os.kill(0, 0) signals our own group, which always answers
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def progress(log: str) -> tuple[float, str]:
    """Progress from the job's log: the shots are the first 90 percent, the finish the rest."""
    if log.rstrip().endswith(WAITING):
        value, _ = progress(log.rstrip().removesuffix(WAITING))
        return value, "waiting for the GPU"
    if re.search(rf"^{FINISHING}", log, re.M):
        return 0.9, "finishing"
    if shots := _SHOT.findall(log):
        n, m, sid = shots[-1]
        return round(0.9 * (int(n) - 1) / int(m), 3), f"shot {n} of {m} ({sid})"
    return 0.0, "starting the render"


@mcp.tool(
    description="Render a Blender project's shots, then its finish step, into a video. Long job."
)
def blender_render(
    idempotency_key: str,
    output_path: str,
    project: str,
    quality: str = "draft",
    input_path: str = "",
    assets_path: str = "",
    frontmatter: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """`project` is the Blender project folder, a full path, holding `render.json`; `quality`
    one of its presets. A second call with the same key returns the same job unless it failed or
    its process died, which starts it again. It never installs: a render without Blender or
    ffmpeg is refused saying to reinstall."""
    output = Path(output_path)
    folder = project_folder(project)
    spec = load(folder)
    quality_of(spec, quality)
    job = _hidden(output, "job.json")
    answer = {"job_id": str(job), "poll": POLL, "progress": 0}
    if job.exists():
        state = _read(job)
        running = state["status"] == "running" and alive(state["pid"])
        if state["key"] == idempotency_key and (state["status"] == "done" or running):
            return {**answer, "message": "render already started"}
    blender()
    for name in ("ffmpeg", "ffprobe"):
        tool(name)
    output.parent.mkdir(parents=True, exist_ok=True)
    state = {
        "key": idempotency_key,
        "status": "running",
        "project": str(folder),
        "quality": quality,
        "gpu": _gpu_here(),
        "assets": assets_path or assets_of(folder),
        "input": input_path,
        "output": str(output),
        "log": str(_hidden(output, "log")),
        "frontmatter": frontmatter or {},
        "started": _now(),
        "pid": 0,
    }
    _write(job, state)
    # start_new_session takes the render out of the MCP server's process group, which the
    # client kills when the session ends.
    pid = subprocess.Popen(
        [sys.executable, __file__, "--job", str(job)],
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ).pid
    # ponytail: read-then-write, as in remotion_render; a lock file closes it if needed
    if _read(job)["status"] == "running":  # a near-instant render may already be done
        _write(job, {**state, "pid": pid})
    return {**answer, "message": "render started"}


def stop(pid: int) -> None:
    """Stop a job: SIGTERM to its process, then, once it is gone or GRACE seconds pass, SIGKILL
    to its process group, so nothing it started (or a job that ignored SIGTERM) runs on."""
    if pid <= 0:
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    end = time.monotonic() + GRACE
    while not _gone(pid) and time.monotonic() < end:
        time.sleep(0.05)
    with suppress(ProcessLookupError):
        os.killpg(pid, signal.SIGKILL)


def _gone(pid: int) -> bool:
    try:
        return os.waitpid(pid, os.WNOHANG)[0] == pid  # this process started it: reap it
    except ChildProcessError:
        return not alive(pid)


@mcp.tool(description="Poll a Blender render started by blender_render; cancel: true stops it.")
def blender_render_status(job_id: str, cancel: bool = False) -> dict[str, Any]:
    """`cancel` stops a running render (`stop`), as when its run is aborted; the job fails
    saying it was cancelled."""
    job = Path(job_id)
    if not job.name.endswith(".job.json") or not job.is_file():
        raise ToolError(f"no render job at {job_id}")
    state = _read(job)
    if cancel and state["status"] == "running":
        stop(state["pid"])
        state = _read(job)
        if state["status"] == "running":  # killed before it could say so
            state = {**state, "status": "failed", "error": "the render was cancelled"}
            _write(job, state)
    if state["status"] == "done":
        return {
            "status": "done",
            "progress": 1,
            "output": state["output"],
            "sidecar": state["sidecar"],
            "bytes": state["bytes"],
        }
    if state["status"] == "running" and not alive(state["pid"]):
        state = _read(job)  # it may have finished between the two reads
        if state["status"] == "running":
            state = {**state, "status": "failed", "error": "the render process died"}
            _write(job, state)
    if state["status"] == "failed":
        tail = _tail(Path(state["log"]), state.get("finish_log", 0))
        return {"status": "failed", "error": f"{state['error']}\n{tail}"}
    log = Path(state["log"])
    value, message = progress(log.read_text() if log.exists() else "")
    return {"status": "running", "progress": value, "message": message}


def stamp(folder: Path, spec: dict[str, Any], entry: dict[str, Any], quality: str) -> str:
    """What a shot's frames depend on: its script, its entry and the quality, the project's
    size and frame rate, and the project's shared files (all but render.json, the shot scripts
    and what NOT_SHARED names)."""
    scripts = {(folder / s["script"]).resolve() for s in spec["shots"]}
    digest = hashlib.sha256()
    for root, dirs, files in os.walk(folder):
        dirs[:] = sorted(d for d in dirs if d not in NOT_SHARED)
        for name in sorted(files):
            path = Path(root) / name
            rel = path.relative_to(folder).as_posix()
            if rel == "render.json" or path.resolve() in scripts or name.endswith(".pyc"):
                continue
            with path.open("rb") as f:
                digest.update(f"{rel}\0".encode() + hashlib.file_digest(f, "sha256").digest())
    own = [entry, quality, spec.get("quality", {}).get(quality), spec["fps"]]
    own += [spec["width"], spec["height"], digest.hexdigest()]
    script = (folder / entry["script"]).read_bytes()
    return hashlib.sha256(json.dumps(own).encode() + script).hexdigest()


def _render(state: dict[str, Any], log: IO[str]) -> None:
    """The shots in order, each skipped when its stamp and video are there, encoded to
    `<stage>/shots/<id>.mp4`, once the project's check command passes; then the finish command,
    or the shots joined, into the output, and the shots' frames deleted. Raises RuntimeError
    naming what failed, frames kept."""
    folder, output, quality = Path(state["project"]), Path(state["output"]), state["quality"]
    spec = load(folder)
    stage = output.parents[1]  # <stage>/artifacts/<output>
    frames, shots, cache = stage / "frames", stage / "shots", stage / "shader-cache"
    shots.mkdir(parents=True, exist_ok=True)
    fps, size = str(spec["fps"]), f"{spec['width']}:{spec['height']}"
    # ffmpeg, ffprobe and a python3 (this package's) first on PATH
    path = [str(Path(tool("ffmpeg")).parent), str(Path(sys.executable).parent)]
    env = {
        **os.environ,
        "PATH": os.pathsep.join([*path, os.environ.get("PATH", "")]),
        "BLENDER_PROJECT": str(folder),
        "BLENDER_ASSETS": state["assets"],
        "BLENDER_SHOTS": str(shots),
        "BLENDER_RUN": str(stage.parent),
        "BLENDER_OUTPUT": str(output),
    }
    if check := spec.get("check"):
        # before any shot takes the GPU; a failure goes back to the build's session once
        # (fixable:, Kriflow ADR 0035) with the check's own output, the first in the log
        if (code := _run(check, folder, env, log)) != 0:
            raise RuntimeError(f"fixable: the project's check exited with {code}")
    if not state["gpu"]:
        log.write(f"{NO_GPU}\n")
    total = len(spec["shots"])
    for n, entry in enumerate(spec["shots"], 1):
        sid = entry["id"]
        log.write(f"Shot {n}/{total}: {sid}\n")
        log.flush()
        out, video, mark = frames / sid, shots / f"{sid}.mp4", frames / f"{sid}.stamp"
        now = stamp(folder, spec, entry, quality)
        done = mark.is_file() and mark.read_text() == now
        if done and video.is_file():  # its frames went once the video was made
            log.write(f"Shot {sid} is up to date\n")
            continue
        mark.unlink(missing_ok=True)
        shutil.rmtree(out, ignore_errors=True)
        code = render_shot(folder, entry, quality, out, "", state["assets"], cache, log)
        if code != 0:
            raise RuntimeError(f"shot {sid}: Blender exited with {code}")
        if not any(out.glob("frame_*.png")):
            raise RuntimeError(f"shot {sid} wrote no frames")
        encode = [tool("ffmpeg"), "-hide_banner", "-loglevel", "error", "-y", "-framerate", fps]
        encode += ["-start_number", "1", "-i", str(out / "frame_%04d.png"), "-vf", f"scale={size}"]
        encode += ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-r", fps, str(video)]
        if _run(encode, folder, dict(os.environ), log) != 0:
            raise RuntimeError(f"shot {sid}: ffmpeg could not encode its frames")
        mark.write_text(now)
    output.unlink(missing_ok=True)
    log.write(f"{FINISHING}\n")
    log.flush()
    if finish := spec.get("finish"):
        state["finish_log"] = log.tell()  # a failure shows the finish's output, not the shots'
        code = _run(finish, folder, env, log)
        if code != 0:
            raise RuntimeError(f"the finish step exited with {code}")
        if not output.is_file() or output.stat().st_size == 0:
            raise RuntimeError(f"the finish step wrote no video at {output}")
    else:
        _join(spec, shots, folder, output, log)
    for entry in spec["shots"]:  # full-size PNGs, no longer needed: the shot videos stay
        shutil.rmtree(frames / entry["id"], ignore_errors=True)


def _join(spec: dict[str, Any], shots: Path, folder: Path, output: Path, log: IO[str]) -> None:
    listed = shots / "join.txt"
    listed.write_text("".join(f"file '{shots / s['id']}.mp4'\n" for s in spec["shots"]))
    join = [tool("ffmpeg"), "-hide_banner", "-loglevel", "error", "-y", "-f", "concat"]
    join += ["-safe", "0", "-i", str(listed), "-c", "copy", "-movflags", "+faststart", str(output)]
    if _run(join, folder, dict(os.environ), log) != 0:
        raise RuntimeError("ffmpeg could not join the shots")


def _sidecar(state: dict[str, Any], size: int) -> Path:
    output = Path(state["output"])
    fields: dict[str, Any] = {
        "type": "video",
        **state["frontmatter"],
        "created": _now(),
        "author": "blender_render",
        "file": output.name,
        "project": Path(state["project"]).name,
        "quality": state["quality"],
        "bytes": size,
    }
    head = "\n".join(f"{k}: {json.dumps(v)}" for k, v in fields.items())
    body = f"# {output.name}\n\nVideo rendered by Blender, quality {state['quality']}.\n"
    path = output.with_name(output.name + ".md")
    path.write_text(f"---\n{head}\n---\n\n{body}")
    return path


def _cancel(*_: Any) -> None:
    raise Cancelled


def run_job(job: Path) -> None:
    """The detached render, recorded done (with a sidecar) or failed. SIGTERM cancels it: the
    process it runs is killed and the job fails saying so."""
    signal.signal(signal.SIGTERM, _cancel)
    state = _read(job)
    output = Path(state["output"])
    with open(state["log"], "w") as log:
        try:
            _render(state, log)
        except Cancelled:
            state["error"] = "the render was cancelled"
        except (RuntimeError, ToolError, OSError) as exc:
            state["error"] = str(exc)
    if "error" not in state and output.is_file() and output.stat().st_size > 0:
        size = output.stat().st_size
        state = {**state, "status": "done", "bytes": size, "sidecar": str(_sidecar(state, size))}
    else:
        state = {"error": "the render wrote no video", **state, "status": "failed"}
    _write(job, {**state, "ended": _now()})


# Stills


def contact_sheet(tiles: list[tuple[Path, str]], to: Path, width: int, height: int) -> None:
    """The frames side by side, at most four a row, each scaled to TILE on its longer side under
    its label. Pillow is in this package's environment only, so it is imported here."""
    from PIL import Image as Picture  # pyright: ignore[reportMissingImports]
    from PIL import ImageDraw, ImageFont  # pyright: ignore[reportMissingImports]

    scale = TILE / max(width, height)
    w, h, label = max(1, round(width * scale)), max(1, round(height * scale)), 28
    cols = min(len(tiles), 4)
    sheet = Picture.new("RGB", (cols * w, math.ceil(len(tiles) / cols) * (h + label)), "black")
    draw, font = ImageDraw.Draw(sheet), ImageFont.load_default(size=18)
    for i, (path, text) in enumerate(tiles):
        x, y = (i % cols) * w, (i // cols) * (h + label)
        with Picture.open(path) as frame:
            sheet.paste(frame.convert("RGB").resize((w, h)), (x, y + label))
        draw.text((x + 6, y + 4), text, fill="white", font=font)
    sheet.save(to)


@mcp.tool(
    description="Render chosen frames of one shot of a Blender project and return them as one"
    " labelled contact sheet image, plus its path. Waits for the GPU like a render."
)
def stills(project: str, shot: str, frames: list[int], quality: str = "draft") -> list[Image | str]:
    """`project` is the Blender project folder, a full path (a build's folder: the sheet and its
    frames go in `stills/` beside it, in the stage's folder); `shot` one of its render.json's shot
    ids; `frames` frame numbers from 1, at most STILLS; `quality` one of its presets."""
    folder = project_folder(project)
    spec = load(folder)
    quality_of(spec, quality)
    entry = next((s for s in spec["shots"] if s["id"] == shot), None)
    if entry is None:
        ids = ", ".join(s["id"] for s in spec["shots"])
        raise ToolError(f"no shot {shot!r} in render.json; its shots: {ids}")
    wanted = sorted(set(frames))
    if not wanted or wanted[0] < 1 or len(wanted) > STILLS:
        raise ToolError(f"frames must be 1 to {STILLS} frame numbers from 1, got {frames}")
    stage = folder.parent
    out, log = stage / "stills" / shot, stage / "stills" / f"{shot}.log"
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    listed = ",".join(map(str, wanted))
    with open(log, "w") as f:
        assets = assets_of(folder)
        code = render_shot(folder, entry, quality, out, listed, assets, stage / "shader-cache", f)
    if code != 0:
        raise ToolError(f"shot {shot}: Blender exited with {code}\n{_tail(log)}")
    paths = [out / f"frame_{n:04d}.png" for n in wanted]
    if missing := [n for n, p in zip(wanted, paths, strict=True) if not p.is_file()]:
        said = "no frames" if len(missing) == len(wanted) else f"no frame {missing}"
        raise ToolError(f"shot {shot} wrote {said}\n{_tail(log)}")
    sheet = stage / "stills" / f"{shot}.png"
    tiles = [(p, f"{shot} frame {n}") for n, p in zip(wanted, paths, strict=True)]
    contact_sheet(tiles, sheet, spec["width"], spec["height"])
    return [Image(path=sheet), str(sheet)]


if __name__ == "__main__":
    if sys.argv[1:2] == ["--job"]:
        run_job(Path(sys.argv[2]))
    else:
        mcp.run("stdio")
