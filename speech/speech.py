"""The speech connector: a stdio MCP server that voices a script, one take per scene, and writes
the word timings and cut points a voice-first video is edited on (ADR 0015).

Engines are speech services outside the core (ADR 0019) speaking OpenAI's `/v1/audio/speech`,
listed in order in `SPEECH_ENDPOINTS`. A run tries them in that order; when one fails, the whole
run is redone on the next, so one video never mixes two voices. Word times come with the speech
when the engine offers Kokoro-FastAPI's `/dev/captioned_speech`, else from the engine's
`/v1/align`; either way they are matched back to the script, whose spelling wins.

A take is voiced line by line, a long line in parts (`parts`), since Chatterbox stops generating
at about 33 s, and every part is heard back by Whisper (an engine's `/v1/align`, `hearing`): one
it did not say whole is voiced again with the next seed, and the parts join on silence into the
scene's take.

A world's voices are its `voices/` Owned Folder, clips voices.json describes (`catalog`): the
connector answers its `script` type for that world with a `voice` to choose from
(`speech_types`), and voices each script in the voice its stage or the script names: an engine
that cannot speak that voice is passed over, never heard in another (`_speaker`). An engine out
of GPU memory has its models unloaded and is asked again, in the same voice, after OOM_WAITS; still
out of memory, the stage fails (`_post`).

`speed` (params.speed) paces the speech: each line's sound is played that many times as fast at
the same pitch (`tempo`, ffmpeg's atempo), its word times scaled with it; the pauses stay as the
script says. Neither engine takes a pace of its own (Chatterbox Turbo has none), so it is done here,
the same for every engine.
Only this connector gives `voices/` a meaning; to the core the schema is opaque.

It is a Connector Package (ADR 0019): `kriflow-connector.toml` beside it is everything Kriflow
knows of it, including the engines as a Setting and a Service whose health the core polls.

An engine `SPEECH_GPU_ENGINES` lists runs on the GPU the renders share: all of a run's requests to
it hold one Slot of the gpu Resource (Kriflow ADR 0030), and before letting it go the connector
asks the engine to drop its models (`POST /unload`), so a render that takes the Slot next gets
the video memory too (Kriflow/kriflow#515).
"""

import base64
import contextlib
import difflib
import fcntl
import io
import json
import math
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
import tomllib
import wave
from array import array
from collections.abc import Callable, Iterator
from decimal import Decimal
from itertools import accumulate
from pathlib import Path
from typing import IO, Any

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

MANIFEST: dict[str, Any] = tomllib.loads(
    (Path(__file__).parent / "kriflow-connector.toml").read_text()
)
SCRIPT: dict[str, Any] = MANIFEST["types"]["script"]
"""The `script` type the Manifest declares (issue 133): a stage that writes its input promises it
with `output_type: script`. `parse_script` is the strict check of what arrives."""

DEFAULT_ENDPOINTS = "http://localhost:8881,http://localhost:8880"
DEFAULT_GPU_ENGINES = "http://localhost:8881,http://chatterbox:8881,http://chatterbox-gpu:8881"
"""Chatterbox's URLs: the engines on the GPU unless the Setting says otherwise."""
PACKAGE = "speech"
WAITING = "Waiting for the GPU"
PAUSE = 0.3
"""Seconds after a line when the script does not say."""
WINDOW = 0.01
"""A cut is checked for silence over a window this long."""
SILENCE = 0.02
"""RMS (of full scale, about -34 dBFS) under which that window counts as silence."""
# ponytail: one fixed threshold; per-engine noise floors if a quiet join gets flagged.
LEAD_IN, TAIL = 0.05, 0.15
"""Seconds kept before a part's first sound and after its last."""
MAX_WORDS = 50
"""The most words an engine is asked to voice at once, about 20 s of speech: Chatterbox stops
generating at about 33 s, so a longer line goes in parts split at sentences, then clauses."""
INNER = 0.2
"""Seconds of silence between two parts of one line, beside the LEAD_IN and TAIL each keeps."""
COVERAGE, FLOOR, END_SLACK = 0.95, 0.7, 1.5
"""A part is said whole when Whisper heard COVERAGE of its words, two of its last three among
them, the last heard ending within END_SLACK seconds of its last sound (Whisper's end times run
early at a sentence's end). It is cut off when it misses that end, or Whisper heard under FLOOR
of its words: only a cut-off fails the stage; a part between FLOOR and COVERAGE is kept with a
warning, since what Whisper writes differs from a script in more ways than a take cut short."""

_ID = re.compile(r"^[A-Za-z0-9_-]{1,60}$")
_FENCE = re.compile(r"```json[ \t]*\n(.*?)\n```", re.S)
_FRONTMATTER = re.compile(r"\A---\n.*?\n---\n", re.S)

mcp = MCPServer("speech")


def endpoints() -> list[str]:
    raw = os.environ.get("SPEECH_ENDPOINTS") or DEFAULT_ENDPOINTS
    return [e.strip().rstrip("/") for e in raw.split(",") if e.strip()]


def gpu_engines() -> set[str]:
    raw = os.environ.get("SPEECH_GPU_ENGINES", DEFAULT_GPU_ENGINES)
    return {e.strip().rstrip("/") for e in raw.split(",") if e.strip()}


def _waits() -> None:
    print(WAITING, file=sys.stderr, flush=True)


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


@contextlib.contextmanager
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


@contextlib.contextmanager
def _gpu(http: httpx.Client, base: str, on_gpu: bool) -> Iterator[None]:
    """For an engine `on_gpu`, a gpu Slot held around all its requests, and its models dropped
    (`POST /unload`) before the Slot is let go: a resident model outside the lock left a render
    holding it about 1 of 8 GB (Kriflow/kriflow#515). An engine without /unload is left to its
    own idle unload."""
    if not on_gpu:
        yield
        return
    with _slot("gpu", _waits):
        try:
            yield
        finally:
            with contextlib.suppress(httpx.HTTPError):
                http.post(f"{base}/unload", timeout=60)


VOICES = "voices"
"""The world's Owned Folder (its Manifest's `[[owned_folders]]`) holding its voices: the clips,
and voices.json describing them."""
CLIP_SECONDS = (5.0, 10.0)
"""The length of a reference clip Chatterbox clones from (README, Voices)."""
FULL_CLIP_SECONDS = (5.0, 40.0)
"""The length of a described voice's clip when its options pick the full Chatterbox model."""
OPTIONS: dict[str, tuple[float, float, bool]] = {
    "exaggeration": (0.25, 2.0, True),
    "cfg_weight": (0.0, 1.0, False),
    "temperature": (0.05, 2.0, True),
}
"""A voice's numeric delivery options: (low, high, whether low itself is allowed). cfg_weight 0
crashes chatterbox-tts 0.1.7 ("Sizes of tensors must match" in t3.inference), so it is above 0."""
MODELS = ("chatterbox", "chatterbox-turbo")
"""The models a voice's options may pick; Turbo when it picks none."""
UPLOADED = "uploaded to the world's Voices, whose upload asks for the speaker's permission"
"""The consent of a clip voices.json does not describe."""


def catalog(assets_path: str) -> tuple[list[dict[str, Any]], list[str]]:
    """The world's voices from its `<assets>/voices/` folder, a list of `{name, description,
    tags, engine, clip?, preset?, consent, options}` (`clip` made a path), and a warning for each
    one ignored. voices.json's entries come first; one without consent, without a clip in the
    folder or a preset, or named twice is ignored, and one whose clip was deleted is dropped
    quietly. Then each other `<name>.wav` in the folder is a voice of that name, as the Assets
    page uploads them, unless it is not 5 to 10 s of 16-bit WAV."""
    folder = Path(assets_path) / VOICES
    if not assets_path or not folder.is_dir():
        return [], []
    raw, warnings = _entries(folder / "voices.json")
    voices: list[dict[str, Any]] = []
    for n, entry in enumerate(raw, 1):
        clip = entry.get("clip") if isinstance(entry, dict) else None
        if isinstance(clip, str) and Path(clip).name == clip and not (folder / clip).exists():
            continue  # its clip was deleted on the Assets page, and the voice with it
        if problem := _unusable(entry, folder, voices):
            warnings.append(f"voice {n} in voices.json is ignored: {problem}")
            continue
        voices.append(
            {
                **{k: entry[k].strip() for k in ("name", "description", "engine", "consent")},
                "tags": entry.get("tags") or [],
                "clip": str(folder / clip) if clip else None,
                "preset": entry.get("preset") or None,
                "options": entry.get("options") or {},
            }
        )
    described = {e.get("clip") for e in raw if isinstance(e, dict)}
    for file in sorted(folder.glob("*.wav")):
        name = file.stem
        if file.name in described or not _ID.match(name):
            continue
        if any(v["name"] == name for v in voices):
            warnings.append(f"{file.name} is not a voice: voices.json already names {name}")
            continue
        try:
            samples, rate = decode(file.read_bytes())
        except ValueError as exc:
            warnings.append(f"{file.name} is not a voice: {exc}")
            continue
        low, high = CLIP_SECONDS
        if not low <= (seconds := len(samples) / rate) <= high:
            long = f"it is {seconds:.1f} s, not {low:g}-{high:g}"
            warnings.append(f"{file.name} is not a voice: {long}")
            continue
        voices.append({"name": name, "description": f"the voice in {file.name}", "tags": [],
                       "engine": "chatterbox", "consent": UPLOADED, "clip": str(file),
                       "preset": None, "options": {}})  # fmt: skip
    return voices, warnings


