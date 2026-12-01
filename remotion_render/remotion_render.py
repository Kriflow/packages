"""The Remotion render connector: a stdio MCP server wrapping `remotion render` (ADR 0015), the
Remotion CLI the project itself installed (`node_modules/.bin/remotion`).

`remotion_render` starts one render per idempotency key and answers with a long job;
`remotion_render_status` reports its progress, parsed from the CLI's `Rendered n/N` and
`Encoded n/N` lines. The render runs in a detached process (`--job <file>`) so it outlives the
MCP session; its state, CLI log and input props live beside the output as hidden files. On a GPU
it runs as steps (bundle once, then chunks of frames, each in a fresh browser, then one join),
since one long-lived tab runs out of WebGL contexts.

The composition receives the script as input props: `{"script": <text>, "scriptPath": <path>,
...props}`, read with `getInputProps()`. On success the video gets a markdown sidecar,
`<output>.md`, with frontmatter (type video, world, run, stage, created) and a body that names
the source script, so the graph sees it, and the template's git commit when it has one. An mp4
also gets contact sheets beside it, `<stem>.contact_1.png`, `_2`, ...: a frame every 2 s, 6
across and 5 down (60 s a sheet), each labelled with its time. Making them never fails a render,
but a render that made none says so and why, in its answer's message and its sidecar.

`stills` renders chosen frames of a composition and answers with them as images (and one
labelled sheet of them all past 4 frames): what a Build Session (remotion_build's) looks at to
check its work. It draws in software with Chrome Headless Shell, so it never waits for the GPU.

Its `project` is a folder Kriflow gives as a full path: the world's Template a direct render
stage names (ADR 0028), which the core resolves and checks, or a Build Session's build folder.

It is a Connector Package (ADR 0019): `kriflow-connector.toml` beside it is everything Kriflow
knows of it. Its install step puts the Remotion CLI and the Chrome Headless Shell it downloads in
`node_modules/` here (ADR 0026), and every render uses that browser. It runs in the connector
sandbox (ADR 0021), which also holds the code a render executes, a Template's or a coding
session's (`remotion.config.ts`, `node_modules`): it reads only this folder, the world's Remotion
Templates and the run's files, writes only its stage's folder, and reaches no host but its own
loopback, so a render never installs or downloads; a project brings its `node_modules`, fonts and
images, which a Template's prepare command installs.
"""

import fcntl
import io
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.utilities.types import Image

POLL = "remotion_render_status"
CONCURRENCY = "SWARMIFY_RENDER_CONCURRENCY"
TAIL = 40
_STEP = re.compile(r"^(Rendered|Encoded) (\d+)/(\d+)", re.M)
_CHUNK = re.compile(r"^Chunk \d+-\d+: (\d+)/(\d+) frames done$", re.M)
CHUNK = 600
"""Frames each GPU render process draws before a fresh browser takes over: one tab rendering a
project that mounts a new 3D canvas per shot failed at frame 1661 creating a WebGL context."""
BROWSERS = Path(__file__).parent / "node_modules" / ".remotion"
CLI = Path("node_modules") / ".bin" / "remotion"
FINAL = "final.txt"
"""A build's word that it finished its own export: the file's path in the project, one line.
That file is then the video, copied unchanged, and no render runs."""
DEV = Path("/dev")
GPU = ("nvidia0", "dri/renderD*")
"""A GPU the sandbox handed this process (its Manifest's `permissions.gpu`): NVIDIA's, or any
driver's DRM render node."""
PACKAGE = "remotion_render"
WAITING = "Waiting for the GPU"
GRACE = 5.0
"""Seconds a cancelled job has to stop on SIGTERM before it is killed."""
STILLS = 24
"""The most frames one `stills` call renders."""
STILLS_LIMIT = 300.0
"""Seconds one `stills` call may take, bundle and every frame together."""
CELL = 320
"""The width of one frame on a sheet, in pixels."""
EVERY = 2.0
"""Seconds between the frames of a contact sheet."""
COLUMNS, ROWS = 6, 5
"""A contact sheet's grid: 30 frames, 60 s of video."""
"""The Remotion CLI in a project, which its `npm ci` installs."""
"""Where the install step's `remotion browser ensure` put Chrome Headless Shell."""

