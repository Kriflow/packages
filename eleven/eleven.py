"""The eleven connector: a stdio MCP server that voices a cast's lines with ElevenLabs, designed
voices and saved ones, lays them into one voice track and times its words (README.md beside this
file).

The ElevenLabs calls, the quote, the design text and the track's assembly are ported from
voice-eleven (Kriflow/shortcraft-voice-eleven, src/voice_eleven/eleven.py and cli.py); the
signal measures are vendored in audio.py, keep them in step; its word timing asks a speech
engine's Whisper (ALIGN_ENDPOINT, the speech package's engine) to force-align the known text.

Money: only `eleven_design` and `eleven_takes` spend, and only with params.confirm, or on their
own when the quote is at most params.max_chars characters. Each
computes its quote first (the same one the `eleven` tool writes for a gate) and refuses when the
account's remaining characters, when readable, do not cover it. A call retried with the same
idempotency key reuses what it already made.

The key is ELEVENLABS_API_KEY, from the package's Setup (a world's own value wins over the
shared one); it is never written or returned: every error text is scrubbed of it. A world's
saved voices are its `eleven_voices/voices.json`, the Owned Folder the Manifest declares."""

import base64
import json
import math
import os
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

# librosa's numba caches next to its code by default, which the sandbox keeps read only
os.environ.setdefault("NUMBA_CACHE_DIR", str(Path(tempfile.gettempdir()) / "numba"))

KEY_ENV = "ELEVENLABS_API_KEY"
ALIGN_ENV = "ALIGN_ENDPOINT"
"""A speech engine's URL (the speech package's engine), whose Whisper times the words."""
DESIGN_MODEL, SPEAK_MODEL = "eleven_ttv_v4", "eleven_v4"  # ttv_v4 voices only sound right on v4
DIALOGUE = "/v1/text-to-dialogue/with-timestamps?output_format=mp3_44100_128"
VOICES = "eleven_voices"
"""The Owned Folder holding a world's saved voices, voices.json."""
LANGS = {"nepali": "ne", "english": "en", "hindi": "hi"}
MIN_DESIGN = 100  # the design endpoint wants 100+ characters of text
LEAD_IN, TAIL = 0.05, 0.15
"""Seconds kept before a line's first sound and after its last, as the speech package's cuts."""
WINDOW, SILENCE = 0.01, 0.02
"""A cut is silence when the RMS of the WINDOW seconds there is under SILENCE of full scale."""

mcp = MCPServer("eleven")


# ---- ElevenLabs ----


class ElevenError(RuntimeError):
    pass


def _key() -> str:
    k = os.environ.get(KEY_ENV)
    if not k:
        raise ElevenError(f"no ElevenLabs API key: set it on the package's Setup ({KEY_ENV})")
    return k


def scrub(text: str) -> str:
    k = os.environ.get(KEY_ENV)
    return text.replace(k, "***") if k else text


def call(path: str, body: dict | None = None, log: Path | None = None) -> dict:
    """POST body (or GET when None) to the API; returns the JSON. One line per paid call in
    `log`: time, path, billed characters, characters sent."""
    base = os.environ.get("ELEVENLABS_API_URL", "https://api.elevenlabs.io")
    data = None if body is None else json.dumps(body).encode()
    headers = {"xi-api-key": _key(), "Content-Type": "application/json"}
    req = urllib.request.Request(base + path, data=data, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=300) as r:
            cost = r.headers.get("character-cost") or r.headers.get("x-character-count") or "?"
            answer = json.loads(r.read())
    except urllib.error.HTTPError as e:
        said = e.read()[:400].decode(errors="replace")
        raise ElevenError(scrub(f"{path}: HTTP {e.code}: {said}")) from None
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise ElevenError(scrub(f"{path}: {e.__class__.__name__}: {e}")) from None
    if log and body is not None:
        sent = len(body.get("text") or body["inputs"][0]["text"])
        with open(log, "a") as f:
            f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')}\t{path}\t{cost}\t{sent} chars\n")
    return answer


def design(description: str, text: str, seed: int, log: Path) -> list[tuple[str, bytes]]:
    """Three unsaved previews of a voice made from words: [(generated_voice_id, mp3 bytes)].
    Same seed, same voice."""
    body = {"voice_description": description, "model_id": DESIGN_MODEL, "text": text}
    d = call("/v1/text-to-voice/design", {**body, "seed": seed}, log)
    return [(p["generated_voice_id"], base64.b64decode(p["audio_base_64"])) for p in d["previews"]]


def speak(voice_id: str, text: str, seed: int | None, log: Path) -> tuple[bytes, Any]:
    """One take of one line on a saved voice: (mp3 bytes, the API's character alignment)."""
    b: dict[str, Any] = {"inputs": [{"voice_id": voice_id, "text": text}], "model_id": SPEAK_MODEL}
    if seed is not None:
        b["seed"] = seed
    d = call(DIALOGUE, b, log)
    return base64.b64decode(d["audio_base64"]), d.get("alignment")


def account() -> dict[str, Any] | None:
    """The account's characters, or None when the key may not read it (no user_read)."""
    try:
        d = call("/v1/user/subscription")
    except ElevenError as e:
        if "user_read" in str(e):
            return None
        raise
    used, limit = d.get("character_count"), d.get("character_limit")
    left = limit - used if isinstance(used, int) and isinstance(limit, int) else None
    return {
        "used": used,
        "limit": limit,
        "remaining": left,
        "voice_slots_used": d.get("voice_slots_used"),
        "voice_limit": d.get("voice_limit"),
    }


# ---- the script ----


def lang_code(word: str) -> str | None:
    w = (word or "").strip().lower()
    return LANGS.get(w, w if len(w) == 2 else None)