def _entries(file: Path) -> tuple[list[Any], list[str]]:
    if not file.is_file():
        return [], []
    try:
        raw = json.loads(file.read_text())
    except ValueError as exc:
        return [], [f"voices.json is not JSON, so no voice of it is used: {exc}"]
    if not isinstance(raw, list):
        return [], ["voices.json is not a list of voices, so none of it is used"]
    return raw, []


def _unusable(entry: Any, folder: Path, kept: list[dict[str, Any]]) -> str:
    def text(key: str) -> bool:
        return isinstance(entry.get(key), str) and bool(entry[key].strip())

    if not isinstance(entry, dict):
        return "it is not an object"
    name = entry.get("name")
    if not isinstance(name, str) or not _ID.match(name):
        return f"a name is letters, digits, _ or -, got {name!r}"
    if any(v["name"] == name for v in kept):
        return f"{name} is named twice"
    if not text("consent"):
        return f"{name} has no consent, the short statement of the right to use the voice"
    if missing := [k for k in ("description", "engine") if not text(k)]:
        return f"{name} has no {missing[0]}"
    tags = entry.get("tags") or []
    if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
        return f"{name}'s tags are not a list of words"
    clip, preset = entry.get("clip"), entry.get("preset")
    if clip and (not isinstance(clip, str) or Path(clip).name != clip or clip.startswith(".")):
        return f"{name}'s clip is not a file name in voices/: {clip!r}"
    if clip and not (folder / clip).is_file():
        return f"{name}'s clip {clip} is not in voices/"
    if preset is not None and not text("preset"):
        return f"{name}'s preset is not an engine voice name"
    if problem := _bad_options(entry.get("options")):
        return f"{name}'s options are not usable: {problem}"
    if clip and (entry.get("options") or {}).get("model") == "chatterbox":
        low, high = FULL_CLIP_SECONDS
        try:
            samples, rate = decode((folder / clip).read_bytes())
        except ValueError as exc:
            return f"{name}'s clip {clip}: {exc}"
        if not low <= (seconds := len(samples) / rate) <= high:
            return f"{name}'s clip {clip} is {seconds:.1f} s, not {low:g}-{high:g}"
    return "" if clip or preset else f"{name} has neither a clip nor a preset"


def _bad_options(options: Any) -> str:
    """What is wrong with a voice's `options`, else ""."""
    if options is None:
        return ""
    if not isinstance(options, dict):
        return "not an object"
    if unknown := sorted(set(options) - {"model", *OPTIONS}):
        return f"unknown {unknown[0]}"
    if "model" in options and options["model"] not in MODELS:
        return f"model is one of {', '.join(MODELS)}, got {options['model']!r}"
    for key, (low, high, closed) in OPTIONS.items():
        if key not in options:
            continue
        value = options[key]
        number = isinstance(value, int | float) and not isinstance(value, bool)
        if not number or not (low <= value if closed else low < value) or value > high:
            above = f"{low:g} to" if closed else f"above {low:g} and up to"
            return f"{key} is {above} {high:g}, got {value!r}"
    return ""


def script_type(voices: list[dict[str, Any]]) -> dict[str, Any]:
    """The `script` type for a world with these voices: SCRIPT with an optional top-level
    `voice`, one of their names, each told by its description and tags so the judge picks."""
    if not voices:
        return SCRIPT
    told = "; ".join(
        f"{v['name']}: {v['description']}" + (f" ({', '.join(v['tags'])})" if v["tags"] else "")
        for v in voices
    )
    voice = {
        "type": "string",
        "enum": [v["name"] for v in voices],
        "description": "The voice that speaks the whole script, the one that fits it best: " + told,
    }
    return {**SCRIPT, "properties": {**SCRIPT["properties"], "voice": voice}}


def script_voice(text: str) -> str:
    """The `voice` a script's fenced JSON block names, else ""."""
    fenced = _FENCE.search(text)
    try:
        voice = json.loads(fenced.group(1)).get("voice") if fenced else None
    except (ValueError, AttributeError):
        return ""
    return voice.strip() if isinstance(voice, str) else ""


def parse_script(text: str) -> list[dict[str, Any]]:
    """Scenes of lines from a script: the fenced JSON block (`scenes[].id`, `lines[].text`,
    optional `pause_after` seconds) when there is one, else each paragraph a scene and each
    sentence a line. Directions in the text are read (`directions`). Raises ValueError naming
    what is wrong."""
    fenced = _FENCE.search(text)
    if fenced is None:
        body = _FRONTMATTER.sub("", text)
        prose = "\n".join(line for line in body.splitlines() if not line.startswith("#"))
        paragraphs = [" ".join(p.split()) for p in re.split(r"\n\s*\n", prose) if p.strip()]
        scenes = [
            {"id": f"scene_{i}", "lines": [{"text": s} for s in re.split(r"(?<=[.!?])\s+", p)]}
            for i, p in enumerate(paragraphs, 1)
        ]
    else:
        try:
            scenes = json.loads(fenced.group(1))["scenes"]
        except (ValueError, TypeError, KeyError) as exc:
            raise ValueError(f"the script's JSON block has no readable scenes: {exc}") from exc
    if not isinstance(scenes, list) or not scenes:
        raise ValueError("the script has no scenes")
    out: list[dict[str, Any]] = []
    for scene in scenes:
        sid = scene.get("id") if isinstance(scene, dict) else None
        if not isinstance(sid, str) or not _ID.match(sid) or any(s["id"] == sid for s in out):
            raise ValueError(f"each scene needs a unique id of letters, digits, _ or -: {sid!r}")
        lines = scene.get("lines")
        if not isinstance(lines, list) or not lines:
            raise ValueError(f"scene {sid} has no lines")
        kept: list[dict[str, Any]] = []
        for n, line in enumerate(lines, 1):
            where = f"scene {sid}, line {n}"
            if not isinstance(line, dict) or not isinstance(line.get("text"), str):
                got = "a string" if isinstance(line, str) else json.dumps(line)[:60]
                raise ValueError(
                    f'{where}: expected {{"text": ..., "pause_after": ...}}, got {got}'
                )
            pause = line.get("pause_after", PAUSE)
            if not isinstance(pause, int | float) or isinstance(pause, bool) or pause < 0:
                raise ValueError(f"{where}: pause_after must be seconds >= 0, got {pause!r}")
            if not _directed(line["text"], float(pause), kept):
                raise ValueError(f"{where}: the text is empty")
        out.append({"id": sid, "lines": kept})
    return out


_DIRECTION = re.compile(r"[(\[]([^()\[\]]*)[)\]]")
_PAUSE_WORDS = re.compile(r"(long )?(?:pause|beat)(?: (\d+(?:\.\d+)?) ?s(?:ec(?:onds?)?)?)?")
BEAT, LONG_BEAT = 0.5, 1.2
"""Seconds of a `(pause)` or `(beat)`, and of a `(long pause)`."""
TAGS: dict[str, list[str]] = {
    "whispering": ["whispers", "whisper", "whispered"],
    "happy": ["excited", "excitedly", "cheerful", "cheerfully", "happily"],
    "angry": ["angrily"],
    "sarcastic": ["sarcastically"],
    "surprised": [],
    "fear": ["scared", "fearfully", "afraid"],
    "crying": ["sadly", "sad", "cries"],
    "dramatic": ["dramatically"],
    "narration": [],
    "advertisement": [],
    "laugh": ["laughs", "laughing"],
    "chuckle": ["chuckles", "chuckling"],
    "sigh": ["sighs", "sighing"],
    "gasp": ["gasps"],
    "groan": ["groans"],
    "cough": ["coughs"],
    "sniff": ["sniffs"],
    "shush": [],
    "clear throat": ["clears throat", "clears his throat", "clears her throat"],
}
"""The delivery tags a script may use, each with the screenplay words that mean it. An engine
hears a tag only when its `/health` lists it in `tags`."""
_TAG_OF = {w: tag for tag, words in TAGS.items() for w in (tag, *words)}
_TAG = re.compile(r"\[(" + "|".join(map(re.escape, TAGS)) + r")\]")