mcp = MCPServer("remotion_render")


def _now() -> str:
    return datetime.now(UTC).isoformat()


def project_folder(project: str) -> Path:
    """The project folder, which Kriflow gives as a full path: a world's Template it resolved
    from the stage's `project`, or a build folder of the run."""
    path = Path(project)
    if not path.is_absolute():
        raise ToolError(f"project must be a folder's full path, got {project!r}")
    return path


def _commit(folder: Path) -> str | None:
    try:
        git = subprocess.run(
            ["git", "-C", str(folder), "rev-parse", "HEAD"], capture_output=True, text=True
        )
    except OSError:  # no git, as in a slim image
        return None
    return git.stdout.strip() if git.returncode == 0 else None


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
    """Progress from the CLI log: rendering frames is the first 90 percent, encoding the rest.
    A render in chunks counts frames done over the whole range, after its last chunk line."""
    if log.rstrip().endswith(WAITING):
        value, _ = progress(log.rstrip().removesuffix(WAITING))
        return value, "waiting for the GPU"
    if chunks := list(_CHUNK.finditer(log)):
        before, whole = int(chunks[-1][1]), int(chunks[-1][2])
        steps = _STEP.findall(log, chunks[-1].end())
        word, done, total = steps[-1] if steps else ("Rendered", "0", "0")
        frames = min(before + int(done if word == "Rendered" else total), whole)
        return round(0.9 * frames / max(whole, 1), 3), f"rendered {frames}/{whole} frames"
    steps = _STEP.findall(log)
    if not steps:
        return 0.0, "starting the render"
    word, done, total = steps[-1]
    share = min(int(done) / max(int(total), 1), 1.0)
    value = 0.9 * share if word == "Rendered" else 0.9 + 0.1 * share
    return round(value, 3), f"{word.lower()} {done}/{total} frames"


def _tail(log: Path) -> str:
    text = log.read_text(errors="replace") if log.exists() else ""
    return "\n".join(text.strip().splitlines()[-TAIL:])


def _fixable(said: str) -> ToolError:
    """A refusal the build's own session can fix: Kriflow sends `said` back to it once, then
    calls again (Kriflow/kriflow#651)."""
    return ToolError(f"fixable: {said}")


def _final(folder: Path, output: Path) -> Path | None:
    """The file the project at `folder` declares final (FINAL), else None. Raises ToolError,
    marked fixable by the build (Kriflow/kriflow#651), for a declared file that is not there,
    leaves the project, is not the output's kind or is stale: an asset of public/ changed after
    it, or code of src/ after final.txt."""
    declared = folder / FINAL
    # a link (symbolic, or a hard link: a second name) would be read with this connector's
    # rights, not the session's, and echoed below or delivered
    if declared.is_symlink() or (declared.is_file() and declared.stat().st_nlink > 1):
        raise _fixable(f"{FINAL} is a link: write the export's path in a plain {FINAL}")
    if not declared.is_file():
        return None
    named = declared.read_text().strip()
    said = named.partition("\n")[0][:120]  # what an error repeats of it: one short line
    found = (folder / named).resolve()
    if not found.is_relative_to(folder.resolve()):
        raise _fixable(f"{FINAL} names {said}, outside the project")
    if not named or not found.is_file():
        raise _fixable(f"{FINAL} names {said or 'nothing'}: no file of the project")
    if found.suffix != output.suffix:
        raise _fixable(f"{FINAL} names {said}: the stage delivers an {output.suffix} file")
    if found.stat().st_nlink > 1:
        raise _fixable(f"{FINAL} names {said}, a hard link: export to a file of its own")
    # Freshness counts only what feeds the picture: Remotion's code (src/) and assets (public/),
    # the export and its own sidecar aside. A finish session writes its report, work files and
    # the composition that plays the export after it, then final.txt; none of those is an input.
    # An asset changed after the export means the export is not of this build's inputs. Code
    # changed after final.txt means the declaration is the last build's: a revision starts from
    # a copy of it, mtimes kept, final.txt and all.
    # So src/ edited after the export but before final.txt is trusted as the playback
    # composition: rewriting final.txt declares the export current against src/.
    # ponytail: root config (package.json, remotion.config.ts) and assets src/ imports from
    # other root folders (assets/) are not counted; count every project file but the session's
    # own outputs when a revision changes the picture through them alone.
    sidecar = found.with_name(found.name + ".json")
    bound = {"public": (found, "it"), "src": (declared, FINAL)}
    for top, (mark, name) in bound.items():
        # os.walk follows a root that is a link: listing one would show this connector's view
        # of another folder, and echo a name from it below
        if (folder / top).is_symlink():
            raise _fixable(f"{top}/ is a link: make it a folder of the project")
        than = mark.stat().st_mtime_ns
        for path in _files(folder / top):
            if path.resolve() not in (found, sidecar) and _newer(path, than):
                raise _fixable(
                    f"{FINAL} names {said}, but {path.relative_to(folder)} changed after "
                    f"{name}: export again, or delete {FINAL} to have the composition rendered"
                )
    return found