def respell(text: str, table: dict | None) -> str:
    for a, b in (table or {}).items():
        text = text.replace(a, b)
    return text


def spoken(line: dict, table: dict | None) -> str:
    """What the voice is asked to say: delivery tag + text with the respelling map applied
    (captions keep the text)."""
    text = respell(line["text"], table)
    return f"[{line['tag']}] {text}" if line.get("tag") else text


def design_text(lines: list[dict], table: dict | None) -> tuple[str, int]:
    """All of a designed voice's lines in one preview, in order, joined by pauses; repeated until
    long enough (the repeats are cut off and never used)."""
    one = " ... ".join(spoken(ln, table) for ln in lines)
    reps = max(1, math.ceil(MIN_DESIGN / max(1, len(one))))
    return " ... ".join([one] * reps), reps


def saved_voices(assets_path: str) -> dict[str, dict]:
    """name -> entry from the world's eleven_voices/voices.json, keyed by its short name and by
    its name: a saved voice ({voice_id}) or a pinned designed one ({description, seed,
    preview})."""
    p = Path(assets_path or "/nonexistent") / VOICES / "voices.json"
    if not p.is_file():
        return {}
    try:
        entries = json.loads(p.read_text())
    except ValueError as e:
        raise ToolError(f"{VOICES}/voices.json is not JSON: {e}") from None
    out = {}
    for k, v in entries.items() if isinstance(entries, dict) else ():
        if isinstance(v, dict) and (v.get("voice_id") or v.get("description")):
            out[k] = out[v.get("name", k)] = v
    return out


class Script:
    """A voice.json: name, language, respell, cast {who: {saved | voice_id | description, seed,
    preview}}, lines [{line, who, text, tag, gap, seed, take}], tail."""

    def __init__(self, path: str, assets_path: str = "") -> None:
        self.path = Path(path)
        if not self.path.is_file():
            raise ToolError(
                f"the stage needs an `input`, the script (voice.json); {path} is no file"
            )
        try:
            self.d = json.loads(self.path.read_text())
            self.cast, self.lines = self.d["cast"], self.d["lines"]
        except (ValueError, KeyError, TypeError) as e:
            raise ToolError(f"the script is not a voice.json with cast and lines: {e}") from None
        for ln in self.lines:
            if not isinstance(ln, dict) or not {"line", "who", "text"} <= set(ln):
                raise ToolError(f"a line needs line, who and text: {ln}")
            if ln["who"] not in self.cast:
                raise ToolError(f"line {ln['line']}: {ln['who']} is not in the cast")
        saved = saved_voices(assets_path)
        for who, c in self.cast.items():  # a pinned designed voice speaks as a designed one
            pinned = saved.get(c.get("saved", "")) if isinstance(c, dict) else None
            if pinned and pinned.get("description"):
                keep = ("description", "seed", "preview")
                own = {k: v for k, v in c.items() if k != "saved"}
                self.cast[who] = {**{k: pinned[k] for k in keep if k in pinned}, **own}
        self.respell = self.d.get("respell", {})
        self.lang = lang_code(self.d.get("language", "ne")) or "ne"
        self.name = self.d.get("name", self.path.stem)
        self.assets_path = assets_path

    def of(self, who: str) -> list[dict]:
        return [ln for ln in self.lines if ln["who"] == who]

    def designed(self, who: list[str] | None = None) -> list[str]:
        names = [k for k, c in self.cast.items() if "description" in c]
        if bad := [w for w in who or [] if w not in names]:
            raise ToolError(f"not a designed voice of the cast (one with a description): {bad}")
        return [w for w in names if not who or w in who]

    def saved_lines(self, lines: list[str] | None = None) -> list[dict]:
        out = [ln for ln in self.lines if "description" not in self.cast[ln["who"]]]
        if bad := [x for x in lines or [] if x not in {ln["line"] for ln in out}]:
            raise ToolError(f"not a line of a saved voice: {bad}")
        return [ln for ln in out if not lines or ln["line"] in lines]

    def voice_id(self, who: str) -> str:
        c = self.cast[who]
        vid = c.get("voice_id") or saved_voices(self.assets_path).get(c.get("saved", ""), {}).get(
            "voice_id"
        )
        if not vid:
            raise ToolError(
                f"{who}: no saved voice named {c.get('saved')!r} in the world's"
                f" {VOICES}/voices.json, and no voice_id"
            )
        return vid


# ---- the quote ----


def quote(
    s: Script,
    step: str = "all",
    lines: list[str] | None = None,
    who: list[str] | None = None,
    done: set[str] = frozenset(),
) -> dict[str, Any]:
    """What a step would cost, as voice-eleven quotes it: the characters sent (a design sends
    all of a voice's lines, repeated to 100 characters, once for three previews; a take sends
    the tag and the respelled line), and the account's remaining characters when readable.
    `done` names what a retried call made already and will not make again."""
    if step not in ("all", "design", "takes"):
        raise ToolError(f"step is all, design or takes, not {step!r}")
    designs, takes = {}, {}
    if step in ("all", "design"):
        for w in s.designed(who):
            if w not in done:
                designs[w] = len(design_text(s.of(w), s.respell)[0])
    if step in ("all", "takes"):
        for ln in s.saved_lines(lines):
            if ln["line"] not in done:
                takes[ln["line"]] = len(spoken(ln, s.respell))
    chars = sum(designs.values()) + sum(takes.values())
    calls = len(designs) + len(takes)
    acct = account() if calls else None
    left = acct and acct["remaining"]
    enough = None if left is None else left >= chars
    msg = f"about {chars} characters of the ElevenLabs plan, {calls} call{'s' * (calls != 1)}"
    if designs:
        msg += f", {len(designs)} design{'s' * (len(designs) != 1)} of 3 previews"
    if left is not None:
        msg += f"; {left} remaining" + ("" if enough else ", NOT ENOUGH")
    elif calls:
        msg += "; the key cannot read the account's remaining characters"
    return {
        "characters": chars,
        "calls": calls,
        "design": designs,
        "takes": takes,
        "remaining": left,
        "limit": acct and acct["limit"],
        "enough": enough,
        "message": msg,
    }