def _directed(text: str, pause: float, kept: list[dict[str, Any]]) -> bool:
    """Append `text`'s lines to `kept`: a pause direction mid-line splits it with that gap, at
    its end adds to its `pause` (at its start to the line before); a known delivery direction
    becomes its `[tag]` in `say`, anything else in brackets is spoken and `unrecognized`.
    False when it has no words to speak."""
    spoke = False
    chunk: list[str] = []
    odd: list[str] = []

    def flush(gap: float) -> None:
        nonlocal spoke, chunk, odd
        if any(not _TAG.fullmatch(w) for w in chunk):
            kept.append({"say": " ".join(chunk), "pause_after": gap, "unrecognized": odd})
            spoke, chunk, odd = True, [], []
        elif kept:  # no words: the tags and the gap belong to the line before
            kept[-1]["say"] = " ".join([kept[-1]["say"], *chunk])
            kept[-1]["pause_after"] += gap
            kept[-1]["unrecognized"] += odd
            chunk, odd = [], []

    for i, piece in enumerate(_DIRECTION.split(text)):
        said = " ".join(piece.split())
        words = said.lower().rstrip(".!,")
        if i % 2 == 0 or not said:
            chunk += piece.split()
        elif beat := _PAUSE_WORDS.fullmatch(words):
            flush(float(beat[2]) if beat[2] else LONG_BEAT if beat[1] else BEAT)
        elif words in _TAG_OF:
            chunk.append(f"[{_TAG_OF[words]}]")
        else:
            chunk += said.split()
            odd.append(said)
    flush(pause)
    for line in kept:
        line["text"] = " ".join(_TAG.sub("", line["say"]).split())
        line["directions"] = _TAG.findall(line["say"])
    return spoke


def for_engine(say: str, tags: set[str]) -> str:
    """A line as an engine hears it: the `[tag]`s it does not advertise taken out."""
    return " ".join(_TAG.sub(lambda m: m[0] if m[1] in tags else "", say).split())


def _get(http: httpx.Client, url: str) -> dict[str, Any]:
    try:
        answer = http.get(url).json()
    except (httpx.HTTPError, ValueError):
        return {}
    return answer if isinstance(answer, dict) else {}


def _words(found: Any) -> set[str]:
    return {t for t in found if isinstance(t, str)} if isinstance(found, list) else set()


def voice_names(found: Any) -> set[str]:
    """The voice names an engine lists: plain names, or objects with an `id` or `name` as
    Kokoro-FastAPI's `/v1/audio/voices` answers (`{"voices": [{"id": "af_heart", ...}]}`)."""
    if not isinstance(found, list):
        return set()
    names = (
        v if isinstance(v, str) else v.get("id") or v.get("name")
        for v in found
        if isinstance(v, str | dict)
    )
    return {n for n in names if isinstance(n, str) and n}


def engine_tags(http: httpx.Client, base: str) -> set[str]:
    """The tags the engine at `base` advertises in its `/health` (`"tags": [...]`), else none."""
    return _words(_get(http, f"{base}/health").get("tags"))


def usable(voice: dict[str, Any], clips: bool, presets: set[str]) -> bool:
    """Whether an engine can speak a catalog voice: from its clip when it takes clips, or as
    its preset when the engine has that voice."""
    return bool(voice["clip"] and clips) or voice["preset"] in presets


OOM_WAITS = (5.0, 15.0, 45.0)
"""Seconds waited before each new try of a request an engine answered out of GPU memory, its
models unloaded first (`POST /unload`); out of memory once more after the last, the stage fails."""


class OutOfMemory(RuntimeError):
    """An engine still out of GPU memory after every try (OOM_WAITS)."""


def _post(http: httpx.Client, base: str, path: str, **kw: Any) -> httpx.Response:
    """The engine's answer to a POST of `path`, asked again after each of OOM_WAITS while it runs
    out of GPU memory (a 5xx saying "out of memory"), its models unloaded first so the next try
    finds the memory free. Raises OutOfMemory when the last try runs out too."""
    for wait in (*OOM_WAITS, None):
        r = http.post(f"{base}{path}", **kw)
        if r.status_code < 500 or "out of memory" not in r.text.lower():
            return r
        if wait is None:
            tries = len(OOM_WAITS) + 1
            raise OutOfMemory(f"{base} ran out of GPU memory {tries} times: {r.text.strip()[:300]}")
        with contextlib.suppress(httpx.HTTPError):
            http.post(f"{base}/unload", timeout=60)
        time.sleep(wait)
    raise AssertionError("unreachable")


def _out_of_memory(exc: OutOfMemory, voice: str) -> ToolError:
    return ToolError(
        f"{exc}; out of GPU memory voicing {voice or 'the engine default voice'}. No other engine"
        " or voice was used in its place: retry the run once the GPU has memory free"
    )


def _norm(word: str) -> str:
    return re.sub(r"[^a-z0-9]", "", word.lower())


def match(
    want: list[str], heard: list[tuple[str, float, float]], duration: float
) -> list[tuple[float, float]]:
    """A (start, end) in seconds per script word from the words an engine heard or spoke: the
    script's spelling wins and the times come from the audio. Words not matched (missed, or
    heard merged as "Goodnight") share the gap between their matched neighbours evenly."""
    sm = difflib.SequenceMatcher(
        a=[_norm(w) for w in want], b=[_norm(h[0]) for h in heard], autojunk=False
    )
    times: list[tuple[float, float] | None] = [None] * len(want)
    for a, b, n in sm.get_matching_blocks():
        for k in range(n):
            times[a + k] = heard[b + k][1:]
    spans: list[tuple[float, float]] = []
    i = 0
    while i < len(want):
        if (span := times[i]) is not None:
            spans.append(span)
            i += 1
            continue
        j = next((k for k in range(i, len(want)) if times[k] is not None), len(want))
        start = spans[-1][1] if spans else 0.0
        end = nxt[0] if j < len(want) and (nxt := times[j]) else duration
        step = (end - start) / (j - i)
        spans += [(start + k * step, start + (k + 1) * step) for k in range(j - i)]
        i = j
    return spans


SPEED = (0.5, 2.0)
"""The pace a script may be spoken at, as params.speed: 0.94 about 6% slower."""


def ffmpeg() -> str | None:
    """The ffmpeg imageio-ffmpeg installs beside the package, else one on PATH."""
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except (ImportError, RuntimeError):
        return shutil.which("ffmpeg")