def _files(folder: Path) -> Iterator[Path]:
    """Every file under `folder` but node_modules/."""
    for top, dirs, names in os.walk(folder):
        dirs[:] = [d for d in dirs if d != "node_modules"]
        yield from (Path(top) / n for n in names)


def _newer(path: Path, than: int) -> bool:
    return path.is_file() and path.stat().st_mtime_ns > than


def _flag(name: str, value: str) -> str:
    if not value or value.startswith("-"):
        raise ToolError(f"{name} must be a plain value, got {value!r}")
    return value


@mcp.tool(description="Render a script artifact to a video with the Remotion CLI. Long job.")
def remotion_render(
    idempotency_key: str,
    output_path: str,
    project: str,
    composition: str,
    entry: str = "src/index.ts",
    codec: str = "h264",
    frames: str | int = "",
    input_path: str = "",
    props: dict[str, Any] | None = None,
    frontmatter: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """`project` is the Remotion project folder, a full path;
    `entry` its entry point relative to it, and `frames` an optional range like `0-29`. A second
    call with the same key returns the same job unless it failed or its process died, which
    starts it again."""
    if not input_path:
        raise ToolError("the render stage needs an `input`: the script artifact to render")
    output, script = Path(output_path), Path(input_path)
    folder = project_folder(project)
    if not script.is_file():
        raise ToolError(f"the script {script} does not exist")
    if not folder.is_dir():
        raise ToolError(f"the Remotion project {folder} does not exist")
    final = _final(folder, output)
    if final and frames:
        raise ToolError(
            f"{FINAL} declares the finished video, so a range of frames cannot be rendered:"
            f" call without `frames`, or delete {FINAL} to have the composition rendered"
        )
    job = _hidden(output, "job.json")
    answer = {"job_id": str(job), "poll": POLL, "progress": 0}
    if job.exists():
        state = _read(job)
        running = state["status"] == "running" and alive(state["pid"])
        if state["key"] == idempotency_key and (state["status"] == "done" or running):
            return {**answer, "message": "render already started"}
    # the project's own CLI: npx, which would find the same one, cannot in the sandbox on macOS
    argv = [str(folder / CLI), "render", _flag("entry", entry)]
    argv += [_flag("composition", composition), str(output)]
    argv += [f"--props={_hidden(output, 'props.json')}", f"--codec={_flag('codec', codec)}"]
    if frames:
        argv.append(f"--frames={_flag('frames', str(frames))}")
    # Tabs rendering at once. Unset, Remotion uses half the CPUs; with no GPU (Docker) a 3D
    # scene renders in software and that many tabs run out of memory (spike 2026-10-30). On the
    # GPU the browser flags fix it at one tab, and the Setting does not apply: the job renders
    # there in chunks (_chunked), from these arguments.
    browser = _browser()
    tabs = os.environ.get(CONCURRENCY)
    if tabs and not any(a.startswith("--concurrency=") for a in browser):
        argv.append(f"--concurrency={_flag('concurrency', tabs)}")
    argv += browser
    output.parent.mkdir(parents=True, exist_ok=True)
    output.unlink(missing_ok=True)
    _hidden(output, "props.json").write_text(
        json.dumps({**(props or {}), "script": script.read_text(), "scriptPath": str(script)})
    )
    state = {
        "key": idempotency_key,
        "status": "running",
        "argv": argv,
        "project": str(folder),
        "input": str(script),
        "output": str(output),
        "log": str(_hidden(output, "log")),
        "composition": composition,
        # ponytail: only mp4 codecs render in chunks, the ones whose audio joins as AAC
        "chunks": "--gl=angle-egl" in browser and codec in ("h264", "h265"),
        "frontmatter": frontmatter or {},
        "final": str(final) if final else None,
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
    # ponytail: read-then-write, so a job that finishes in the microseconds between could still
    # be overwritten; a lock file closes it if a real render ever ends that fast.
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


@mcp.tool(description="Poll a Remotion render started by remotion_render; cancel: true stops it.")
def remotion_render_status(job_id: str, cancel: bool = False) -> dict[str, Any]:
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
        sheets, why = state.get("contact_sheets", []), state.get("no_sheets", "")
        message = f"rendered, with {len(sheets)} contact sheets" if sheets else "rendered"
        return {
            "status": "done",
            "progress": 1,
            "message": f"rendered, but made no contact sheets: {why}" if why else message,
            "output": state["output"],
            "sidecar": state["sidecar"],
            "bytes": state["bytes"],
            "contact_sheets": sheets,
        }
    if state["status"] == "running" and not alive(state["pid"]):
        state = _read(job)  # it may have finished between the two reads
        if state["status"] == "running":
            state = {**state, "status": "failed", "error": "the render process died"}
            _write(job, state)
    if state["status"] == "failed":
        return {"status": "failed", "error": f"{state['error']}\n{_tail(Path(state['log']))}"}
    value, message = progress(Path(state["log"]).read_text() if Path(state["log"]).exists() else "")
    return {"status": "running", "progress": value, "message": message}


def _sidecar(
    state: dict[str, Any], size: int, sheets: tuple[Path, ...] = (), why: str = ""
) -> Path:
    output, script = Path(state["output"]), Path(state["input"])
    fields: dict[str, Any] = {
        "type": "video",
        **state["frontmatter"],
        "created": _now(),
        "author": "remotion_render",
        "file": output.name,
        "source": script.name,
        "composition": state["composition"],
        "bytes": size,
    }
    if commit := _commit(Path(state["project"])):
        fields["commit"] = commit
    head = "\n".join(f"{k}: {json.dumps(v)}" for k, v in fields.items())
    body = (
        f"# {output.name}\n\nVideo rendered by Remotion from the script `{script.name}` with"
        f" composition `{state['composition']}`, {size} bytes.\n"
    )
    if final := state.get("final"):
        made = Path(final).relative_to(Path(state["project"]).resolve())
        body = (
            f"# {output.name}\n\nVideo finished by its build, `{made}`, delivered unchanged"
            f" (the script `{script.name}`), {size} bytes.\n"
        )
    if sheets:
        names = ", ".join(f"`{p.name}`" for p in sheets)
        body += (
            f"\nContact sheets beside it, a frame every {EVERY:.0f} s, {COLUMNS} across and"
            f" {ROWS} down, each labelled with its time: {names}.\n"
        )
    if why:
        body += f"\nNo contact sheets were made: {why}.\n"
    path = output.with_name(output.name + ".md")
    path.write_text(f"---\n{head}\n---\n\n{body}")
    return path


def _free_port() -> int:
    """Remotion's own port probe misses a server listening on IPv6 only and then renders that
    server's page; a port the OS just handed out is free on both."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _browser() -> list[str]:
    """The browser a render uses: Chrome for Testing drawing on the GPU (ANGLE on EGL) when the
    sandbox handed this process one and the install step downloaded it, else Chrome Headless
    Shell, which draws 3D in software, about 10x slower (measured 2026-11-03), else Remotion's
    own lookup, which fails offline. On the GPU it renders one tab at a time: tabs sharing ANGLE
    on EGL sometimes captured a frame of a new 3D canvas before it was drawn, a black or garbled
    frame at random cuts (four tabs, 2026-11-04), while one tab gave the same clean frames on
    every run, at 5.8 frames a second."""
    gpu = any(p.exists() for pattern in GPU for p in DEV.glob(pattern))
    tested = [p for p in BROWSERS.glob("chrome-for-testing/*/*/chrome") if p.is_file()]
    if gpu and tested:
        flags = ["--chrome-mode=chrome-for-testing", "--gl=angle-egl", "--concurrency=1"]
        return [f"--browser-executable={tested[0]}", *flags]
    return [f"--browser-executable={shell}"] if (shell := _shell()) else []


def _shell() -> str | None:
    """Chrome Headless Shell: the one the install step downloaded beside it, else one on PATH,
    else None. The binary is chrome-headless-shell, or headless_shell on Linux arm64."""
    names = ("chrome-headless-shell", "headless_shell")
    found = [p for p in BROWSERS.rglob("*") if p.name in names and p.is_file()]
    return str(found[0]) if found else shutil.which("chrome-headless-shell")


def _run(name: str, argv: list[str], project: Path, log: Any, timeout: float | None = None) -> str:
    """One CLI process, its output appended to the job's log and returned; RuntimeError when it
    fails or outlasts `timeout` seconds, naming the step."""
    log.write(f"$ {' '.join(argv)}\n")
    log.flush()
    start = Path(log.name).stat().st_size
    try:
        code = subprocess.run(
            argv, cwd=project, stdout=log, stderr=subprocess.STDOUT, timeout=timeout
        ).returncode
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"{name} ran past its time limit") from exc
    except OSError as exc:
        raise RuntimeError(f"could not start {name}: {exc}") from exc
    if code != 0:
        raise RuntimeError(f"{name} exited with {code}")
    return Path(log.name).read_bytes()[start:].decode(errors="replace")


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


def _frames(frames: str, composition: str, listed: Any) -> tuple[int, int]:
    """The first and last frame to render: the `frames` param's, else the composition's whole
    length, which `listed()` reads from `remotion compositions`' table (the CLI has no JSON)."""
    given = re.fullmatch(r"(\d+)(?:-(\d*))?", frames)
    if frames and not given:
        raise RuntimeError(f"frames must be a range like 0-29, got {frames!r}")
    if given and (given[2] or given.lastindex == 1):
        return int(given[1]), int(given[2] or given[1])
    row = re.search(rf"^{re.escape(composition)}\s.*?(\d+) \([\d.]+ sec\)\s*$", listed(), re.M)
    if not row:
        raise RuntimeError(f"remotion compositions listed no frame count for {composition}")
    return int(given[1]) if given else 0, int(row[1]) - 1


def _chunked(state: dict[str, Any], log: Any) -> None:
    """A GPU render as steps, each a fresh CLI process: bundle once; read the frame count; render
    CHUNK frames at a time from the bundle, each chunk writing its audio to a WAV of its own
    (`--separate-audio-to`, silent when the composition has none) so no process draws the whole
    length; then one `remotion ffmpeg` joins the parts and their audio. The hidden folders go
    either way."""
    output, project = Path(state["output"]), Path(state["project"])
    cli, entry, composition = state["argv"][0], state["argv"][2], state["argv"][3]
    flags = [a for a in state["argv"][5:] if not a.startswith("--frames=")]
    frames = next((a.split("=", 1)[1] for a in state["argv"] if a.startswith("--frames=")), "")
    bundle, parts = _hidden(output, "bundle"), _hidden(output, "parts")
    for folder in (bundle, parts):
        shutil.rmtree(folder, ignore_errors=True)
    parts.mkdir()
    try:
        _run("remotion bundle", [cli, "bundle", entry, f"--out-dir={bundle}"], project, log)
        port = f"--port={_free_port()}"
        listing = [cli, "compositions", str(bundle), *flags, port]
        first, last = _frames(
            frames, composition, lambda: _run("remotion compositions", listing, project, log)
        )
        starts = range(first, last + 1, CHUNK)
        for n, start in enumerate(starts):
            end = min(start + CHUNK - 1, last)
            log.write(f"Chunk {start}-{end}: {start - first}/{last - first + 1} frames done\n")
            argv = [cli, "render", str(bundle), composition, str(parts / f"{n}.mp4"), *flags]
            argv += [f"--frames={start}-{end}", f"--separate-audio-to={parts / f'{n}.wav'}"]
            argv.append(f"--port={_free_port()}")
            with _gpu(log):
                _run(f"remotion render of frames {start}-{end}", argv, project, log)
        log.write(f"Chunk {first}-{last}: {last - first + 1}/{last - first + 1} frames done\n")
        (parts / "video.txt").write_text("".join(f"file '{n}.mp4'\n" for n in range(len(starts))))
        (parts / "audio.txt").write_text("".join(f"file '{n}.wav'\n" for n in range(len(starts))))
        concat = ["-f", "concat", "-i"]
        join = [cli, "ffmpeg", "-hide_banner", "-y", *concat, str(parts / "video.txt")]
        join += [*concat, str(parts / "audio.txt"), "-map", "0:v", "-map", "1:a", "-c:v", "copy"]
        join += ["-c:a", "aac", "-b:a", "320k", "-movflags", "+faststart", str(output)]
        _run("remotion ffmpeg", join, project, log)
    finally:
        for folder in (bundle, parts):
            shutil.rmtree(folder, ignore_errors=True)


def run_job(job: Path) -> None:
    """The detached render: run the CLI (on a GPU, in chunks), then record done (with a sidecar)
    or failed. It never installs, which the sandbox has no network for: a project without
    `node_modules` or a render without Chrome Headless Shell fails saying what to do."""
    state = _read(job)
    output = Path(state["output"])
    project = Path(state["project"])
    render = [*state["argv"], f"--port={_free_port()}"]
    code = 0
    with open(state["log"], "w") as log:
        if state.get("final"):  # the build's own export: delivered as it is, never rendered
            try:  # checked again: the project may have changed since the call
                final = _final(project, output)
                if final is None:
                    raise _fixable(f"{FINAL} is gone")
                shutil.copyfile(final, output)
            except (OSError, ToolError) as exc:
                code, state["error"] = -1, f"could not deliver {state['final']}: {exc}"
        elif not (project / CLI).is_file():
            code, state["error"] = -1, f"{project} has no node_modules: run npm ci there"
        elif not any(a.startswith("--browser-executable=") for a in render):
            code, state["error"] = -1, "no Chrome Headless Shell: reinstall remotion_render"
        elif state.get("chunks"):
            try:
                _chunked(state, log)
            except RuntimeError as exc:
                code, state["error"] = -1, str(exc)
        else:
            try:
                ran = subprocess.run(render, cwd=project, stdout=log, stderr=subprocess.STDOUT)
                code = ran.returncode
            except OSError as exc:
                code, state["error"] = -1, f"could not start remotion render: {exc}"
            if code != 0:
                state.setdefault("error", f"remotion render exited with {code}")
    if code == 0 and output.is_file() and output.stat().st_size > 0:
        size = output.stat().st_size
        sheets, why = contact_sheets(state) if output.suffix == ".mp4" else ([], "")
        sidecar = _sidecar(state, size, tuple(sheets), why)
        state = {**state, "status": "done", "bytes": size, "sidecar": str(sidecar)}
        state |= {"contact_sheets": [p.name for p in sheets], "no_sheets": why}
    else:
        state = {"error": "remotion render wrote no video", **state, "status": "failed"}
    _write(job, {**state, "ended": _now()})


# Sheets: Remotion's bundled ffmpeg has no fps, tile or drawtext filter (4.0.538: scale, crop and
# a few more), so it only decodes; Pillow, in this package's environment, lays the frames out.


def sheet(tiles: list[tuple[Any, str]], to: Path, columns: int) -> None:
    """Pictures (Pillow images or image paths) in rows of `columns`, each CELL wide under its
    label. Pillow is imported here, the one place that needs it."""
    from PIL import Image as Picture
    from PIL import ImageDraw, ImageFont

    pictures = [Picture.open(t) if isinstance(t, Path) else t for t, _ in tiles]
    w, h = pictures[0].size
    h, w, label = max(1, round(h * CELL / w)), CELL, 24
    cols = min(len(tiles), columns)
    rows = -(-len(tiles) // cols)
    out = Picture.new("RGB", (cols * w, rows * (h + label)), "black")
    draw, font = ImageDraw.Draw(out), ImageFont.load_default(size=16)
    for i, (picture, (_, text)) in enumerate(zip(pictures, tiles, strict=True)):
        x, y = (i % cols) * w, (i // cols) * (h + label)
        out.paste(picture.convert("RGB").resize((w, h)), (x, y + label))
        draw.text((x + 6, y + 4), text, fill="white", font=font)
    out.save(to)


def _clock(seconds: float) -> str:
    return f"{int(seconds) // 60}:{int(seconds) % 60:02d}"


PNG = b"\x89PNG\r\n\x1a\n"


def _pngs(stream: IO[bytes]) -> Iterator[bytes]:
    """The PNG files one after another in `stream`, each whole: its signature, then chunks
    (length, type, data, CRC) up to IEND. Bytes before a signature are skipped: the Remotion
    CLI writes to stdout before its ffmpeg does (4.0.538's version check, warning of a package
    such as zod at another version than it requires, puts blank lines there), and read as a
    PNG they made every frame after them unreadable (Kriflow/kriflow#645)."""
    while True:
        head = stream.read(8)
        while head != PNG:
            if not (more := stream.read(1)):
                return
            head = head[1:] + more
        png = [head]
        while True:
            size_type = stream.read(8)
            if len(size_type) < 8:
                return
            data = stream.read(int.from_bytes(size_type[:4]) + 4)
            png += [size_type, data]
            if size_type[4:] == b"IEND":
                break
        yield b"".join(png)


def contact_sheets(state: dict[str, Any]) -> tuple[list[Path], str]:
    """The video's contact sheets, `<stem>.contact_<n>.png` beside it, made with the project's
    `remotion ffmpeg` decoding it to raw frames at CELL wide, a frame kept every EVERY seconds,
    and why there are none, when there are none. Any failure is logged and makes none: the
    render stands."""
    from PIL import Image as Picture

    video, project = Path(state["output"]), Path(state["project"])
    cli = str(project / CLI)
    for old in video.parent.glob(f"{video.stem}.contact_*.png"):
        old.unlink()
    made: list[Path] = []
    with open(state["log"], "a") as log:
        try:
            probe = subprocess.run(
                [cli, "ffmpeg", "-hide_banner", "-i", str(video)],
                cwd=project, capture_output=True, text=True, timeout=60,
            )  # fmt: skip
            stream = re.search(r"Video: .*?(\d{2,5})x(\d{2,5}).*?([\d.]+) fps", probe.stderr)
            if not stream:
                raise RuntimeError(f"ffmpeg named no video stream:\n{probe.stderr[-800:]}")
            width, height, fps = int(stream[1]), int(stream[2]), float(stream[3])
            h = max(2, round(height * CELL / width / 2) * 2)
            step = max(1, round(EVERY * fps))
            # no rawvideo muxer in it: every frame as a small PNG down a pipe, split here
            argv = [cli, "ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(video)]
            argv += ["-vf", f"scale={CELL}:{h}", "-f", "image2pipe", "-c:v", "png"]
            argv += ["-compression_level", "1", "pipe:1"]
            log.write(f"$ {' '.join(argv)}\n")
            log.flush()
            decode = subprocess.Popen(argv, cwd=project, stdout=subprocess.PIPE, stderr=log)
            assert decode.stdout is not None
            tiles: list[tuple[Any, str]] = []

            def flush() -> None:
                made.append(video.with_name(f"{video.stem}.contact_{len(made) + 1}.png"))
                sheet(tiles, made[-1], COLUMNS)
                tiles.clear()

            for n, png in enumerate(_pngs(decode.stdout)):
                if n % step == 0:
                    tiles.append((Picture.open(io.BytesIO(png)), _clock(n / fps)))
                    if len(tiles) == COLUMNS * ROWS:
                        flush()
            if decode.wait() != 0:
                raise RuntimeError(f"remotion ffmpeg exited with {decode.returncode}")
            if tiles:
                flush()
            if not made:
                raise RuntimeError("the decode gave no frames")
            log.write(f"Contact sheets: {', '.join(p.name for p in made)}\n")
        except Exception as exc:  # noqa: BLE001, a sheet is never worth the render
            log.write(f"No contact sheets: {exc}\n")
            for p in made:
                p.unlink(missing_ok=True)
            return [], (str(exc).splitlines() or [type(exc).__name__])[0].rstrip(".:")
    return made, ""


# Stills


@mcp.tool(
    description="Render chosen frames of a Remotion composition and return them as images, plus"
    " one labelled sheet of them all when more than 4. Draws in software; never waits for the GPU."
)
def stills(
    project: str,
    frames: list[int],
    composition: str = "Main",
    input_path: str = "",
    props: dict[str, Any] | None = None,
    scale: float = 0.5,
    entry: str = "src/index.ts",
) -> list[Image | str]:
    """`project` is the Remotion project folder, a full path (a build's folder: the frames go in
    `stills/<composition>/` beside it, in the stage's folder, the sheet at
    `stills/<composition>.jpeg`); `frames` frame numbers from 0, at most STILLS; `input_path` the
    script, which with `props` makes the input props as a render's (`{...props, script,
    scriptPath}`); `scale` of the composition's size, 0.5 by default."""
    folder = project_folder(project)
    if not (folder / CLI).is_file():
        raise ToolError(f"{folder} has no node_modules: install the project first")
    wanted = sorted(set(frames))
    if not wanted or wanted[0] < 0 or len(wanted) > STILLS:
        raise ToolError(f"frames must be 1 to {STILLS} frame numbers from 0, got {frames}")
    if not 0 < scale <= 2:
        raise ToolError(f"scale must be above 0 and at most 2, got {scale}")
    if not (shell := _shell()):
        raise ToolError("no Chrome Headless Shell: reinstall remotion_render")
    given = dict(props or {})
    if input_path:
        if not (script := Path(input_path)).is_file():
            raise ToolError(f"the script {script} does not exist")
        given |= {"script": script.read_text(), "scriptPath": str(script)}
    name = _flag("composition", composition)
    place = folder.parent / "stills"
    out, log_path = place / name, place / f"{name}.log"
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    (out / "props.json").write_text(json.dumps(given))
    cli, bundle, end = str(folder / CLI), out / "bundle", time.monotonic() + STILLS_LIMIT
    paths = [out / f"{n:05d}.jpeg" for n in wanted]
    try:
        with open(log_path, "w") as log:
            argv = [cli, "bundle", _flag("entry", entry), f"--out-dir={bundle}"]
            _run("remotion bundle", argv, folder, log, end - time.monotonic())
            for n, path in zip(wanted, paths, strict=True):
                argv = [cli, "still", str(bundle), name, str(path), f"--frame={n}"]
                argv += [f"--props={out / 'props.json'}", f"--scale={scale}"]
                argv += ["--image-format=jpeg", f"--port={_free_port()}"]
                argv.append(f"--browser-executable={shell}")
                _run(f"remotion still of frame {n}", argv, folder, log, end - time.monotonic())
    except RuntimeError as exc:
        raise ToolError(f"{exc}\n{_tail(log_path)}") from exc
    finally:
        shutil.rmtree(bundle, ignore_errors=True)
    if missing := [n for n, p in zip(wanted, paths, strict=True) if not p.is_file()]:
        raise ToolError(f"remotion still wrote no frame {missing}\n{_tail(log_path)}")
    answer: list[Image | str] = [Image(path=p) for p in paths]
    said = ", ".join(f"frame {n}: {p}" for n, p in zip(wanted, paths, strict=True))
    if len(paths) > 4:
        whole = place / f"{name}.jpeg"
        sheet([(p, f"frame {n}") for n, p in zip(wanted, paths, strict=True)], whole, 4)
        answer.append(Image(path=whole))
        said += f"; all of them on one sheet, in that order, labelled: {whole}"
    return [*answer, f"{name} at scale {scale}, in order: {said}"]


if __name__ == "__main__":
    if sys.argv[1:2] == ["--job"]:
        run_job(Path(sys.argv[2]))
    else:
        mcp.run("stdio")