def spend_ok(q: dict[str, Any], confirm: bool, max_chars: int | None = None) -> None:
    """Refuse to spend without a person's yes (params.confirm, behind a gate) or a cap the quote
    fits (params.max_chars, spending on its own up to that many characters), or with too few
    characters left."""
    if not confirm:
        if max_chars is not None and q["characters"] > max_chars:
            raise ToolError(
                f"{q['message']}. Nothing was made: over params.max_chars ({max_chars}), so this"
                " step needs params.confirm: true, after a gate on the `eleven` quote"
            )
        if max_chars is None:
            raise ToolError(
                f"{q['message']}. Nothing was made: this step spends, so it runs only with"
                " params.confirm: true, after a gate on the `eleven` quote, or within"
                " params.max_chars"
            )
    if q["enough"] is False:
        raise ToolError(f"{q['message']}. Nothing was made")


def made(folder: Path, tool: str, key: str) -> tuple[dict, Any]:
    """What a call with this idempotency key made before it stopped, and how to record more, so
    a retried call never pays twice."""
    f = folder / f".{tool}-made.json"
    d = json.loads(f.read_text()) if f.is_file() else {}
    done = d.get("done", {}) if d.get("key") == key else {}

    def mark(name: str, entry: Any) -> None:
        done[name] = entry
        f.write_text(json.dumps({"key": key, "done": done}, ensure_ascii=False))

    return done, mark


def _out(output_path: str) -> Path:
    if not output_path:
        raise ToolError("the stage needs an `output`, a file name such as quote.json")
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    return out


def _write(out: Path, data: Any) -> None:
    out.write_text(json.dumps(data, ensure_ascii=False, indent=1))