def tempo(samples: array, rate: int, speed: float) -> array:
    """16-bit mono `samples` played `speed` times as fast at the same pitch: ffmpeg's atempo
    (WSOLA). Raises ValueError when there is no ffmpeg or it fails."""
    exe = ffmpeg()
    if exe is None:
        raise ValueError("speed needs ffmpeg: none beside the package or on PATH")
    raw = ["-f", "s16le", "-ar", str(rate), "-ac", "1"]
    data = array("h", samples)
    if sys.byteorder == "big":
        data.byteswap()
    done = subprocess.run(
        [exe, "-v", "error", *raw, "-i", "pipe:0", "-af", f"atempo={speed}", *raw, "pipe:1"],
        input=data.tobytes(),
        capture_output=True,
    )
    if done.returncode:
        raise ValueError(f"ffmpeg could not change the speed: {done.stderr.decode()[-300:]}")
    out = array("h", done.stdout[: len(done.stdout) // 2 * 2])
    if sys.byteorder == "big":
        out.byteswap()
    return out


def decode(wav: bytes) -> tuple[array, int]:
    """The first channel's 16-bit samples and the rate. Counts the frames itself: a streamed
    WAV (Kokoro's) declares a bogus length. Raises ValueError."""
    try:
        with wave.open(io.BytesIO(wav)) as w:
            if w.getsampwidth() != 2:
                raise ValueError(f"takes must be 16-bit WAV, got {8 * w.getsampwidth()}-bit")
            channels, rate, data = w.getnchannels(), w.getframerate(), w.readframes(2**31 - 1)
    except (wave.Error, EOFError) as exc:
        raise ValueError(f"the take is not a WAV file: {exc}") from exc
    samples = array("h", data[: len(data) // 2 * 2])
    if sys.byteorder == "big":
        samples.byteswap()
    return samples[::channels], rate


def _quiet(samples: array, rate: int, at: float) -> bool:
    """Whether the `WINDOW` from `at` seconds is silence (RMS at most SILENCE)."""
    i = max(0, int(at * rate))
    window = samples[i : i + max(1, round(rate * WINDOW))]
    return not window or math.sqrt(sum(s * s for s in window) / len(window)) / 32768 <= SILENCE


def sounding(samples: array, rate: int) -> tuple[float, float, bool]:
    """Seconds from a part's first 10 ms window louder than QUIET to the end of its last, and
    whether its sound stops before the audio does: one that does not was cut off mid-sound."""
    n = max(1, round(rate * WINDOW))
    energy = list(accumulate((s * s for s in samples), initial=0))
    floor = (QUIET * 32768) ** 2 * n
    loud = [i for i in range(0, len(samples) - n + 1, n) if energy[i + n] - energy[i] > floor]
    if not loud:
        return 0.0, len(samples) / rate, True
    return loud[0] / rate, (loud[-1] + n) / rate, loud[-1] + 2 * n <= len(samples)


def take_timings(
    scene: dict[str, Any],
    wav: bytes,
    heard: list[tuple[str, float, float]],
    bounds: list[tuple[float, float]],
) -> dict[str, Any]:
    """One take's entry in timings.json: its duration, and per line its words in Remotion's
    Caption shape (ms from the take's start, each word's text carrying the space before it),
    `cut_in` and `cut_out` seconds (its `bounds` in the take, which `_scene_take` put on
    silence), and `joined_next` when the audio at its cut_out or the next line's cut_in is not
    silence after all."""
    samples, rate = decode(wav)
    duration = len(samples) / rate
    words = [(li, w) for li, line in enumerate(scene["lines"]) for w in line["text"].split()]
    spans = match([w for _, w in words], heard, duration)
    lines: list[dict[str, Any]] = []
    for li, (line, (cut_in, cut_out)) in enumerate(zip(scene["lines"], bounds, strict=True)):
        idx = [i for i, (wl, _) in enumerate(words) if wl == li]
        captions = [
            {
                "text": (" " if i != idx[0] else "") + words[i][1],
                "startMs": round(spans[i][0] * 1000),
                "endMs": round(spans[i][1] * 1000),
                "timestampMs": None,
                "confidence": None,
            }
            for i in idx
        ]
        lines.append({**line, "cut_in": cut_in, "cut_out": cut_out, "words": captions})
    for before, after in zip(lines, [*lines[1:], None], strict=True):
        before["joined_next"] = after is not None and not (
            _quiet(samples, rate, before["cut_out"] - WINDOW)
            and _quiet(samples, rate, after["cut_in"])
        )
    keys = ("text", "pause_after", "directions", "unrecognized", "cut_in", "cut_out")
    keys += ("joined_next", "words")
    return {
        "scene": scene["id"],
        "file": f"narration/{scene['id']}.wav",
        "duration": round(duration, 3),
        "lines": [
            {k: round(ln[k], 3) if k.startswith("cut") else ln[k] for k in keys} for ln in lines
        ],
    }


def _speak(http: httpx.Client, base: str, body: dict[str, Any], clip: bytes | None) -> bytes:
    """The engine's `/v1/audio/speech` of `body`, with a `clip` going up as `reference`."""
    if clip is None:
        r = _post(http, base, "/v1/audio/speech", json=body)
    else:
        form = {k: str(v) for k, v in body.items()}
        files = {"reference": ("reference.wav", clip, "audio/wav")}
        r = _post(http, base, "/v1/audio/speech", data=form, files=files)
    r.raise_for_status()
    return r.content


Stamps = list[tuple[str, float, float]]
"""Words and when they were said, (word, start, end) in seconds."""


def _take(
    http: httpx.Client,
    base: str,
    say: str,
    text: str,
    voice: str,
    seed: int | None,
    clip: bytes | None = None,
    options: dict[str, Any] | None = None,
) -> tuple[bytes, Stamps, Stamps | None]:
    """One take of `say` from the engine at `base`, with the words of `text` (`say` without its
    tags) it spoke and when, and the words its aligner heard (None from a captioned engine, or an
    aligner before speech 1.3.5's). A `clip` goes up with the speech request as `reference`, and
    the voice's `options` (its model and delivery) in the body."""
    body: dict[str, Any] = {"model": "tts-1", "input": say, "response_format": "wav"}
    body.update(options or {})
    if voice:
        body["voice"] = voice
    if seed is not None:
        body["seed"] = seed
    r = None
    if clip is None:
        r = _post(http, base, "/dev/captioned_speech", json={**body, "stream": False})
    if r is not None and r.status_code != 404:
        r.raise_for_status()
        answer = r.json()
        return base64.b64decode(answer["audio"]), _stamps(answer["timestamps"]), None
    audio = _speak(http, base, body, clip)
    return audio, *_align(http, base, audio, text)


def _stamps(found: list[dict[str, Any]]) -> Stamps:
    return [(str(t["word"]), float(t["start_time"]), float(t["end_time"])) for t in found]


def _align(http: httpx.Client, base: str, audio: bytes, text: str) -> tuple[Stamps, Stamps | None]:
    """The engine's `/v1/align` of `audio`: the words of `text` timed, and the words it heard
    (None from an aligner before speech 1.3.5's, which does not say)."""
    a = http.post(f"{base}/v1/align", data={"text": text}, files={"file": ("take.wav", audio)})
    a.raise_for_status()
    answer = a.json()
    heard = answer.get("heard")
    return _stamps(answer["timestamps"]), _stamps(heard) if isinstance(heard, list) else None


def _ear(http: httpx.Client, engines: list[str]) -> Callable[[bytes, str], Stamps | None]:
    """What Whisper hears in a take from a captioned engine (Kokoro): the first of `engines` whose
    `/v1/align` says what it heard, found on the first take and asked for every one after; None
    when no engine does, and the takes go unchecked."""
    found: list[str | None] = []

    def hear(audio: bytes, text: str) -> Stamps | None:
        if found:
            return _align(http, found[0], audio, text)[1] if found[0] else None
        for base in engines:
            with contextlib.suppress(httpx.HTTPError, ValueError, KeyError, TypeError):
                if (heard := _align(http, base, audio, text)[1]) is not None:
                    found.append(base)
                    return heard
        found.append(None)
        return None

    return hear


_SENTENCE = re.compile(r"(?<=[.!?])\s+")
_CLAUSE = re.compile(r"(?<=[,;:\u2013\u2014])\s+")


def _count(say: str) -> int:
    return len(_TAG.sub("", say).split())


def _pieces(say: str, most: int, splitters: tuple[re.Pattern[str], ...]) -> list[str]:
    if _count(say) <= most:
        return [say]
    if not splitters:
        # ponytail: a run of over `most` words with no clause mark is cut by count; a tag with
        # a space ([clear throat]) inside such a run may be split
        words = say.split()
        return [" ".join(words[i : i + most]) for i in range(0, len(words), most)]
    return [p for s in splitters[0].split(say) for p in _pieces(s, most, splitters[1:])]


def parts(say: str, most: int = MAX_WORDS) -> list[str]:
    """A line as the engine is asked to voice it: whole when it is at most `most` words, else in
    parts of at most that many, split at sentences, then clauses, then words, and packed back
    together while they fit."""
    out: list[str] = []
    for piece in _pieces(say, most, (_SENTENCE, _CLAUSE)):
        if out and (_count(out[-1]) + _count(piece) <= most or not _count(piece)):
            out[-1] += " " + piece
        else:
            out.append(piece)
    return out


_ONES = (
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen"
    " fifteen sixteen seventeen eighteen nineteen"
).split()
_TENS = "twenty thirty forty fifty sixty seventy eighty ninety".split()
_VALUES = {w: n for n, w in enumerate(_ONES)} | {w: 20 + 10 * n for n, w in enumerate(_TENS)}
_SCALES = {"hundred": 100, "thousand": 1000, "million": 10**6, "billion": 10**9}
_ORDINALS = {"first": "one", "second": "two", "third": "three", "fifth": "five"}
_ORDINALS |= {"eighth": "eight", "ninth": "nine", "twelfth": "twelve"}


# an ordinal said as one word, by its digits: "1" "first", "5" "fifth", "20" "twentieth"
_ORDINAL_WORDS = {str(_VALUES[w]): o for o, w in _ORDINALS.items()}
_ORDINAL_WORDS |= {
    str(v): w + "th" for w, v in _VALUES.items() if 4 <= v < 20 and str(v) not in _ORDINAL_WORDS
}
_ORDINAL_WORDS |= {str(v): w[:-1] + "ieth" for w, v in _VALUES.items() if v >= 20}


def _cardinal(word: str) -> str | None:
    """The number word an ordinal is made from ("fifth" five, "twentieth" twenty, "hundredth"
    hundred), or None."""
    if word in _ORDINALS:
        return _ORDINALS[word]
    stem = word[:-4] + "y" if word.endswith("ieth") else word[:-2] if word.endswith("th") else ""
    return stem if stem in _VALUES or stem in _SCALES else None


def _joins(raw: list[tuple[int, str, bool]], n: int) -> bool:
    """Whether the "and" at `n` is inside a number, "a hundred and five" for Whisper's "105":
    after a scale word, before number words, and not between two numbers that end on the same
    scale or a lower one ("two hundred and three hundred")."""
    after = n + 1
    while after < len(raw) and raw[after][1] in _VALUES:
        after += 1
    later = _SCALES.get(raw[after][1], 0) if after < len(raw) else 0
    before = _SCALES.get(raw[n - 1][1], 0)
    return bool(before) and after > n + 1 and (not later or later > before)


def _spoken(words: list[str], heard: bool = False) -> list[tuple[list[int], str]]:
    """Words as compared when a take is heard back, each token with the words it stands for:
    without case or punctuation, hyphens apart, and a number as its value, since Whisper writes
    "100,000", "1,500", "10 million", "7.2", "105", "1999" or "21st" where a script says "a
    hundred thousand", "fifteen hundred", "ten million", "seven point two", "a hundred and
    five", "nineteen ninety-nine" or "twenty-first" (an ordinal ending a number is its number
    then "th", one alone its word: "5th" is "fifth"; `heard` words come as "100 ,000", joined
    first); letters spelled apart are one word ("G P S" is "gps") and digits read one by one
    with "oh" for zero one number ("four oh two" is "402")."""
    if heard:
        words = re.sub(r"(\d) ,(?=\d)", r"\1,", " ".join(words)).split()
    raw: list[tuple[int, str, bool]] = []  # (word, token, a clause ends after it)
    for i, word in enumerate(words):
        pieces = word.lower().split("-")
        for k, piece in enumerate(pieces):
            stop = k == len(pieces) - 1 and word[-1:] in ".,;:!?"
            number = re.fullmatch(
                r"\$?(\d[\d,]*(?:\.\d+)?)(%?)([a-z]*)", piece.strip(".,;:!?\"'()")
            )
            ordinal = _cardinal(_norm(piece))
            # an ordinal ending a number said in words, "twenty-first" or "one hundredth", is
            # its number then "th", as Whisper's "21st" is; one alone ("first") stays a word
            # ("second" only in one hyphenated word: "a one second cache" is a unit)
            compound = (
                raw
                and not raw[-1][2]
                and (raw[-1][1] in _VALUES or raw[-1][1] in _SCALES)
                and (ordinal != "two" or (k > 0 and raw[-1][0] == i))
            )
            if number and number[3] in ("st", "nd", "rd", "th"):  # "5th", "21st"
                said = _ORDINAL_WORDS.get(number[1])  # "5th" as "fifth"
                raw += [(i, said, stop)] if said else [(i, number[1], False), (i, "th", stop)]
            elif number:  # with a unit or letter stuck on, as Whisper writes "10x" and "3D"
                tail = ["percent"] * bool(number[2]) + [number[3]] * bool(number[3])
                raw.append((i, number[1].replace(",", ""), stop and not tail))
                raw += [(i, t, stop and t is tail[-1]) for t in tail]
            elif ordinal and (compound or ordinal in _SCALES):
                raw += [(i, ordinal, False), (i, "th", stop)]
            elif norm := _norm(piece):
                raw.append((i, norm, stop))
    out: list[tuple[list[int], str]] = []
    k = 0
    while k < len(raw):
        owners, total, current, n = [], 0, 0, k
        place: Decimal | None = None  # after "point": the next spelled digit's place
        while n < len(raw):
            i, token, stop = raw[n]
            scale = _SCALES.get(token)
            a = token in ("a", "an") and n + 1 < len(raw) and raw[n + 1][1] in _SCALES
            # Whisper's "10" of "10 million", "7.2"; not "4o4", a word that starts with a digit
            digits = bool(re.fullmatch(r"[0-9]+(\.[0-9]+)?", token))
            value = Decimal(token) if digits else 1 if a else _VALUES.get(token)
            if token == "and" and n > k and _joins(raw, n):
                pass
            # a year said in two halves, "nineteen ninety-nine" or "twenty twenty" for "1999"
            elif (
                n > k
                and total == 0
                and 10 <= current <= 99
                and not digits
                and place is None
                and value is not None
                and value >= 10
                and not raw[n - 1][1][0].isdigit()
            ):
                current = current * 100 + value
            elif (
                token == "point"
                and n > k
                and place is None
                and n + 1 < len(raw)
                and _VALUES.get(raw[n + 1][1], 10) < 10
            ):
                place = Decimal("0.1")  # "seven point two"
            elif place is not None and not digits and value is not None and value < 10:
                current, place = current + value * place, place / 10
            else:
                if (
                    value is not None
                    and n > k
                    and (
                        digits  # "one 2" is two numbers, and "10 20"
                        or place is not None
                        or raw[n - 1][1][0].isdigit()  # only a scale word follows digits
                        or not (
                            current % 100 == 0
                            or (current % 10 == 0 and current % 100 >= 20 and value < 10)
                        )
                    )
                ):
                    break  # "one two" is two numbers
                th = n + 1 < len(raw) and raw[n + 1][1] == "th"  # "the hundredth"
                if value is None and not (scale and (n > k or th)):
                    break
                if scale == 100:
                    current = max(current, 1) * 100
                elif scale:
                    total, current, place = total + max(current, 1) * scale, 0, None
                else:
                    current += value or 0
            owners.append(i)
            n += 1
            if stop:
                break
        if n > k:
            number = Decimal(total + current)
            out.append((owners, str(int(number)) if number == int(number) else str(number)))
            k = n
        else:
            out.append(([raw[k][0]], raw[k][1]))
            k += 1
    # letters spelled apart, as a script writes "G P S" for the engine, are one word: "gps"
    joined: list[tuple[list[int], str]] = []
    run = False  # the token before was a single letter
    for owners, token in out:
        letter = len(token) == 1 and token.isalpha()
        if letter and run:
            joined[-1] = (joined[-1][0] + owners, joined[-1][1] + token)
        else:
            joined.append((owners, token))
        run = letter
    # digits read one by one, "oh" for zero, as a script writes "four oh two" for Whisper's "402"
    out, joined, k = joined, [], 0
    while k < len(out):
        n = k + 1
        if len(out[k][1]) == 1 and out[k][1].isdigit():
            while n < len(out) and re.fullmatch(r"\d|oh", out[n][1]):
                n += 1
            while out[n - 1][1] == "oh":  # "two, oh" ends at the two
                n -= 1
        if n - k > 1 and any(t == "oh" for _, t in out[k:n]):
            digits = "".join("0" if t == "oh" else t for _, t in out[k:n])
            joined.append(([i for owners, _ in out[k:n] for i in owners], str(int(digits))))
        else:
            joined += out[k:n]
        k = n
    return joined


def hearing(want: list[str], heard: Stamps, end: float) -> dict[str, Any]:
    """Whether a part was said whole: `ok` when Whisper `heard` at least COVERAGE of the words
    it should say (`want`, compared as `_spoken`; a word Whisper heard as one that sounds alike,
    as "sync" for "sink" or "Pre-plays" for "Replays", counts: only words it heard nothing
    for, or something unlike, are missing, as a take cut short has them) and two of its last
    three, the last heard word ending within END_SLACK of its last sound at `end` seconds; `cut`
    when it was cut off (under FLOOR heard from its first heard word on, or not that end).
    Letters spelled apart are one word ("G P S" is "GPS"), and words that differ only in spaces
    count ("loadbalancer"). With the share heard as `coverage` and the words it did not hear
    as `missing`."""
    owner = _spoken(want)
    a = [t for _, t in owner]
    b = [t for _, t in _spoken([h[0] for h in heard], heard=True)]
    hit = [False] * len(a)
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(a=a, b=b, autojunk=False).get_opcodes():
        # ponytail: letters alike stand in for sounds alike; a phonetic key if mishearings slip
        alike = difflib.SequenceMatcher(a="".join(a[i1:i2]), b="".join(b[j1:j2])).ratio()
        close = alike >= 0.5 and abs((i2 - i1) - (j2 - j1)) <= 1
        same = "".join(a[i1:i2]) == "".join(b[j1:j2])  # "load balancer", "loadbalancer"
        if op == "equal" or op == "replace" and (close or same):
            hit[i1:i2] = [True] * (i2 - i1)
    found = [True] * len(want)  # a word of only punctuation is never heard
    for (words, _), h in zip(owner, hit, strict=True):
        for i in words:
            found[i] = found[i] and h
    coverage = sum(found) / len(found) if found else 1.0
    tail = found[-3:]
    ends = bool(heard) and heard[-1][2] >= end - END_SLACK
    # words unheard before the first heard are no cut-off: Whisper drops a short clip's start
    start = next((i for i, w in enumerate(want) if found[i] and _norm(w)), len(found))
    rest = found[start:]
    cut = (
        (sum(rest) / len(rest) if rest else 0) < FLOOR or sum(tail) < min(2, len(tail)) or not ends
    )
    return {
        "ok": coverage >= COVERAGE and not cut,
        "cut": cut,
        "coverage": round(coverage, 3),
        "missing": [w for w, f in zip(want, found, strict=True) if not f],
    }


def _speaker(
    http: httpx.Client, base: str, voice: str, voices: list[dict[str, Any]]
) -> tuple[set[str], str | None, str, bytes | None, dict[str, Any]]:
    """How the engine at `base` speaks `voice`: the tags it hears, the voice that speaks (a
    catalog name, the engine's own, or None for its default), the engine voice to ask for, the
    clip to send and the options with it. Raises ValueError when the engine cannot speak `voice`:
    a catalog voice it cannot (`usable`), or another name it does not list in
    `GET /v1/audio/voices` (Chatterbox lists none and would speak its default). No other voice
    speaks in its place."""
    health = _get(http, f"{base}/health")
    tags, clips = _words(health.get("tags")), health.get("clips") is True
    chosen = next((v for v in voices if v["name"] == voice), None)
    if not voice:
        return tags, None, "", None, {}
    # an engine has a preset when it lists it, as Kokoro-FastAPI's voices do
    presets = voice_names(_get(http, f"{base}/v1/audio/voices").get("voices"))
    if chosen is None:
        if voice not in presets:
            raise ValueError(
                f"cannot speak the voice {voice}: it is not in the world's catalog and the engine"
                " does not list it"
            )
        return tags, voice, voice, None, {}
    if not usable(chosen, clips, presets):
        need = "takes clips" if chosen["clip"] else f"has the preset {chosen['preset']}"
        raise ValueError(f"cannot speak the voice {voice}: it needs an engine that {need}")
    if chosen["clip"] and clips:
        return tags, voice, "", Path(chosen["clip"]).read_bytes(), chosen["options"]
    return tags, voice, chosen["preset"], None, {}


def voice_run(
    http: httpx.Client,
    scenes: list[dict[str, Any]],
    engines: list[str],
    voice: str = "",
    seed: int | None = None,
    voices: list[dict[str, Any]] | None = None,
    speed: float = 1.0,
) -> tuple[str, str | None, dict[str, Any], list[tuple[bytes, dict[str, Any]]]]:
    """Every scene's take and timings from the first engine that voices them all, the voice
    that spoke and the options it spoke with, sent only with a clip, since an engine that speaks
    a preset (Kokoro) knows no Chatterbox model. `voice` names one of the catalog's `voices`,
    spoken only by an engine that can (`_speaker`), or else is the engine's own voice; "" is the
    engine's default. Every part is heard back (`_scene_take`). Raises ToolError naming each
    engine's failure, the first part an engine did not say whole in TRIES tries, or an engine
    still out of GPU memory (`_post`), with no other engine tried."""
    voices = voices or []
    failures, on_gpu = [], gpu_engines()
    for base in engines:
        try:
            with _gpu(http, base, base in on_gpu):
                tags, spoke, own, clip, options = _speaker(http, base, voice, voices)
                take = _taker(http, base, own, clip, options, _ear(http, engines))
                made = [_scene_take(sc, tags, seed, take, speed) for sc in scenes]
                return base, spoke, options, made
        except OutOfMemory as exc:
            raise _out_of_memory(exc, voice) from exc
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            failures.append(f"{base}: {type(exc).__name__}: {exc}")
    raise ToolError("no speech engine voiced the script. " + "; ".join(failures))


def _taker(
    http: httpx.Client,
    base: str,
    own: str,
    clip: bytes | None,
    options: dict[str, Any],
    ear: Callable[[bytes, str], Stamps | None],
) -> Callable[[str, str, int | None], tuple[bytes, Stamps, Stamps | None]]:
    """How `_scene_take` voices a part on the engine at `base` (`_take`); a captioned engine's
    take is heard by the `ear`."""

    def take(say: str, text: str, seed: int | None) -> tuple[bytes, Stamps, Stamps | None]:
        audio, stamps, heard = _take(http, base, say, text, own, seed, clip, options)
        return audio, stamps, heard if heard is not None else ear(audio, text)

    return take


UNCHECKED = (
    "takes not checked by ear: no engine in the list answers /v1/align with the words it heard"
    " (Chatterbox from speech 1.3.5 does), so a take cut short goes unnoticed"
)


def _scene_take(
    scene: dict[str, Any],
    tags: set[str],
    seed: int | None,
    take: Callable[[str, str, int | None], tuple[bytes, Stamps, Stamps | None]],
    speed: float = 1.0,
) -> tuple[bytes, dict[str, Any]]:
    """A scene's take and its timings, voiced by `take` (say, text, seed: the audio, the words
    of `text` timed, the words heard or None) part by part (`parts`). Each part is heard back
    (`hearing`); one not said whole is voiced again with the next seed, up to TRIES times, and
    the best kept: still cut off (`hearing`), a ToolError names the scene, line and words
    missing; only short of COVERAGE, it is kept with a warning naming them. Each part is
    trimmed to its sound (`sounding`) and the parts joined, INNER seconds of silence between two
    of a line and its `pause_after` between lines. The timings' `check` says the share of the
    script's words heard (`coverage`, null when no engine could hear them), the `retries` and
    `warnings`."""
    out, stamps, bounds, rate = array("h"), [], [], 0
    said = heard_words = retries = 0
    warnings: list[str] = []
    for li, line in enumerate(scene["lines"], 1):
        begin = len(out)
        pieces = parts(for_engine(line["say"], tags))
        for pi, say in enumerate(pieces, 1):
            text = " ".join(_TAG.sub("", say).split())
            where = f"scene {scene['id']}, line {li}" + (f", part {pi}" if len(pieces) > 1 else "")
            tried = []
            for k in range(TRIES):
                audio, timed, heard = take(say, text, None if seed is None else seed + k)
                samples, r = decode(audio)
                first, last, stops = sounding(samples, r)
                verdict = hearing(text.split(), heard, last) if heard is not None else None
                if verdict and not stops:  # cut off mid-sound: not said whole either
                    verdict["ok"], verdict["cut"] = False, True
                tried.append((verdict, samples, r, timed, first, last, stops))
                if verdict is None or verdict["ok"]:
                    break
            verdict, samples, r, timed, first, last, stops = max(
                tried,
                key=lambda t: (
                    t[0] is None or t[0]["ok"],
                    t[0] is None or not t[0]["cut"],
                    t[0] and t[0]["coverage"],
                ),
            )
            retries += len(tried) - 1
            if verdict is None:
                warnings.append(UNCHECKED)
            elif verdict["cut"]:
                raise ToolError(
                    f"{where}: the engine did not say it whole in {TRIES} tries (at best"
                    f" {verdict['coverage']:.0%} of its words heard); missing:"
                    f" {' '.join(verdict['missing']) or 'its last words'}"
                )
            else:
                n = len(text.split())
                said, heard_words = said + n, heard_words + round(verdict["coverage"] * n)
                if not verdict["ok"]:
                    warnings.append(
                        f"{where}: kept the best of {len(tried)} tries,"
                        f" {verdict['coverage']:.0%} of its words heard; missing:"
                        f" {' '.join(verdict['missing'])}"
                    )
                elif len(tried) > 1:
                    warnings.append(f"{where}: said whole on try {len(tried)}")
            if not stops:  # an unchecked take, kept as before
                warnings.append(f"{where}: its audio ends mid-sound")
            if rate and r != rate:
                raise ValueError(f"{where}: the engine changed its sample rate ({rate} to {r})")
            rate = r
            if pi > 1:
                out.extend([0] * round(INNER * rate))
            a = max(0.0, first - LEAD_IN)
            b = min(len(samples) / rate, last + TAIL)
            at = len(out) / rate
            sound = samples[int(a * rate) : int(b * rate)]
            k = 1.0
            if speed != 1 and sound:
                paced = tempo(sound, rate, speed)
                sound, k = paced, len(paced) / len(sound)

            span = b - a
            stamps += [(w, at + k * min(max(s - a, 0.0), span), at + k * min(max(e - a, 0.0), span))
                       for w, s, e in timed]  # fmt: skip
            out.extend(sound)
        bounds.append((begin / rate, len(out) / rate))
        if li < len(scene["lines"]):
            out.extend([0] * round(line["pause_after"] * rate))
    wav = encode(out, rate)
    timing = take_timings(scene, wav, stamps, bounds)
    coverage = round(heard_words / said, 3) if said else None
    timing["check"] = {
        "coverage": coverage,
        "retries": retries,
        "warnings": [*dict.fromkeys(warnings)],
    }
    return wav, timing


# The vocal-effect mode: a short non-word utterance ("uhhh", a moan, a groan) in a voice, each
# take processed as its settings declare, so a sound effect comes from a voice we may use.

EFFECT: dict[str, tuple[float, float, str]] = {
    "pitch": (-12, 12, " semitones"),
    "speed": (0.5, 2, ""),
    "room": (0, 1, ""),
    "cut": (0.1, 10, " seconds"),
    "min_length": (0.1, 10, " seconds"),
}
"""An effect's processing settings and their ranges: `pitch` in semitones, `speed` the playback
rate (tape-style, 2^(pitch/12), when not given, so -3 is about 19% slower), `room` the level of
two short echoes, `cut` the second at which the clip ends hard, `min_length` the seconds a take
must last, else it is voiced again with the next seed."""
MAX_TAKES, MAX_UTTERANCE, TRIES = 8, 80, 4
"""TRIES: the voicings a take gets to reach its `min_length`; the longest is kept."""
ECHOES = (45.0, 80.0)
"""Milliseconds of the room's two echoes; their levels are `room` x 0.5 and x 0.3."""
FADE = 0.02
"""Seconds of the fade a hard cut ends on, short enough to sound like a cut, not a fade."""
QUIET = 0.005
"""RMS (of full scale, about -46 dBFS) under which the edges of a take are trimmed as silence:
below SILENCE, so a soft "uhh" keeps its tail (Chatterbox's floor is about -64 dBFS)."""


def _trimmed(x: list[float], rate: int) -> list[float]:
    """`x` from its first to its last 10 ms window louder than QUIET, 10 ms kept each side."""
    n = max(1, round(rate * WINDOW))
    loud = [
        i
        for i in range(0, len(x), n)
        if math.sqrt(sum(v * v for v in x[i : i + n]) / len(x[i : i + n])) > QUIET * 32768
    ]
    return x[max(0, loud[0] - n) : loud[-1] + 2 * n] if loud else x


def _stretched(x: list[float], rate: int, factor: float) -> list[float]:
    """`x` made `factor` times as long at the same pitch: WSOLA, 40 ms Hann frames overlapped by
    half, each taken where it best continues the last (searched within a quarter frame)."""
    # ponytail: plain WSOLA for a held note; a phase vocoder if speech-length stretches warble.
    n = max(4, round(rate * 0.04)) // 2 * 2
    hop, reach, step = n // 2, n // 4, max(1, n // 160)
    window = [0.5 - 0.5 * math.cos(2 * math.pi * i / n) for i in range(n)]
    x = x + [0.0] * (2 * n)
    out = [0.0] * (round((len(x) - 2 * n) * factor) + n)
    at = 0
    for k in range(len(out) // hop - 1):
        frame = x[at : at + n]
        for i, (v, w) in enumerate(zip(frame, window, strict=False)):
            out[k * hop + i] += v * w
        follow = x[at + hop : at + hop + n : step]
        aim = round((k + 1) * hop / factor)
        lo, hi = max(0, aim - reach), min(len(x) - n, aim + reach)
        if hi < lo:
            break
        at = max(
            range(lo, hi + 1, step),
            key=lambda c: sum(map(float.__mul__, x[c : c + n : step], follow)),
        )
    return out[: round((len(x) - 2 * n) * factor)]


def process(
    samples: array,
    rate: int,
    pitch: float = 0,
    speed: float | None = None,
    room: float = 0,
    cut: float | None = None,
    trim: bool = True,
) -> array:
    """A take processed as an effect: the silence around it trimmed, pitched `pitch` semitones
    at the playback rate `speed` (tape-style, 2^(pitch/12), when None), two room echoes at
    `room`, and a hard cut at `cut` seconds with a FADE."""
    x = [float(v) for v in samples]
    if trim:
        x = _trimmed(x, rate)
    ratio = 2 ** (pitch / 12)
    if speed is not None and abs(ratio / speed - 1) > 1e-3:
        x = _stretched(x, rate, ratio / speed)
    if ratio != 1:  # resampled: pitch and speed both move by `ratio`
        # ponytail: linear interpolation; a windowed-sinc resampler if a pitch up aliases.
        last = len(x) - 1
        x = [
            x[j] + (x[min(j + 1, last)] - x[j]) * (p - j)
            for i in range(int(last / ratio) + 1)
            for p in (i * ratio,)
            for j in (int(p),)
        ]
    if room:
        delays = [round(ms * rate / 1000) for ms in ECHOES]
        dry = x + [0.0] * delays[-1]
        x = list(dry)
        for d, level in zip(delays, (0.5, 0.3), strict=True):
            for i in range(d, len(x)):
                x[i] += room * level * dry[i - d]
    if cut is not None and len(x) > (end := round(cut * rate)):
        fade = max(1, round(FADE * rate))
        x = x[:end]
        for i in range(fade):
            x[end - fade + i] *= (fade - 1 - i) / fade
    return array("h", (max(-32768, min(32767, round(v))) for v in x))


def encode(samples: array, rate: int) -> bytes:
    """16-bit mono WAV bytes of `samples`."""
    data = array("h", samples)
    if sys.byteorder == "big":
        data.byteswap()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(data.tobytes())
    return buf.getvalue()


def effect_takes(settings: Any, utterance: str) -> list[dict[str, Any]]:
    """Each take's settings from an effect's: `text` (else `utterance`, the input's), `seed`,
    pitch, speed, room and cut, and `takes`, a count or a list of each take's own settings over
    them. A count numbers the seeds on from `seed`; a take without one gets a random seed, so
    each is repeatable. Raises ValueError naming what is wrong."""
    if not isinstance(settings, dict):
        raise ValueError("effect is an object of settings")
    takes: Any = settings.get("takes", 1)
    if isinstance(takes, int) and not isinstance(takes, bool) and 1 <= takes <= MAX_TAKES:
        seed: Any = settings.get("seed")
        numbered = isinstance(seed, int) and not isinstance(seed, bool)
        each: list[Any] = [{"seed": seed + n} if numbered else {} for n in range(takes)]
    elif isinstance(takes, list) and 1 <= len(takes) <= MAX_TAKES:
        each = takes
    else:
        raise ValueError(
            f"takes is 1 to {MAX_TAKES}, or a list of 1 to {MAX_TAKES} takes' settings,"
            f" got {json.dumps(takes)[:40]}"
        )
    base = {"text": utterance, "seed": None, "pitch": 0, "speed": None, "room": 0.0}
    base |= {"cut": None, "min_length": None}
    base |= {k: v for k, v in settings.items() if k != "takes"}
    if problem := _bad_effect(base):
        raise ValueError(problem)
    out = []
    for n, own in enumerate(each, 1):
        if not isinstance(own, dict):
            raise ValueError(f"take {n} is not an object of settings")
        take = {**base, **own}
        if problem := _bad_effect(take):
            raise ValueError(f"take {n}: {problem}")
        take["text"] = " ".join(take["text"].split())
        if take["seed"] is None:
            take["seed"] = secrets.randbelow(2**31 - TRIES)
        if take["speed"] is None:
            take["speed"] = round(2 ** (take["pitch"] / 12), 3)
        out.append(take)
    return out


def _bad_effect(take: dict[str, Any]) -> str:
    if unknown := sorted(set(take) - {"text", "seed", *EFFECT}):
        return f"effect does not take {unknown[0]}"
    text = take["text"]
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_UTTERANCE:
        return f"the effect needs a short utterance, at most {MAX_UTTERANCE} characters"
    seed = take["seed"]
    if seed is not None and (not isinstance(seed, int) or isinstance(seed, bool)):
        return f"seed is a whole number, got {seed!r}"
    for key, (low, high, unit) in EFFECT.items():
        value = take[key]
        if value is None and key != "pitch":
            continue
        if (
            isinstance(value, bool)
            or not isinstance(value, int | float)
            or not low <= value <= high
        ):
            return f"{key} is {low:g} to {high:g}{unit}, got {value!r}"
    return ""


def effect_run(
    http: httpx.Client,
    takes: list[dict[str, Any]],
    engines: list[str],
    voice: str = "",
    voices: list[dict[str, Any]] | None = None,
) -> tuple[str, str | None, dict[str, Any], list[bytes], list[str]]:
    """Every take voiced and processed by the first engine that voices them all, as `voice_run`
    voices a script: the engine, the voice that spoke, its options, each take's WAV and a
    warning for each take that stayed under its `min_length`. A take under it is voiced again
    with the next seed, up to TRIES times, and the longest kept, its seed in its settings.
    Raises ToolError naming each engine's failure, or an engine still out of GPU memory."""
    failures, on_gpu = [], gpu_engines()
    for base in engines:
        try:
            with _gpu(http, base, base in on_gpu):
                _, spoke, own, clip, options = _speaker(http, base, voice, voices or [])
                made, seeds, warnings = [], [], []
                for n, take in enumerate(takes, 1):
                    tried: list[tuple[int, int, bytes]] = []
                    for seed in range(take["seed"], take["seed"] + TRIES):
                        body: dict[str, Any] = {"model": "tts-1", "input": take["text"],
                                                "response_format": "wav", **options,
                                                "seed": seed}  # fmt: skip
                        if own:
                            body["voice"] = own
                        samples, rate = decode(_speak(http, base, body, clip))
                        settings = {k: take[k] for k in ("speed", "room", "cut")}
                        out = process(samples, rate, take["pitch"], **settings)
                        tried.append((len(out), seed, encode(out, rate)))
                        if len(out) >= (take["min_length"] or 0) * rate:
                            break
                    else:
                        long = f"min_length {take['min_length']:g} s"
                        warnings.append(f"take {n} stays under {long} after {TRIES} tries")
                    _, seed, audio = max(tried, key=lambda t: t[0])
                    made.append(audio)
                    seeds.append(seed)
                for take, seed in zip(takes, seeds, strict=True):
                    take["seed"] = seed  # the seed that made the kept take
                return base, spoke, options, made, warnings
        except OutOfMemory as exc:
            raise _out_of_memory(exc, voice) from exc
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            failures.append(f"{base}: {type(exc).__name__}: {exc}")
    raise ToolError("no speech engine voiced the effect. " + "; ".join(failures))


def effect_utterance(text: str) -> str | None:
    """The utterance an effect's input holds: a script's lines (its fenced JSON block, as a stage
    typed `script` writes it) joined with their pause directions taken out, else the whole text
    without its frontmatter. None for a script of only pauses: there is nothing to voice."""
    fenced = _FENCE.search(text)
    try:
        scenes = json.loads(fenced.group(1))["scenes"] if fenced else None
        said = [line["text"] for scene in scenes for line in scene["lines"]] if scenes else None
    except (ValueError, TypeError, KeyError):
        said = None
    if not said or not all(isinstance(t, str) for t in said):
        return " ".join(_FRONTMATTER.sub("", text).split())

    def pause(m: re.Match[str]) -> str:
        words = " ".join(m[1].split()).lower().rstrip(".!,")
        return " " if _PAUSE_WORDS.fullmatch(words) else m[0]

    return " ".join(_DIRECTION.sub(pause, " ".join(said)).split()) or None


def voice_effect(
    settings: Any,
    utterance: str | None,
    out: Path,
    order: list[str],
    voice: str,
    seed: int | None,
    assets_path: str,
) -> dict[str, Any]:
    """The speech tool's effect mode: writes `out` (the effect's JSON) and its takes beside it
    as `<out's stem>-<n>.wav`, replacing a rerun's; answers with each take's file, duration and
    settings. An `utterance` of None with no `text` declared voices no take and asks no engine."""
    if seed is not None and isinstance(settings, dict) and "seed" not in settings:
        settings = {**settings, "seed": seed}
    silent = utterance is None and not (isinstance(settings, dict) and "text" in settings)
    try:
        takes = effect_takes(settings, utterance or "")
    except ValueError as exc:
        if not silent:
            raise ToolError(str(exc)) from exc
        effect_takes(settings, "-")  # the settings are still checked; raises on a bad one
        takes = []
    voices, warnings = catalog(assets_path)
    engine, spoke, options, made, short = None, None, {}, [], []
    if takes:
        with _client() as http:
            engine, spoke, options, made, short = effect_run(
                http, takes, order, voice.strip(), voices
            )
    warnings += short
    out.parent.mkdir(parents=True, exist_ok=True)
    for old in out.parent.glob(f"{out.stem}-*.wav"):
        old.unlink()
    listed = []
    for n, (take, audio) in enumerate(zip(takes, made, strict=True), 1):
        file = out.parent / f"{out.stem}-{n}.wav"
        file.write_bytes(audio)
        samples, rate = decode(audio)
        listed.append({"file": file.name, "duration": round(len(samples) / rate, 3),
                       "settings": take})  # fmt: skip
    record = {"engine": engine, "voice": spoke, "chosen": voice.strip() or None,
              "options": options, "warnings": warnings, "takes": listed}  # fmt: skip
    out.write_text(json.dumps(record, indent=1))
    said = ", ".join(f"{t['file']} {t['duration']} s" for t in listed)
    return {
        "output": str(out),
        **record,
        "message": (
            f"{len(listed)} effect takes from {engine}" + (f" in {spoke}" if spoke else "")
            if listed
            else "no effect takes: the script holds only pauses"
        )
        + (f": {said}" if listed else "")
        + (f"; {'; '.join(warnings)}" if warnings else ""),
    }


def _client() -> httpx.Client:
    return httpx.Client(timeout=httpx.Timeout(600, connect=5))


@mcp.tool(
    description="Voice a script, one take per scene, with word timings and cut points. The"
    ' script is a fenced JSON block {"scenes": [{"id", "lines": [{"text", "pause_after"}]}]}, else'
    " paragraphs and sentences. In a line's text, (pause), (beat), (long pause) or (pause 1.5s)"
    " is silence, and a delivery direction such as (whispers), (laughs), (sighs), (excited),"
    " (sarcastically) or a tag such as [clear throat] reaches engines that support it."
)
def speech(
    idempotency_key: str,
    output_path: str,
    input_path: str = "",
    input_paths: list[str] | None = None,
    voice: str = "",
    engines: list[str] | None = None,
    seed: int | None = None,
    frontmatter: dict[str, Any] | None = None,
    assets_path: str = "",
    effect: dict[str, Any] | None = None,
    speed: float = 1.0,
) -> dict[str, Any]:
    """With `effect`, the vocal-effect mode (`voice_effect`): the input is the utterance unless
    the effect names its `text`. Otherwise the script is `input` (or the first of `inputs`).
    Writes `output_path` (timings.json) and the takes in `narration/` beside it. `engines`
    reorders or narrows SPEECH_ENDPOINTS; it cannot name an endpoint outside it, since the
    script is sent there. The voice is the stage's `voice`, else the script's, else the
    engine's default; timings.json records the one that spoke and the options it spoke with."""
    # ponytail: answers when done rather than as a long job; a few scenes take under a minute.
    del idempotency_key, frontmatter  # a rerun simply voices again; nothing is posted
    script = Path(input_path or (input_paths or [""])[0])
    if not script.is_file():
        raise ToolError(f"the speech stage needs an `input`, the script; {script} is no file")
    configured = endpoints()
    order = [e.rstrip("/") for e in engines] if engines else configured
    if foreign := [e for e in order if e not in configured]:
        raise ToolError(
            f"engines must be among SPEECH_ENDPOINTS ({', '.join(configured)}): {foreign}"
        )
    text = script.read_text()
    if not SPEED[0] <= speed <= SPEED[1]:
        raise ToolError(f"speed must be from {SPEED[0]} to {SPEED[1]}, got {speed}")
    if effect is not None and speed != 1:
        raise ToolError("an effect takes its pace as effect.speed, not params.speed")
    if effect is not None:
        utterance = effect_utterance(text)
        return voice_effect(effect, utterance, Path(output_path), order, voice, seed, assets_path)
    if False:  # pragma: no cover
        return voice_effect(effect, utterance, Path(output_path), order, voice, seed, assets_path)
    try:
        scenes = parse_script(text)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
    voices, warnings = catalog(assets_path)
    asked = voice.strip() or script_voice(text)
    if not voice.strip() and asked and all(v["name"] != asked for v in voices):
        warnings.append(f"the script's voice {asked} is not in the world's catalog")
        asked = ""
    with _client() as http:
        engine, spoke, options, takes = voice_run(http, scenes, order, asked, seed, voices, speed)
    warnings += dict.fromkeys(w for _, t in takes for w in t["check"]["warnings"])
    out = Path(output_path)
    folder = out.parent / "narration"
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.glob("*.wav"):
        old.unlink()
    for audio, timing in takes:
        (out.parent / timing["file"]).write_bytes(audio)
    timings = {
        "engine": engine,
        "voice": spoke,
        "chosen": asked or None,
        "options": options,
        "seed": seed,
        "speed": speed,
        "warnings": warnings,
        "takes": [t for _, t in takes],
    }
    out.write_text(json.dumps(timings, indent=1))
    joined = [
        f"{t['scene']} line {i + 1} runs into line {i + 2}"
        for t in timings["takes"]
        for i, line in enumerate(t["lines"])
        if line["joined_next"]
    ]
    seconds = round(sum(t["duration"] for t in timings["takes"]), 1)
    said = f" in {spoke}" if spoke else ""
    return {
        "output": str(out),
        "engine": engine,
        "voice": spoke,
        "takes": len(takes),
        "seconds": seconds,
        "joined": joined,
        "warnings": warnings,
        "message": f"{len(takes)} takes, {seconds} s, from {engine}{said}"
        + (f"; no silence to cut at: {', '.join(joined)}" if joined else "")
        + (f"; {'; '.join(warnings)}" if warnings else ""),
    }


@mcp.tool(
    description="The script type for one world: with a voice catalog in its assets, a `voice`"
    " to choose from among its voices."
)
def speech_types(world: str = "", assets_path: str = "") -> dict[str, Any]:
    """What the registry asks at check, run start and projection (issue 140)."""
    del world  # the assets folder is all the catalog needs
    voices, warnings = catalog(assets_path)
    names = ", ".join(v["name"] for v in voices)
    note = (
        f"The world has voices for speech: {names}. The judge of the swarm stage writing the"
        " script picks one per script (its `voice`) unless the speech stage fixes one with"
        " params.voice."
        if voices
        else ""
    )
    return {"types": {"script": script_type(voices)}, "note": note, "warnings": warnings}


if __name__ == "__main__":
    mcp.run("stdio")