def _eleven(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except ElevenError as e:
        raise ToolError(scrub(str(e))) from None


# ---- the voice track ----


def load_take(spec: str, base: Path):
    """A take file, optionally `file@start-end`, relative to `base`."""
    import audio as A

    f, _, rng = spec.partition("@")
    y = A.load(base / f)
    if rng:
        a, b = map(float, rng.split("-"))
        y = y[int(a * A.SR) : int(b * A.SR)]
    return y


def cut_preview(y, lines: list[dict], reps: int) -> list[tuple[float, float]]:
    """Ranges of a preview's first len(lines) segments; it speaks the lines `reps` times over."""
    import audio as A

    w = [max(1, len(A.norm(" ".join(A.words_of(ln["text"]))))) for ln in lines] * reps
    return A.cut_points(y, len(w), w)[: len(lines)]


def _quiet(track, at: float) -> bool:
    import audio as A
    import numpy as np

    i = max(0, int(at * A.SR))
    w = track[i : i + int(WINDOW * A.SR)]
    return not len(w) or float(np.sqrt(np.mean(np.square(w)))) < SILENCE


QUIET, PROBE_SR, KEEP = 1e-3, 8000, 0.15
"""Near silence as chada2d's silence-in-line lint measures it (chada2d src/lint.mjs, SILENCE and
silences(): samples under 1e-3, -60 dBFS, on the track at 8 kHz); KEEP seconds of a pause stay."""


def quiet_runs(probe, t0: float, t1: float) -> list[tuple[float, float]]:
    """(start, end) of the runs of near silence in `probe` (the track at PROBE_SR) from t0 to t1,
    as chada2d's silences() walks them."""
    import numpy as np

    a, z = max(0, round(t0 * PROBE_SR)), min(len(probe), round(t1 * PROBE_SR))
    if z <= a:
        return []
    q = np.concatenate([[False], np.abs(probe[a:z]) < QUIET, [False]])
    d = np.diff(q.astype(np.int8))
    return [
        ((a + i) / PROBE_SR, (a + j) / PROBE_SR)
        for i, j in zip(*[np.where(d == s)[0] for s in (1, -1)], strict=True)
    ]


def sentence_pause(line: dict, words: list[dict], end: float) -> bool:
    """chada2d's sentencePause: a pause ending at `end` is a sentence break when the next word
    starts within 0.15 s of it and the line's text puts a sentence end (। ? ! .) before it."""
    tok = (line.get("text") or "").split()
    k = next((i for i, w in enumerate(words) if w["start"] >= end - 0.15), -1)
    return (
        len(tok) == len(words)
        and k > 0
        and words[k]["start"] - end <= 0.15
        and tok[k - 1][-1:] in ("।", "?", "!", ".")
    )


def shorten_pauses(
    track, rows: list[dict], words: list[dict], max_pause: float, probe, sr: int = 48000
):
    """Each run of near silence over `max_pause` s between a line's first and last word (its
    start and end without words), not at a sentence break, cut to KEEP s; every later line and
    word time moves up. Returns (track, rows, words, seconds cut); the inputs are not changed."""
    import numpy as np

    cuts = []
    for L in rows:
        lw = [w for w in words if w["line"] == L["line"]]
        t0 = max(L["start"], lw[0]["start"]) if lw else L["start"]
        t1 = min(L["end"], lw[-1]["end"]) if lw else L["end"]
        for a, b in quiet_runs(probe, t0, t1):
            if b - a > max_pause and not sentence_pause(L, lw, b):
                cuts.append((round((a + KEEP / 2) * sr), round((b - KEEP / 2) * sr)))
    if not cuts:
        return track, rows, words, 0.0

    def moved(t: float) -> float:
        i = t * sr
        return round((i - sum(min(max(i - c0, 0), c1 - c0) for c0, c1 in cuts)) / sr, 3)

    keep = np.ones(len(track), bool)
    for c0, c1 in cuts:
        keep[c0:c1] = False
    rows = [{**r, "start": moved(r["start"]), "end": moved(r["end"])} for r in rows]
    words = [{**w, "start": moved(w["start"]), "end": moved(w["end"])} for w in words]
    return track[keep], rows, words, sum(c1 - c0 for c0, c1 in cuts) / sr


def timings(track, lines: list[dict], words: list[dict], file: str, name: str) -> dict[str, Any]:
    """timings.json in the speech package's shape, one take for the whole track: per line its
    words in Remotion's Caption shape (ms; `confidence` Whisper's probability), `cut_in` and
    `cut_out` (its sound, LEAD_IN before and TAIL after, never past the middle of the silence to
    its neighbours) and `joined_next` when a cut there is not silence."""
    import audio as A

    dur = len(track) / A.SR
    rows, heard, warnings = [], 0, []
    for k, L in enumerate(lines):
        prev = lines[k - 1]["end"] if k else None
        nxt = lines[k + 1]["start"] if k + 1 < len(lines) else None
        cut_in = max(L["start"] - LEAD_IN, 0.0 if prev is None else (prev + L["start"]) / 2)
        cut_out = min(L["end"] + TAIL, dur if nxt is None else (L["end"] + nxt) / 2)
        ws = [w for w in words if w["line"] == L["line"]]
        heard += sum(w["prob"] >= A.HEARD for w in ws)
        if unheard := [w["word"] for w in ws if w["prob"] < A.HEARD]:
            warnings.append(f"line {L['line']}: Whisper did not hear {', '.join(unheard)}")
        rows.append(
            {
                "line": L["line"],
                "who": L.get("who"),
                "text": L["text"],
                "pause_after": round((dur if nxt is None else nxt) - L["end"], 3),
                "directions": [L["tag"]] if L.get("tag") else [],
                "unrecognized": [],
                "cut_in": round(cut_in, 3),
                "cut_out": round(cut_out, 3),
                "words": [
                    {
                        "text": (" " if i else "") + w["word"],
                        "startMs": round(w["start"] * 1000),
                        "endMs": round(w["end"] * 1000),
                        "timestampMs": None,
                        "confidence": w["prob"],
                    }
                    for i, w in enumerate(ws)
                ],
            }
        )
    for a, b in zip(rows, [*rows[1:], None], strict=True):
        a["joined_next"] = b is not None and not (
            _quiet(track, a["cut_out"] - WINDOW) and _quiet(track, b["cut_in"])
        )
    coverage = round(heard / len(words), 3) if words else None
    return {
        "engine": "elevenlabs",
        "voice": None,
        "chosen": None,
        "options": None,
        "seed": None,
        "speed": 1.0,
        "warnings": warnings,
        "takes": [
            {
                "scene": name,
                "file": file,
                "duration": round(dur, 3),
                "lines": rows,
                "check": {"coverage": coverage, "retries": 0, "warnings": warnings},
            }
        ],
    }


def word_times(track, lines: list[dict], lang: str, respelled=None, snap: bool = True) -> list:
    import audio as A

    endpoint = os.environ.get(ALIGN_ENV, "").strip()
    if not endpoint:
        raise ToolError(
            f"cannot time the words: no aligner; set Aligner on the package's Setup ({ALIGN_ENV}),"
            " a speech engine's URL, or params.align: false to skip it"
        )
    try:
        return A.align_lines(track, lines, lang, endpoint, respelled=respelled, snap=snap)
    except A.AlignError as e:
        raise ToolError(f"cannot time the words: {e}") from e


# ---- tools ----


@mcp.tool(
    description="Quote what voicing a script (voice.json) costs on ElevenLabs: characters, calls"
    " and the account's remaining characters. Spends nothing; put a gate after it."
)
def eleven(
    idempotency_key: str = "",
    output_path: str = "",
    input_path: str = "",
    input_paths: list[str] | None = None,
    assets_path: str = "",
    frontmatter: dict[str, Any] | None = None,
    step: str = "all",
    lines: list[str] | None = None,
    who: list[str] | None = None,
) -> dict[str, Any]:
    del idempotency_key, frontmatter
    s = Script(input_path or (input_paths or [""])[0], assets_path)
    q = _eleven(quote, s, step, lines, who)
    _write(_out(output_path), q)
    return {"output": output_path, **q}


@mcp.tool(description="The ElevenLabs account's characters used, limit and remaining.")
def eleven_credits(
    idempotency_key: str = "",
    output_path: str = "",
    input_path: str = "",
    input_paths: list[str] | None = None,
    assets_path: str = "",
    frontmatter: dict[str, Any] | None = None,
) -> dict[str, Any]:
    del idempotency_key, frontmatter, input_path, input_paths, assets_path
    a = _eleven(account)
    if a is None:
        said = "the key cannot read the account (it lacks the user_read permission)"
        a = {"used": None, "limit": None, "remaining": None, "message": said}
    else:
        a["message"] = f"{a['used']} of {a['limit']} characters used, {a['remaining']} remaining"
    if output_path:
        _write(_out(output_path), a)
    return a


@mcp.tool(
    description="PAID. Design previews for the script's designed voices (a description and a"
    " seed): three per voice, to pick one at a gate. Only with params.confirm: true, or when"
    " the quote is at most params.max_chars characters."
)
def eleven_design(
    idempotency_key: str = "",
    output_path: str = "",
    input_path: str = "",
    input_paths: list[str] | None = None,
    assets_path: str = "",
    frontmatter: dict[str, Any] | None = None,
    who: list[str] | None = None,
    confirm: bool = False,
    max_chars: int | None = None,
) -> dict[str, Any]:
    del frontmatter
    s = Script(input_path or (input_paths or [""])[0], assets_path)
    out = _out(output_path)
    done, mark = made(out.parent, "design", idempotency_key)
    q = _eleven(quote, s, "design", who=who, done=set(done))
    spend_ok(q, confirm, max_chars)
    folder = out.parent / "design"
    folder.mkdir(exist_ok=True)
    for w in s.designed(who):
        if w in done:
            continue
        c = s.cast[w]
        if not isinstance(c.get("seed"), int):
            raise ToolError(f"{w}: a designed voice needs an integer seed")
        text, reps = design_text(s.of(w), s.respell)
        previews = _eleven(design, c["description"], text, c["seed"], out.parent / "credits.log")
        files = []
        for i, (_, mp3) in enumerate(previews, 1):
            (folder / f"{w}_{i}.mp3").write_bytes(mp3)
            files.append(str(folder / f"{w}_{i}.mp3"))
        entry = {"seed": c["seed"], "description": c["description"], "text": text, "reps": reps}
        mark(w, {**entry, "ids": [g for g, _ in previews], "previews": files})
    result = {"cast": done, "quote": q}
    _write(out, result)
    names = ", ".join(done)
    return {
        "output": str(out),
        "cast": done,
        "characters": q["characters"],
        "message": f"previews for {names}; line them up with eleven_lineup, then pick one per"
        ' voice at a gate, as "' + next(iter(done), "X") + ': 2", for eleven_pick',
    }


@mcp.tool(
    description="PAID. One take of each line of a saved voice (the world's eleven_voices or a"
    " voice_id), on eleven_v4. Only with params.confirm: true, or when the quote is at most"
    " params.max_chars characters."
)
def eleven_takes(
    idempotency_key: str = "",
    output_path: str = "",
    input_path: str = "",
    input_paths: list[str] | None = None,
    assets_path: str = "",
    frontmatter: dict[str, Any] | None = None,
    lines: list[str] | None = None,
    take: int = 1,
    confirm: bool = False,
    max_chars: int | None = None,
) -> dict[str, Any]:
    del frontmatter
    s = Script(input_path or (input_paths or [""])[0], assets_path)
    out = _out(output_path)
    done, mark = made(out.parent, f"takes-t{take}", idempotency_key)
    todo = [ln for ln in s.saved_lines(lines) if ln["line"] not in done]
    ids = {ln["who"]: s.voice_id(ln["who"]) for ln in todo}  # every voice known before paying
    q = _eleven(quote, s, "takes", lines=lines, done=set(done))
    spend_ok(q, confirm, max_chars)
    folder = out.parent / "takes"
    folder.mkdir(exist_ok=True)
    for ln in todo:
        text = spoken(ln, s.respell)
        log = out.parent / "credits.log"
        mp3, ali = _eleven(speak, ids[ln["who"]], text, ln.get("seed"), log)
        f = folder / f"{ln['line']}_t{take}.mp3"
        f.write_bytes(mp3)
        meta = {"line": ln["line"], "who": ln["who"], "text": text, "alignment": ali}
        f.with_suffix(".json").write_text(json.dumps(meta, ensure_ascii=False))
        mark(ln["line"], {"file": str(f), "text": text, "take": take})
    _write(out, {"takes": done, "quote": q})
    return {
        "output": str(out),
        "takes": len(done),
        "characters": q["characters"],
        "message": f"{len(done)} takes; {q['characters']} characters",
    }


@mcp.tool(
    description="Lay the lines' takes into one voice track and time its words: cuts each"
    " designed voice's picked preview into its lines, writes <name>-voice.wav, <name>-lines.json,"
    " <name>-words.json and timings.json in the speech package's shape. Spends nothing."
)
def eleven_assemble(
    idempotency_key: str = "",
    output_path: str = "",
    input_path: str = "",
    input_paths: list[str] | None = None,
    assets_path: str = "",
    frontmatter: dict[str, Any] | None = None,
    pick: dict[str, int] | None = None,
    align: bool = True,
    snap: bool = True,
    max_pause: float | None = None,
) -> dict[str, Any]:
    """Inputs: the script first, then the takes.json and design.json of earlier steps (in any
    order). A line's take is its own `take` in the script (relative to the script), else its
    takes.json entry, else for a designed voice its segment of the picked preview (params.pick,
    else the cast's `preview`). With max_pause, a pause inside a line longer than that is cut to
    KEEP s unless it is a sentence break (shorten_pauses), after the words are timed."""
    del idempotency_key, frontmatter
    import audio as A
    import numpy as np
    import soundfile as sf

    paths = [p for p in [input_path, *(input_paths or [])] if p]
    if not paths:
        raise ToolError("the stage needs inputs: the script, then takes.json and design.json")
    s = Script(paths[0], assets_path)
    takes, designs = {}, {}
    for p in paths[1:]:
        d = json.loads(Path(p).read_text())
        takes.update(d.get("takes") or {})
        designs.update(d.get("cast") or {})
    out = _out(output_path)
    folder = out.parent / "takes"
    folder.mkdir(exist_ok=True)
    pick = pick or {}
    clips = {}
    for w in {ln["who"] for ln in s.lines if "description" in s.cast[ln["who"]]}:
        own = [ln for ln in s.of(w) if not ln.get("take")]
        if not own:
            continue
        if w not in designs:
            raise ToolError(f"{w} is a designed voice: give eleven_assemble its design.json")
        p = int(pick.get(w) or s.cast[w].get("preview") or 1)
        previews = designs[w]["previews"]
        if not 1 <= p <= len(previews):
            raise ToolError(f"{w}: preview {p} is not one of 1 to {len(previews)}")
        y = A.load(previews[p - 1])
        ranges = cut_preview(y, s.of(w), designs[w].get("reps", 1))
        for ln, (a, b) in zip(s.of(w), ranges, strict=True):
            f = folder / f"{ln['line']}_p{p}.wav"
            sf.write(f, y[int(a * A.SR) : int(b * A.SR)], A.SR)
            clips[ln["line"]] = str(f)
    segs, t, rows = [], 0.0, []
    for ln in s.lines:
        if ln.get("take"):
            spec, base = ln["take"], s.path.parent
        elif ln["line"] in clips or ln["line"] in takes:
            spec, base = clips.get(ln["line"]) or takes[ln["line"]]["file"], Path("/")
        else:
            raise ToolError(f"line {ln['line']} has no take: run eleven_takes, or give its take")
        y = load_take(spec, base)
        t0, t1 = A.edges(y)
        s0 = max(0, t0 - 0.03)
        y = y[int(s0 * A.SR) : int(min(len(y) / A.SR, t1 + 0.08) * A.SR)].copy()
        fade = int(0.01 * A.SR)
        y[:fade] *= np.linspace(0, 1, fade)
        y[-fade:] *= np.linspace(1, 0, fade)
        t += ln.get("gap", 0.5)
        segs.append((t - (t0 - s0), y))
        row = {k: v for k, v in ln.items() if k not in ("gap", "tag", "seed")}
        row.update(start=round(t, 3), end=round(t + t1 - t0, 3), take=spec)
        if ln.get("tag"):
            row["tag"] = ln["tag"]
        rows.append(row)
        t += t1 - t0
    end = t + s.d.get("tail", 1.0)
    track = np.zeros(int(end * A.SR) + A.SR, np.float32)
    for at, y in segs:
        i = int(at * A.SR)
        track[i : i + len(y)] += y
    track = track[: int(end * A.SR)]
    words = []
    if align:
        said = [respell(r["text"], s.respell) for r in rows]
        words = word_times(track, rows, s.lang, said, snap)
    if max_pause:
        import librosa

        probe = librosa.resample(track, orig_sr=A.SR, target_sr=PROBE_SR)
        track, rows, words, cut = shorten_pauses(track, rows, words, max_pause, probe, A.SR)
        end -= cut
    wav = out.parent / f"{s.name}-voice.wav"
    sf.write(wav, track, A.SR)
    lines_rows = [{k: v for k, v in r.items() if k != "tag"} for r in rows]
    _write(out.parent / f"{s.name}-lines.json", lines_rows)
    if align:
        _write(out.parent / f"{s.name}-words.json", A.plain(words))
    data = timings(track, rows, words, wav.name, s.name)
    _write(out, data)
    return {
        "output": str(out),
        "voice": str(wav),
        "seconds": round(end, 2),
        "lines": len(rows),
        "warnings": data["warnings"],
        "message": f"{len(rows)} lines, {round(end, 2)} s"
        + ("" if align else ", words not timed")
        + (f"; {'; '.join(data['warnings'])}" if data["warnings"] else ""),
    }


def _earlier(paths: list[str]) -> tuple[dict, dict, list[str]]:
    """The designed voices' previews (design.json's cast), every take made per line as
    {line: {take: entry}} (each takes.json; name a second take stage's output takes2.json) and
    the texts of the other inputs (a gate's decision.md), from a stage's inputs after the
    script."""
    designs: dict = {}
    takes: dict = {}
    texts: list[str] = []
    for p in paths:
        raw = Path(p).read_text()
        try:
            d = json.loads(raw)
        except ValueError:
            texts.append(raw)
            continue
        designs.update(d.get("cast") or {})
        for line, e in (d.get("takes") or {}).items():
            takes.setdefault(line, {})[int(e.get("take", 1))] = e
    return designs, takes, texts


def _listen(y, lang: str, align: bool) -> str | None:
    """What the Aligner's Whisper hears in a clip (48 kHz), or None when not asked."""
    import audio as A
    import librosa

    if not align:
        return None
    endpoint = os.environ.get(ALIGN_ENV, "").strip()
    if not endpoint:
        raise ToolError(
            f"cannot read the line-up back: no aligner; set Aligner on the package's Setup"
            f" ({ALIGN_ENV}), a speech engine's URL, or params.align: false to skip it"
        )
    try:
        return A.transcribe(librosa.resample(y, orig_sr=A.SR, target_sr=16000), lang, endpoint)
    except A.AlignError as e:
        raise ToolError(f"cannot read the line-up back: {e}") from e


def _join(path: Path, clips: list) -> list[float]:
    """One mp3 of the clips, each after as many beeps as its number (1, 2, 3...) and followed by
    0.8 s of quiet; answers where each clip starts, in seconds."""
    import audio as A
    import numpy as np
    import soundfile as sf

    parts, starts, t = [], [], 0.0
    for n, y in clips:
        label = A.beeps(n)
        starts.append(round(t + len(label) / A.SR, 2))
        parts += [label, y, np.zeros(int(0.8 * A.SR), np.float32)]
        t += (len(label) + len(y)) / A.SR + 0.8
    path.parent.mkdir(parents=True, exist_ok=True)
    sf.write(path, np.concatenate(parts).astype(np.float32), A.SR, format="MP3")
    return starts


def _cell(value: Any) -> str:
    return (
        "-" if value is None else (str(value).replace("|", "/").replace("\n", " ") or "(nothing)")
    )


@mcp.tool(
    description="Line-ups to pick by ear at a gate: each designed voice's three previews (from"
    " design.json) read back by the Aligner's Whisper and joined into lineup/<who>.mp3, and every"
    " line's takes (from takes.json, takes2.json...) into lineup/takes.mp3, a beep per number"
    " before each; the output (line-up.md) lists them with what Whisper heard and its CER."
    " Spends nothing."
)
def eleven_lineup(
    idempotency_key: str = "",
    output_path: str = "",
    input_path: str = "",
    input_paths: list[str] | None = None,
    assets_path: str = "",
    frontmatter: dict[str, Any] | None = None,
    who: list[str] | None = None,
    lines: list[str] | None = None,
    language: str = "",
    align: bool = True,
) -> dict[str, Any]:
    del idempotency_key, frontmatter
    import audio as A

    paths = [p for p in [input_path, *(input_paths or [])] if p]
    if len(paths) < 2:
        raise ToolError("the stage needs inputs: the script, then design.json and/or takes.json")
    s = Script(paths[0], assets_path)
    designs, takes, _ = _earlier(paths[1:])
    lang = "auto" if language == "auto" else lang_code(language) if language else s.lang
    if not lang:
        raise ToolError(f"no Whisper language for {language!r}: a two-letter code, as ne, or auto")
    out = _out(output_path)
    md = [f"# Line-up: {s.name}", ""]
    md += [
        "A beep per number before each clip: one beep, preview or take 1; two, 2; three, 3.",
        "CER is coarse (Whisper misspells Nepali); listen, don't pick by it.",
        "",
    ]
    files, picks = [], []
    for w in [w for w in s.designed(who) if w in designs]:
        target = " ".join(respell(ln["text"], s.respell) for ln in s.of(w))
        clips, rows = [], []
        for n, f in enumerate(designs[w]["previews"], 1):
            y = A.load(f)
            try:  # the first time through the lines; the rest repeats them
                ranges = cut_preview(y, s.of(w), designs[w].get("reps", 1))
                y, whole = y[int(ranges[0][0] * A.SR) : int(ranges[-1][1] * A.SR)], False
            except ValueError:
                whole = True
            heard = _listen(y, lang, align)
            cer = None if heard is None else A.cer(target * (1 + whole), heard)
            clips.append((n, y))
            rows.append((n, heard, cer, whole))
        mp3 = out.parent / "lineup" / f"{w}.mp3"
        starts = _join(mp3, clips)
        files.append(str(mp3))
        picks.append(f"{w}: 1")
        c = s.cast[w]
        md += [
            f"## {w}: lineup/{w}.mp3",
            "",
            f"{c['description']} (seed {c.get('seed')})",
            "",
            f"Says: {target}",
            "",
            "| Preview | At | Heard | CER |",
            "|---|---|---|---|",
        ]
        for (n, heard, cer, whole), at in zip(rows, starts, strict=True):
            uncut = " (uncut, the repeats too)" if whole else ""
            md.append(f"| {n} | {at} s | {_cell(heard)}{uncut} | {_cell(cer)} |")
        md.append("")
    by_line = {ln["line"]: ln for ln in s.lines}
    chosen = [x for x in by_line if x in takes and (not lines or x in lines)]
    if chosen:
        clips, rows = [], []
        for x in chosen:
            target = respell(by_line[x]["text"], s.respell)
            for n, e in sorted(takes[x].items()):
                y = A.load(e["file"])
                t0, t1 = A.edges(y)
                y = y[int(max(0, t0 - 0.03) * A.SR) : int((t1 + 0.08) * A.SR)]
                heard = _listen(y, lang, align)
                clips.append((n, y))
                rows.append(
                    (
                        x,
                        by_line[x]["who"],
                        n,
                        heard,
                        None if heard is None else A.cer(target, heard),
                    )
                )
        mp3 = out.parent / "lineup" / "takes.mp3"
        starts = _join(mp3, clips)
        files.append(str(mp3))
        picks += [f"{x}: 2" for x in chosen if len(takes[x]) > 1][:1]
        md += [
            "## Takes: lineup/takes.mp3",
            "",
            "| Line | Who | Take | At | Heard | CER |",
            "|---|---|---|---|---|---|",
        ]
        for (x, wh, n, heard, cer), at in zip(rows, starts, strict=True):
            md.append(f"| {x} | {wh} | {n} | {at} s | {_cell(heard)} | {_cell(cer)} |")
        md.append("")
    if not files:
        raise ToolError("nothing to line up: no designed voice in design.json, no takes.json")
    md += [f"Pick in the gate's note, as `{', '.join(picks)}`; eleven_pick reads it.", ""]
    out.write_text("\n".join(md))
    return {"output": str(out), "lineups": files, "message": f"{len(files)} line-ups"}


def _picked(texts: list[str], names: list[str]) -> dict[str, int]:
    """`J: 2, W: 1` (or `J=2`) in a gate's note, for the names given (any case); a decision's
    frontmatter is skipped."""
    import re

    by = {n.lower(): n for n in names}
    out = {}
    for t in texts:
        if t.startswith("---"):
            t = t.split("\n---", 1)[-1]
        for k, v in re.findall(r"([A-Za-z][\w-]*)\s*[:=]\s*(\d+)", t):
            if k.lower() in by:
                out[by[k.lower()]] = int(v)
    return out


@mcp.tool(
    description="The picks from a gate: inputs the script, design.json, takes.json(s) and the"
    " gate's decision.md, whose note names a preview per designed voice and a take per line, as"
    " `J: 2, W: 1, H3: 2`. Writes the script with the picks (output voice.json: each designed"
    " voice's preview, each picked line's take) and pins each picked designed voice in the"
    " world's eleven_voices/voices.json. Spends nothing."
)
def eleven_pick(
    idempotency_key: str = "",
    output_path: str = "",
    input_path: str = "",
    input_paths: list[str] | None = None,
    assets_path: str = "",
    frontmatter: dict[str, Any] | None = None,
    pick: dict[str, int] | None = None,
    save: bool = True,
) -> dict[str, Any]:
    del idempotency_key, frontmatter
    paths = [p for p in [input_path, *(input_paths or [])] if p]
    if len(paths) < 2:
        raise ToolError("the stage needs inputs: the script, design.json and the gate's decision")
    s = Script(paths[0], assets_path)
    designs, takes, texts = _earlier(paths[1:])
    designed = [w for w in s.designed() if w in designs]
    lines = [x for x in (ln["line"] for ln in s.lines) if x in takes]
    picks = {**_picked(texts, designed + lines), **(pick or {})}
    if bad := [k for k in picks if k not in designed + lines]:
        raise ToolError(f"{bad}: neither a designed voice in design.json nor a line with takes")
    d = json.loads(s.path.read_text())  # the script as written, saved voices not expanded
    missing = []
    for w in designed:
        p = picks.get(w) or s.cast[w].get("preview")
        if not p:
            missing.append(w)
        elif not 1 <= p <= len(designs[w]["previews"]):
            raise ToolError(f"{w}: preview {p} is not one of 1 to {len(designs[w]['previews'])}")
        else:
            d["cast"][w]["preview"] = p
    if missing:
        raise ToolError(
            f"no preview picked for {', '.join(missing)}: the note says it, as `"
            + ", ".join(f"{w}: 2" for w in missing)
            + "`"
        )
    for ln in d["lines"]:
        if ln["line"] in picks and ln["line"] in lines:
            n = picks[ln["line"]]
            if n not in takes[ln["line"]]:
                raise ToolError(f"line {ln['line']} has no take {n}: {sorted(takes[ln['line']])}")
            ln["take"] = takes[ln["line"]][n]["file"]
    out = _out(output_path)
    _write(out, d)
    pinned = []
    if save and assets_path:
        f = Path(assets_path) / VOICES / "voices.json"
        voices = json.loads(f.read_text()) if f.is_file() else {}
        for w in [w for w in designed if w in picks]:
            c, p = s.cast[w], picks[w]
            key = c.get("slug") or w
            old = voices.get(key)
            if isinstance(old, dict) and (
                old.get("voice_id")
                or (old.get("description"), old.get("seed")) != (c["description"], c.get("seed"))
            ):
                key = f"{key}-{s.name}"  # never over another voice
            voices[key] = {
                "name": c.get("name", key),
                "description": c["description"],
                "seed": c.get("seed"),
                "preview": p,
                "generated_voice_id": (designs[w].get("ids") or [None] * p)[p - 1],
                "from": f"{s.name} design {w}_{p} ({DESIGN_MODEL}, seed {c.get('seed')}),"
                f" picked at a gate {time.strftime('%Y-%m-%d')}",
            }
            pinned.append(key)
        if pinned:
            try:
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text(json.dumps(voices, ensure_ascii=False, indent=1))
            except OSError as e:
                raise ToolError(
                    f"cannot pin the voices in {VOICES}/voices.json ({e}): the folder must be the"
                    " sandbox's user's (chown -R root:root in Docker); the picked voice.json is"
                    " written"
                ) from None
    said = ", ".join(f"{k} {v}" for k, v in picks.items()) or "the cast's previews"
    return {
        "output": str(out),
        "picks": picks,
        "pinned": pinned,
        "message": f"picked {said}" + (f"; pinned {', '.join(pinned)}" if pinned else ""),
    }


@mcp.tool(
    description="Time the words of any voice track: inputs the track (WAV) and its lines.json"
    " ([{line, who, text, start, end}]); writes timings.json in the speech package's shape and"
    " words.json beside it. Spends nothing."
)
def eleven_align(
    idempotency_key: str = "",
    output_path: str = "",
    input_path: str = "",
    input_paths: list[str] | None = None,
    assets_path: str = "",
    frontmatter: dict[str, Any] | None = None,
    language: str = "ne",
    snap: bool = True,
) -> dict[str, Any]:
    del idempotency_key, frontmatter, assets_path
    import audio as A

    paths = [p for p in [input_path, *(input_paths or [])] if p]
    if len(paths) != 2:
        raise ToolError("eleven_align takes two inputs: the voice track and its lines.json")
    track = A.load(paths[0])
    lines = json.loads(Path(paths[1]).read_text())
    lang = lang_code(language)
    if not lang:
        raise ToolError(f"no Whisper language for {language!r}: a two-letter code, as ne")
    words = word_times(track, lines, lang, snap=snap)
    out = _out(output_path)
    _write(out.parent / "words.json", A.plain(words))
    file = os.path.relpath(paths[0], out.parent)
    data = timings(track, lines, words, file, Path(paths[0]).stem)
    _write(out, data)
    return {"output": str(out), "words": len(words), "warnings": data["warnings"]}


@mcp.tool(description="The Setup test: is the API key accepted.")
def check_setup() -> dict[str, Any]:
    try:
        a = account()
    except ElevenError as e:
        return {"ok": False, "message": scrub(str(e))}
    if a is None:
        return {
            "ok": True,
            "message": "The key works but cannot read the account (no user_read permission):"
            " quotes will not show the remaining characters.",
        }
    return {"ok": True, "message": f"{a['remaining']} of {a['limit']} characters remaining."}


if __name__ == "__main__":
    mcp.run("stdio")
