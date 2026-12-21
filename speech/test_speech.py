"""The speech connector against fake engines: order and fallback, words matched to the script,
cut points and the flag for joins with no silence, and the package installed through the real
install path, given to a world as a default and started over stdio MCP."""

import base64
import fcntl
import io
import json
import math
import re
import threading
import time
import wave
from array import array
from collections.abc import Callable, Iterator
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import jsonschema
import pytest
import speech as sp
from mcp.server.mcpserver.exceptions import ToolError

from kriflow_connectors import (
    MIGRATIONS,
    Connectors,
    Credentials,
    FakeTransport,
    McpTransport,
    SqliteStorage,
    read_manifest,
)
from kriflow_kernel import MIGRATIONS as KERNEL_MIGRATIONS
from kriflow_kernel.sqlite import connect, migrate

RATE = 16000
SCRIPT = """# The hedgehog

```json
{"scenes": [
  {"id": "hook", "lines": [{"text": "Who sleeps?", "pause_after": 0.5}, {"text": "Good night."}]},
  {"id": "fact", "lines": [{"text": "A hedgehog."}]}
]}
```
"""


def wav(parts: list[tuple[float, bool]]) -> bytes:
    """A 16-bit mono WAV of (seconds, loud) parts: a loud part is a tone, the rest silence."""
    samples = bytearray()
    for seconds, loud in parts:
        for i in range(int(seconds * RATE)):
            value = int(12000 * math.sin(2 * math.pi * 220 * i / RATE)) if loud else 0
            samples += value.to_bytes(2, "little", signed=True)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(bytes(samples))
    return buf.getvalue()


# Two lines with a 0.3 s silence between them: words 0-0.5, 0.5-1.0 | 1.3-1.6, 1.6-2.0.
SPOKEN = wav([(1.0, True), (0.3, False), (0.7, True), (0.2, False)])
WORDS = [("who", 0.0, 0.5), ("sleeps", 0.5, 1.0), ("Good", 1.3, 1.6), ("night", 1.6, 2.0)]


def said(text: str, upto: int | None = None) -> tuple[bytes, list[tuple[str, float, float]]]:
    """A take of `text` (its [tags] unsaid) and when each word was said: 0.1 s of silence, then
    each word a 0.4 s tone and 0.1 s of silence, then 0.2 s more. With `upto`, only that many
    words are said and the take ends there, mid-sound, as Chatterbox's cut short ones do."""
    words = sp._TAG.sub("", text).split()[:upto]
    stamps = [(w, 0.1 + 0.5 * i, 0.5 + 0.5 * i) for i, w in enumerate(words)]
    parts = [(0.1, False)] + [p for _ in words for p in ((0.4, True), (0.1, False))]
    audio = wav(parts[:-1] if upto is not None else [*parts, (0.2, False)])
    HEARD[audio] = stamps
    return audio, stamps


HEARD: dict[bytes, list[tuple[str, float, float]]] = {}
"""What an aligner hears in each take `said` made: its words."""


WHOLE = {"ok": True, "cut": False, "coverage": 1.0, "missing": []}
"""What `hearing` says of a part heard whole."""


def form_text(request: httpx.Request) -> str:
    return request.content.split(b'name="text"\r\n\r\n')[1].split(b"\r\n")[0].decode()


def json_stamps(stamps: list[tuple[str, float, float]]) -> list[dict[str, Any]]:
    return [{"word": w, "start_time": s, "end_time": e} for w, s, e in stamps]


def kokoro(seen: list[str], fail: bool = False) -> Callable[[httpx.Request], httpx.Response]:
    """A captioned engine: its speech carries its own word times, punctuation tokens included."""

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})  # no tags
        if request.url.path == "/v1/align":
            return httpx.Response(404)  # Kokoro-FastAPI has no aligner
        if request.url.path == "/v1/audio/voices":
            return httpx.Response(200, json={"voices": [{"id": "af_heart", "name": "af_heart"}]})
        body = json.loads(request.content)
        seen.append(f"{request.url.host} {request.url.path} {body['input']}")
        if fail and "hedgehog" in body["input"]:
            return httpx.Response(500, text="Internal Server Error")
        audio, stamps = said(body["input"])
        stamps += [("?", stamps[-1][2], stamps[-1][2] + 0.05)]  # its punctuation tokens
        return httpx.Response(
            200, json={"audio": base64.b64encode(audio).decode(), "timestamps": json_stamps(stamps)}
        )

    return handle


def chatterbox(
    seen: list[str],
    spoken: list[str] | None = None,
    fail: bool = False,
    upto: Callable[[str, int | None], int | None] = lambda text, seed: None,
    ears: bool = True,
) -> Callable[[httpx.Request], httpx.Response]:
    """An engine without captions that advertises tags: speech, then its own alignment endpoint,
    which hears what was said. `spoken` gets each speech input and each text it aligns; `upto`
    says how many words of an input it says with a seed (None: all). Without `ears` its
    aligner predates speech 1.3.5 and does not say what it heard."""

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok", "tags": ["whispering", "laugh"]})
        seen.append(f"{request.url.host} {request.url.path}")
        if request.url.path == "/dev/captioned_speech":
            return httpx.Response(404)
        if request.url.path == "/unload":
            return httpx.Response(200, json={"unloaded": True})
        if request.url.path == "/v1/audio/speech":
            body = json.loads(request.content)
            if spoken is not None:
                spoken.append(body["input"])
            if fail:
                return httpx.Response(500)
            audio, _ = said(body["input"], upto(body["input"], body.get("seed")))
            return httpx.Response(200, content=audio)
        text = form_text(request)
        if spoken is not None:
            spoken.append(text)
        audio = request.content.split(b"\r\n\r\n", 2)[-1].rsplit(b"\r\n--", 1)[0]
        heard = HEARD.get(audio, [])
        # the words of the text timed, the ones not heard sharing the end, as wordmatch does
        timed = sp.match(text.split(), heard, heard[-1][2] + 0.2 if heard else 0.2)
        answer: dict[str, Any] = {
            "timestamps": json_stamps([(w, *t) for w, t in zip(text.split(), timed, strict=True)])
        }
        if ears:
            answer["heard"] = json_stamps(heard)
        return httpx.Response(200, json=answer)

    return handle


def engines(**by_host: Callable[[httpx.Request], httpx.Response]) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(lambda r: by_host[r.url.host](r)))


def line(text: str, pause: float = sp.PAUSE, say: str = "", **more: list[str]) -> dict[str, Any]:
    return {
        "text": text,
        "say": say or text,
        "pause_after": pause,
        "directions": more.get("directions", []),
        "unrecognized": more.get("unrecognized", []),
    }


def scene_of(lines: str) -> list[dict[str, Any]]:
    """The lines of a one-scene fenced script whose `lines` JSON is `lines`."""
    body = json.dumps({"scenes": [{"id": "s01", "lines": json.loads(lines)}]})
    return sp.parse_script(f"```json\n{body}\n```")[0]["lines"]


def test_the_fenced_json_gives_scenes_and_lines() -> None:
    scenes = sp.parse_script(SCRIPT)
    assert [s["id"] for s in scenes] == ["hook", "fact"]
    assert scenes[0]["lines"] == [line("Who sleeps?", 0.5), line("Good night.")]


def test_a_line_of_the_wrong_shape_is_named_with_the_shape_expected() -> None:
    # the script that failed run_01M6329GYYWZE12C55T0HKSBXV: lines as plain strings
    script = (Path(__file__).parent / "kidney_script.md").read_text()
    with pytest.raises(ValueError) as err:
        sp.parse_script(script)
    assert str(err.value) == (
        'scene s01, line 1: expected {"text": ..., "pause_after": ...}, got a string'
    )


@pytest.mark.parametrize(
    ("lines", "message"),
    [
        ('[{"text": "Hi."}, {"text": " "}]', "scene s01, line 2: the text is empty"),
        (
            '[{"text": "Hi."}, {"text": "Bye.", "pause_after": -1}]',
            "scene s01, line 2: pause_after",
        ),
        ('[{"text": 3}]', 'scene s01, line 1: expected {"text": ..., "pause_after": ...}'),
        ('[{"text": "(beat)"}]', "scene s01, line 1: the text is empty"),
    ],
)
def test_a_bad_line_is_named(lines: str, message: str) -> None:
    with pytest.raises(ValueError, match=re.escape(message)):
        scene_of(lines)


@pytest.mark.parametrize(
    ("text", "pauses"),
    [
        ("Usually... nothing. (pause)", [sp.PAUSE + 0.5]),
        ("Usually... nothing. (beat)", [sp.PAUSE + 0.5]),
        ("Usually... nothing. (long pause)", [sp.PAUSE + 1.2]),
        ("Usually... nothing. (pause 1.5s)", [sp.PAUSE + 1.5]),
        ("Usually... (beat) nothing.", [0.5, sp.PAUSE]),
        ("Usually... (pause 2 s) nothing.", [2.0, sp.PAUSE]),
        ("Usually... (long beat) nothing. (pause)", [1.2, sp.PAUSE + 0.5]),
    ],
)
def test_pauses_become_silence_ending_or_splitting_a_line(text: str, pauses: list[float]) -> None:
    lines = scene_of(json.dumps([{"text": text}]))
    assert [ln["pause_after"] for ln in lines] == pytest.approx(pauses)
    assert " ".join(ln["text"] for ln in lines) == "Usually... nothing."
    assert all(ln["directions"] == [] for ln in lines)


def test_a_pause_opening_a_line_lengthens_the_one_before() -> None:
    assert [
        ln["pause_after"] for ln in scene_of('[{"text": "One."}, {"text": "(beat) Two."}]')
    ] == [
        pytest.approx(sp.PAUSE + 0.5),
        sp.PAUSE,
    ]


def test_directions_map_to_tags_and_the_rest_is_spoken() -> None:
    lines = scene_of(
        json.dumps(
            [
                {"text": "(whispers) I know a secret. (laughs)"},
                {"text": "[clear throat] Ahem, (points at the screen) look. (Sarcastically) Fine."},
            ]
        )
    )
    assert lines == [
        line(
            "I know a secret.",
            say="[whispering] I know a secret. [laugh]",
            directions=["whispering", "laugh"],
        ),
        line(
            "Ahem, points at the screen look. Fine.",
            say="[clear throat] Ahem, points at the screen look. [sarcastic] Fine.",
            directions=["clear throat", "sarcastic"],
            unrecognized=["points at the screen"],
        ),
    ]


@pytest.mark.parametrize(
    ("words", "tag"),
    [
        ("whispering", "whispering"),
        ("excited", "happy"),
        ("cheerful", "happy"),
        ("happily", "happy"),
        ("dramatically", "dramatic"),
        ("sadly", "crying"),
        ("angrily", "angry"),
        ("surprised", "surprised"),
        ("scared", "fear"),
        ("fearfully", "fear"),
        ("chuckles", "chuckle"),
        ("sighs", "sigh"),
        ("gasps", "gasp"),
        ("laughing", "laugh"),
        ("[advertisement]", "advertisement"),
        ("[narration]", "narration"),
        ("[groan]", "groan"),
        ("[cough]", "cough"),
        ("[sniff]", "sniff"),
        ("[shush]", "shush"),
    ],
)
def test_screenplay_words_and_bracket_tags_are_known(words: str, tag: str) -> None:
    text = words if words.startswith("[") else f"({words.title()})"
    (only,) = scene_of(json.dumps([{"text": f"{text} Yes."}]))
    assert only["directions"] == [tag] and only["say"] == f"[{tag}] Yes."


def test_an_engine_hears_only_the_tags_it_advertises() -> None:
    say = "[whispering] I know a secret. [laugh]"
    assert sp.for_engine(say, {"whispering", "laugh"}) == say
    assert sp.for_engine(say, {"laugh"}) == "I know a secret. [laugh]"
    assert sp.for_engine(say, set()) == "I know a secret."


def test_plain_prose_is_paragraphs_of_sentences() -> None:
    text = "---\ntype: script\n---\n# Title\n\nWho sleeps? All winter\nlong.\n\nGood night!\n"
    assert sp.parse_script(text) == [
        {"id": "scene_1", "lines": [line("Who sleeps?"), line("All winter long.")]},
        {"id": "scene_2", "lines": [line("Good night!")]},
    ]


@pytest.mark.parametrize(
    "bad",
    [
        '```json\n{"scenes": [{"id": "../x", "lines": [{"text": "Hi"}]}]}\n```',
        '```json\n{"scenes": [{"id": "a", "lines": [{"text": "Hi", "pause_after": -1}]}]}\n```',
        '```json\n{"scenes": [{"id": "a", "lines": []}]}\n```',
        "```json\nnot json\n```",
        "# only a title\n",
    ],
)
def test_a_script_it_cannot_voice_is_refused(bad: str) -> None:
    with pytest.raises(ValueError):
        sp.parse_script(bad)


def test_words_are_matched_back_to_the_script_spelling() -> None:
    want = ["Who", "sleeps?", "Good", "night."]
    heard = [("who", 0.0, 0.5), ("sleeps", 0.5, 1.0), ("Goodnight", 1.3, 2.0)]
    # "Goodnight" matches neither word: the two share the gap from 1.0 to the end
    assert sp.match(want, heard, 2.2) == [(0.0, 0.5), (0.5, 1.0), (1.0, 1.6), (1.6, 2.2)]


def test_the_first_engine_voices_every_scene_with_its_own_word_times() -> None:
    seen: list[str] = []
    with engines(a=kokoro(seen), b=chatterbox(seen)) as http:
        engine, _, _, takes = sp.voice_run(
            http, sp.parse_script(SCRIPT), ["http://a", "http://b"], "af_heart"
        )
    # one call per line, each take heard by b's aligner (a has none): b never voices
    assert seen == ["a /dev/captioned_speech Who sleeps?", "b /v1/align"] + [
        "a /dev/captioned_speech Good night.", "b /v1/align",
        "a /dev/captioned_speech A hedgehog.", "b /v1/align",
    ]  # fmt: skip
    hook = takes[0][1]
    assert hook["file"] == "narration/hook.wav"
    first, second = hook["lines"]
    # each line trimmed to its sound (0.05 s before, 0.15 s after), its pause between them
    assert (first["cut_in"], first["cut_out"]) == (0.0, 1.1)
    assert (second["cut_in"], second["cut_out"]) == (1.6, 2.7) and hook["duration"] == 2.7
    assert first["joined_next"] is False and second["joined_next"] is False
    assert [w["text"] for w in first["words"]] == ["Who", " sleeps?"]
    assert [w["text"] for w in second["words"]] == ["Good", " night."]
    assert second["words"][1] == {
        "text": " night.", "startMs": 2150, "endMs": 2550, "timestampMs": None, "confidence": None
    }  # fmt: skip
    assert first["pause_after"] == 0.5 and second["pause_after"] == sp.PAUSE
    assert hook["check"] == {"coverage": 1.0, "retries": 0, "warnings": []}


def test_speed_stretches_each_line_and_its_word_times_but_not_the_pauses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """At speed 0.8 every line's sound lasts 1.25 times as long (`tempo`, faked here: it pads),
    its words' times scaled with it; the pause between lines stays what the script says."""
    stretched: list[float] = []

    def tempo(samples: array, rate: int, speed: float) -> array:
        stretched.append(speed)
        return samples + samples[: round(len(samples) / speed) - len(samples)]

    monkeypatch.setattr(sp, "tempo", tempo)
    runs = []
    for speed in (1.0, 0.8):
        with engines(a=kokoro([]), b=chatterbox([])) as http:
            runs.append(sp.voice_run(http, sp.parse_script(SCRIPT), ["http://a"], speed=speed)[3])
    assert stretched == [0.8] * 3  # once per line, never at 1.0
    for a, b in zip(runs[0][0][1]["lines"], runs[1][0][1]["lines"], strict=True):
        assert b["cut_out"] - b["cut_in"] == pytest.approx(
            1.25 * (a["cut_out"] - a["cut_in"]), abs=0.002
        )
        for wa, wb in zip(a["words"], b["words"], strict=True):
            at_a, at_b = wa["startMs"] - 1000 * a["cut_in"], wb["startMs"] - 1000 * b["cut_in"]
            assert at_b == pytest.approx(1.25 * at_a, abs=2)
    first, second = runs[1][0][1]["lines"]
    assert second["cut_in"] - first["cut_out"] == pytest.approx(0.5, abs=0.002)  # its pause


@pytest.mark.skipif(not sp.ffmpeg(), reason="no ffmpeg")
def test_tempo_changes_the_length_and_keeps_the_pitch() -> None:
    samples, rate = sp.decode(wav([(2.0, True)]))  # a 220 Hz tone

    def hz(x: array) -> float:
        mid = x[len(x) // 4 : 3 * len(x) // 4]
        crossings = sum(1 for a, b in zip(mid, mid[1:], strict=False) if a < 0 <= b)
        return crossings / (len(mid) / rate)

    for speed in (0.9, 1.25):
        out = sp.tempo(samples, rate, speed)
        assert len(out) / rate == pytest.approx(2.0 / speed, abs=0.03)
        assert hz(out) == pytest.approx(220, rel=0.03)


def test_the_speed_is_recorded_and_one_out_of_range_or_with_an_effect_is_refused(
    tmp_path: Path, assets: Path, one_engine: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sp, "tempo", lambda samples, rate, speed: samples)
    source = tmp_path / "script.md"
    source.write_text(SCRIPT)
    out = tmp_path / "timings.json"
    sp.speech("k", str(out), str(source), speed=0.94, assets_path=str(assets))
    assert json.loads(out.read_text())["speed"] == 0.94
    with pytest.raises(ToolError, match="speed"):
        sp.speech("k", str(out), str(source), speed=3, assets_path=str(assets))
    with pytest.raises(ToolError, match="effect.speed"):
        sp.speech("k", str(out), str(source), speed=0.9, effect={}, assets_path=str(assets))


def test_a_failing_engine_redoes_the_whole_run_on_the_next_so_voices_never_mix() -> None:
    seen: list[str] = []
    with engines(a=kokoro(seen, fail=True), b=chatterbox(seen)) as http:
        engine, _, _, takes = sp.voice_run(http, sp.parse_script(SCRIPT), ["http://a", "http://b"])
    assert engine == "http://b"
    assert [s.split()[:2] for s in seen if s.startswith("a")] == [
        ["a", "/dev/captioned_speech"]
    ] * 3
    # b heard a's two lines, then voices every line again, the hook's included
    voiced = [s for s in seen if s.startswith("b")][2:]
    assert voiced == ["b /dev/captioned_speech", "b /v1/audio/speech", "b /v1/align"] * 3
    assert [t["scene"] for _, t in takes] == ["hook", "fact"]


def test_each_request_to_a_gpu_engine_holds_a_gpu_slot_and_says_while_it_waits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    """Kriflow's Resources (ADR 0030): another process holding the gpu's one Slot, a request
    to an engine on the GPU waits, saying so, with a waiting note naming its run; one to an
    engine off it (Kokoro) never waits."""
    gpu = tmp_path / "gpu"
    (gpu / "waiting").mkdir(parents=True)
    monkeypatch.setenv("KRIFLOW_RESOURCE_GPU", str(gpu))
    monkeypatch.setenv("KRIFLOW_RESOURCE_GPU_SLOTS", "1")
    monkeypatch.setenv("KRIFLOW_RUN_ID", "run_7")
    monkeypatch.setenv("SPEECH_GPU_ENGINES", "http://b")
    seen: list[str] = []
    notes: list[dict[str, Any]] = []
    with open(gpu / "0.lock", "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        with engines(a=kokoro(seen), b=chatterbox(seen)) as http:
            sp.voice_run(http, sp.parse_script(SCRIPT), ["http://a"])  # off the GPU: no wait
            assert sp.WAITING not in capfd.readouterr().err

            def release() -> None:
                deadline = time.monotonic() + 10
                while not (found := list(gpu.glob("waiting/*.json"))):
                    if time.monotonic() > deadline:
                        fcntl.flock(held, fcntl.LOCK_UN)
                        return
                    time.sleep(0.02)
                notes.append(json.loads(found[0].read_text()))
                fcntl.flock(held, fcntl.LOCK_UN)

            thread = threading.Thread(target=release)
            thread.start()
            engine, *_ = sp.voice_run(http, sp.parse_script(SCRIPT), ["http://b"])
            thread.join()
    assert engine == "http://b"
    assert capfd.readouterr().err.count(sp.WAITING) == 1  # the next request found it free
    assert (notes[0]["run"], notes[0]["package"]) == ("run_7", "speech")
    assert not list(gpu.glob("waiting/*.json")) and not (gpu / "0.holder").exists()


def test_a_gpu_engine_keeps_the_slot_for_all_its_takes_and_unloads_before_letting_go(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Kriflow/kriflow#515: a render that takes the gpu Slot must find the card free, so the Slot
    is held from the first request to the engine on the GPU to its last, never let go between
    takes while its models stay loaded, and the engine is asked to unload them before it is."""
    gpu = tmp_path / "gpu"
    gpu.mkdir()
    monkeypatch.setenv("KRIFLOW_RESOURCE_GPU", str(gpu))
    monkeypatch.setenv("KRIFLOW_RESOURCE_GPU_SLOTS", "1")
    monkeypatch.setenv("SPEECH_GPU_ENGINES", "http://b")
    seen: list[str] = []
    free: list[bool] = []
    engine = chatterbox(seen)

    def watched(request: httpx.Request) -> httpx.Response:
        with open(gpu / "0.lock", "a") as render:  # a render trying for the Slot meanwhile
            try:
                fcntl.flock(render, fcntl.LOCK_EX | fcntl.LOCK_NB)
                free.append(True)
            except BlockingIOError:
                free.append(False)
        return engine(request)

    with engines(b=watched) as http:
        sp.voice_run(http, sp.parse_script(SCRIPT), ["http://b"])
        assert seen[-1] == "b /unload" and len(free) > 3 and not any(free)
        seen.clear()
        free.clear()
        sp.effect_run(http, sp.effect_takes({}, "Mmmh"), ["http://b"])
    assert seen[-1] == "b /unload" and not any(free)
    with open(gpu / "0.lock", "a") as render:
        fcntl.flock(render, fcntl.LOCK_EX | fcntl.LOCK_NB)  # let go once done


def test_when_every_engine_fails_the_error_names_each() -> None:
    seen: list[str] = []
    with engines(a=kokoro(seen, fail=True)) as http, pytest.raises(ToolError) as err:
        sp.voice_run(http, sp.parse_script(SCRIPT), ["http://a", "http://c"])
    assert "http://a: HTTPStatusError" in str(err.value) and "http://c:" in str(err.value)


TAGGED = """```json
{"scenes": [{"id": "hook", "lines": [
  {"text": "(whispers) Who sleeps? (beat) (sighs)"}, {"text": "Good (looks up) night."}
]}]}
```"""


def test_an_engine_that_advertises_tags_hears_them_but_alignment_and_captions_do_not() -> None:
    seen: list[str] = []
    spoken: list[str] = []
    with engines(b=chatterbox(seen, spoken)) as http:
        _, _, _, takes = sp.voice_run(http, sp.parse_script(TAGGED), ["http://b"])
    assert spoken == [
        "[whispering] Who sleeps?",  # [sigh] is not among b's tags
        "Who sleeps?",
        "Good looks up night.",
        "Good looks up night.",
    ]
    first, second = takes[0][1]["lines"]
    assert [w["text"] for w in first["words"]] == ["Who", " sleeps?"]
    assert first["directions"] == ["whispering", "sigh"] and first["unrecognized"] == []
    assert first["pause_after"] == 0.5 + sp.PAUSE
    assert second["text"] == "Good looks up night." and second["unrecognized"] == ["looks up"]
    assert "say" not in second


def test_a_fallback_to_an_engine_without_tags_strips_them() -> None:
    seen: list[str] = []
    spoken: list[str] = []
    kokoro_seen: list[str] = []
    with engines(b=chatterbox(seen, spoken, fail=True), a=kokoro(kokoro_seen)) as http:
        engine, _, _, _ = sp.voice_run(http, sp.parse_script(TAGGED), ["http://b", "http://a"])
    assert engine == "http://a"
    assert spoken[0] == "[whispering] Who sleeps?"  # then b only hears a's lines
    assert spoken[1:] == ["Who sleeps?", "Good looks up night."]
    assert kokoro_seen == [
        "a /dev/captioned_speech Who sleeps?",
        "a /dev/captioned_speech Good looks up night.",
    ]


def test_a_cut_on_sound_is_flagged_as_joined() -> None:
    scene = sp.parse_script(SCRIPT)[0]
    quiet = sp.take_timings(scene, SPOKEN, WORDS, [(0.0, 1.1), (1.2, 2.2)])
    assert quiet["lines"][0]["joined_next"] is False
    loud = sp.take_timings(scene, SPOKEN, WORDS, [(0.0, 0.9), (1.2, 2.2)])
    assert loud["lines"][0]["joined_next"] is True and loud["lines"][1]["joined_next"] is False


# Long lines go in parts, and every part is heard back (issue 9): Chatterbox stops at about 33 s.

LONG = " ".join(f"Word{i}." if i % 10 == 9 else f"word{i}" for i in range(70))
"""70 words in sentences of ten: over MAX_WORDS, so two parts."""


def test_a_line_over_max_words_is_voiced_in_parts_split_at_sentences() -> None:
    parts = sp.parts(LONG)
    assert [len(p.split()) for p in parts] == [50, 20]
    assert parts[0].endswith("Word49.") and " ".join(parts) == LONG
    # no sentence end: at clauses, then by count; a tag is never a part of its own
    clauses = ", ".join(" ".join(["la"] * 20) for _ in range(3))
    assert [len(p.split()) for p in sp.parts(clauses)] == [40, 20]
    assert [len(p.split()) for p in sp.parts(" ".join(["la"] * 120))] == [50, 50, 20]
    assert sp.parts("[laugh] Short.") == ["[laugh] Short."]


def script_of(*lines: str) -> list[dict[str, Any]]:
    block = {"scenes": [{"id": "s13", "lines": [{"text": t, "pause_after": 0.5} for t in lines]}]}
    return sp.parse_script(f"```json\n{json.dumps(block)}\n```")


def test_a_long_line_is_voiced_in_parts_joined_on_silence_with_every_word_timed() -> None:
    seen: list[str] = []
    spoken: list[str] = []
    with engines(b=chatterbox(seen, spoken)) as http:
        _, _, _, takes = sp.voice_run(http, script_of(LONG, "The end."), ["http://b"])
    assert [x for x in spoken if x.startswith("word0") or x.startswith("word50")] == [
        sp.parts(LONG)[0], sp.parts(LONG)[0], sp.parts(LONG)[1], sp.parts(LONG)[1]
    ]  # fmt: skip
    audio, take = takes[0]
    first, second = take["lines"]
    assert len(first["words"]) == 70 and first["joined_next"] is False
    # each part is 0.1 + 0.5 s a word + 0.1 s; trimmed to 0.05 s before and 0.15 s after
    part1, part2 = 50 * 0.5 - 0.1 + 0.2, 20 * 0.5 - 0.1 + 0.2
    assert first["cut_out"] == pytest.approx(part1 + sp.INNER + part2, abs=0.02)
    assert second["cut_in"] == pytest.approx(first["cut_out"] + 0.5, abs=0.02)
    # the second part's words are timed where they sit in the take
    assert first["words"][50]["startMs"] == pytest.approx((part1 + sp.INNER + 0.05) * 1000, abs=20)
    assert take["check"] == {"coverage": 1.0, "retries": 0, "warnings": []}


def test_a_take_cut_short_is_heard_and_voiced_again_with_the_next_seed() -> None:
    seen: list[str] = []
    spoken: list[str] = []

    def cut(text: str, seed: int | None) -> int | None:
        return len(text.split()) // 2 if seed == 7 else None  # seed 7 stops halfway

    with engines(b=chatterbox(seen, spoken, upto=cut)) as http:
        _, _, _, takes = sp.voice_run(http, script_of(LONG), ["http://b"], seed=7)
    take = takes[0][1]
    assert take["check"]["retries"] == 2 and take["check"]["coverage"] == 1.0
    assert take["check"]["warnings"] == [
        "scene s13, line 1, part 1: said whole on try 2",
        "scene s13, line 1, part 2: said whole on try 2",
    ]
    assert len(take["lines"][0]["words"]) == 70


def test_a_take_ending_early_with_its_last_words_unheard_fails_the_check() -> None:
    words = [f"w{i}" for i in range(40)]
    heard = [(w, 0.1 + 0.5 * i, 0.5 + 0.5 * i) for i, w in enumerate(words)]
    whole = sp.hearing(words, heard, 20.0)
    assert whole == WHOLE
    # 38 of 40 heard is 95%, but not the last two words: cut short
    assert sp.hearing(words, heard[:-2], 20.0)["ok"] is False
    # every word heard, then 5 s of babble after the last one: not said as written
    assert sp.hearing(words, heard, 25.6)["ok"] is False
    # spelled differently or run together still counts; punctuation never needs hearing
    assert (
        sp.hearing(
            ["Redis,", "good", "night", "\u2014"], [("Reddis", 0, 1), ("goodnight", 1, 2)], 2
        )["coverage"]
        == 1.0
    )
    # Whisper writes numbers in digits where the script spells them, and the other way round
    spelled = (
        "A hundred thousand clicks over sixty-four partitions is fifteen hundred each, two"
        " hundred, two hundred bytes or 50% of one ad"
    ).split()
    digits = "100 ,000 clicks over 64 partitions is 1 ,500 each, 200, 200 bytes or fifty percent"
    digits += " of one ad"
    stamps = [(w, float(i), i + 1.0) for i, w in enumerate(digits.split())]
    assert sp.hearing(spelled, stamps, len(stamps)) == WHOLE
    assert [t for _, t in sp._spoken("one two three".split())] == ["1", "2", "3"]
    # what Whisper really heard on SystemDesign's s07: words misheard, none left out
    want = "The sink is where people slip. Replays are safe because writes are idempotent.".split()
    heard = "The sync is where people slip. Pre -plays are safe because rights are a dempotent."
    stamps = [(w, float(i), i + 1.0) for i, w in enumerate(heard.split())]
    assert sp.hearing(want, stamps, len(stamps))["coverage"] == 1.0
    # but a word heard as something unlike it, or nothing, is missing
    unlike = [(w, float(i), i + 1.0) for i, w in enumerate("The cat is where".split())]
    assert sp.hearing("The sink is where".split(), unlike, 4)["missing"] == ["sink"]


def test_digits_with_a_scale_word_or_a_decimal_are_heard_as_the_number_spelled() -> None:
    """Whisper writes "10 million" and "7.2" where a script spells "ten million" and "seven
    point two" (SystemDesign's payment video failed its voice stage on the first)."""

    def heard(want: str, said: str) -> dict[str, Any]:
        stamps = [(w, float(i), i + 1.0) for i, w in enumerate(said.split())]
        return sp.hearing(want.split(), stamps, len(stamps))

    line = "Assume ten million payments a day, with a tenfold peak."
    assert heard(line, "Assume 10 million payments a day, with a tenfold peak.") == WHOLE
    assert heard(line, "Assume 10 ,000 ,000 payments a day, with a tenfold peak.") == WHOLE
    assert heard("about one point two million rows", "about 1.2 million rows") == WHOLE
    assert heard("about seven point two kilobytes each", "about 7.2 kilobytes each") == WHOLE
    assert heard("twenty two billion lines a year", "22 billion lines a year") == WHOLE
    assert heard("eighty six thousand four hundred seconds", "86 ,400 seconds") == WHOLE
    assert heard("about twelve hundred a second", "about 1 ,200 a second") == WHOLE
    assert heard("about twelve hundred a second", "about 1200 a second") == WHOLE
    assert heard("raised five billion dollars", "raised $5 billion dollars") == WHOLE

    def tokens(words: str) -> list[str]:
        return [t for _, t in sp._spoken(words.split())]

    assert tokens("one two") == ["1", "2"]
    assert tokens("10 20 million") == ["10", "20000000"]
    assert tokens("ten million") == tokens("10 million") == ["10000000"]
    assert tokens("the end point is a POST") == ["the", "end", "point", "is", "a", "post"]

    # status codes read digit by digit with "oh" for zero (SystemDesign's payment video)
    line = "It returns two oh one, four oh two on a decline, or two oh two when unknown."
    assert heard(line, "It returns 201, 402 on a decline, or 202 when unknown.") == WHOLE
    assert heard("we return four oh nine.", "we return 409.") == WHOLE
    assert heard("we return four oh nine.", "we return 4-0-9.") == WHOLE
    assert tokens("Oh, two oh") == ["oh", "2", "oh"]

    # a unit or letter stuck to the digits is its own word, and a word that only starts with a
    # digit is no number (SystemDesign's voice stages crashed on what Whisper wrote)
    assert heard("that is ten x the load in three D", "that is 10x the load in 3D") == WHOLE
    assert heard("under one hundred ms at five percent", "under 100ms at 5%") == WHOLE
    for said in ("99th", "1st", "5xx", "2PC", "10k", "4o4", "1.5.2"):
        assert sp._spoken([said], heard=True)


def test_and_inside_a_number_years_and_ordinals_are_heard_as_whisper_writes_them() -> None:
    """Whisper writes "105", "1999" and "21st" where a script says "a hundred and five",
    "nineteen ninety-nine" and "twenty-first" (Bowl Cut Science's Pilot blocky failed its voice
    stage on "Scientists tested a hundred and five toy fanatics.", 50% heard)."""

    def heard(want: str, said: str) -> dict[str, Any]:
        stamps = [(w, float(i), i + 1.0) for i, w in enumerate(said.split())]
        return sp.hearing(want.split(), stamps, len(stamps))

    def tokens(words: str) -> list[str]:
        return [t for _, t in sp._spoken(words.split())]

    line = "Scientists tested a hundred and five toy fanatics."
    assert heard(line, "Scientists tested 105 toy fanatics.") == WHOLE
    assert heard(line, line) == WHOLE
    assert heard("two thousand and five", "2005") == WHOLE
    assert heard("one hundred and twenty-three", "123") == WHOLE
    assert heard("a hundred and fifty thousand fans", "150 ,000 fans") == WHOLE
    # "and" between two numbers, or not before one, stays a word
    assert heard("between two hundred and three hundred", "between 200 and 300") == WHOLE
    assert tokens("a hundred and then some") == ["100", "and", "then", "some"]
    assert tokens("bread and butter") == ["bread", "and", "butter"]
    # years in two halves
    assert heard("Back in nineteen ninety-nine, it", "Back in 1999, it") == WHOLE
    assert heard("by twenty twenty-five", "by 2025") == WHOLE
    assert heard("in eighteen hundred", "in 1800") == WHOLE
    assert tokens("twenty one") == ["21"]
    # ordinals: the number, then "th", spelled or in digits
    assert heard("the twenty-first floor", "the 21st floor") == WHOLE
    assert heard("his fifth try, the third time", "his 5th try, the 3rd time") == WHOLE
    assert heard("the second one", "the 2nd one") == WHOLE
    assert heard("the hundredth day", "the 100th day") == WHOLE
    assert heard("one second later", "1 second later") == WHOLE
    assert heard("the twentieth day", "the 20th day") == WHOLE
    # one alone stays the word it was, so lines heard before are heard the same
    assert tokens("the fourth wall") == tokens("the 4th wall") == ["the", "fourth", "wall"]
    assert tokens("ten a second") == ["10", "a", "second"]
    assert tokens("twenty-first") == tokens("21st") == ["21", "th"]
    assert tokens("a month of growth") == ["a", "month", "of", "growth"]


def test_letters_spelled_apart_are_heard_as_the_word_whisper_writes() -> None:
    """A script spells "G P S" for the engine; Whisper writes "GPS" (SystemDesign's
    ride-hailing video failed its voice stage on it, Kriflow/packages#16)."""

    def heard(want: str, said: str) -> dict[str, Any]:
        stamps = [(w, float(i), i + 1.0) for i, w in enumerate(said.split())]
        return sp.hearing(want.split(), stamps, len(stamps))

    assert heard("Each driver sends G P S pings.", "Each driver sends GPS pings.") == WHOLE
    assert heard("Call the A P I first.", "Call the API first.") == WHOLE
    assert heard("Write it in S Q L.", "Write it in SQL.") == WHOLE
    assert heard("Peak Q P S is high.", "Peak QPS is high.") == WHOLE
    assert heard("Each driver sends GPS pings.", "Each driver sends G.P.S. pings.") == WHOLE
    assert heard("Use a load balancer here.", "Use a loadbalancer here.") == WHOLE
    assert heard("Send an e-mail.", "Send an email.") == WHOLE
    assert heard("Okay, ship it.", "OK, ship it.") == WHOLE


def test_a_take_missing_words_but_not_its_end_is_kept_with_a_warning() -> None:
    """Coverage under COVERAGE with the tail heard is not a cut-off: every try is voiced, the
    best kept, and the stage goes on with a warning naming what was missed."""
    scene = script_of("Riders and drivers meet where the map says they should.")[0]
    tries: list[int | None] = []

    def take(say: str, text: str, seed: int | None) -> tuple[bytes, Any, Any]:
        tries.append(seed)
        audio, stamps = said(text)
        # "drivers" (and "meet" on the first try) not heard; the end heard as said
        drop = {2, 3} if seed == 1 else {2}
        return audio, stamps, [s for i, s in enumerate(stamps) if i not in drop]

    _, timing = sp._scene_take(scene, set(), 1, take)
    assert len(tries) == sp.TRIES
    assert timing["check"]["coverage"] == 0.9
    assert timing["check"]["warnings"] == [
        "scene s13, line 1: kept the best of 4 tries, 90% of its words heard; missing: drivers"
    ]


def test_a_take_heard_under_the_floor_or_without_its_end_still_fails() -> None:
    words = [f"w{i}" for i in range(10)]
    stamps = [(w, 0.1 + 0.5 * i, 0.5 + 0.5 * i) for i, w in enumerate(words)]
    gappy = sp.hearing(words, [s for i, s in enumerate(stamps) if i not in (2, 3, 4, 5)], 5.0)
    assert gappy["ok"] is False and gappy["cut"] is True  # 60%: under FLOOR
    tail = sp.hearing(words, stamps[:-2], 5.0)
    assert tail["ok"] is False and tail["cut"] is True
    # its first words unheard, the rest heard to the end: Whisper dropped a short clip's start
    # (SystemDesign's payment s18, "Then capture pending, captured, and maybe refunded.")
    start = sp.hearing(words, stamps[4:], 5.0)
    assert start["ok"] is False and start["cut"] is False and start["coverage"] == 0.6
    some = sp.hearing(words, [s for i, s in enumerate(stamps) if i != 3], 5.0)
    assert some == {"ok": False, "cut": False, "coverage": 0.9, "missing": ["w3"]}


def test_a_line_never_said_whole_fails_the_stage_naming_scene_line_and_missing_words() -> None:
    seen: list[str] = []
    with (
        engines(b=chatterbox(seen, upto=lambda text, seed: 1)) as http,
        pytest.raises(ToolError) as err,
    ):
        sp.voice_run(http, script_of("Hello there.", "Who sleeps all winter long?"), ["http://b"])
    message = str(err.value)
    assert "scene s13, line 1: the engine did not say it whole in 4 tries" in message
    assert "missing: there." in message
    assert seen.count("b /v1/audio/speech") == sp.TRIES  # never moved on to line 2


def test_with_no_engine_to_hear_them_takes_are_kept_and_marked_unchecked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Kokoro alone, or an aligner before 1.3.5: the takes are kept, as before, but the
    timings and the call say they were not checked rather than pass them quietly."""
    seen: list[str] = []
    monkeypatch.setenv("SPEECH_ENDPOINTS", "http://a,http://b")
    monkeypatch.setattr(
        sp, "_client", lambda: engines(a=kokoro(seen), b=chatterbox(seen, ears=False))
    )
    source = tmp_path / "script.md"
    source.write_text(SCRIPT)
    answer = sp.speech("k", str(tmp_path / "timings.json"), str(source))
    timings = json.loads((tmp_path / "timings.json").read_text())
    assert timings["engine"] == "http://a"
    assert timings["takes"][0]["check"] == {
        "coverage": None,
        "retries": 0,
        "warnings": [sp.UNCHECKED],
    }
    assert timings["warnings"] == [sp.UNCHECKED] and sp.UNCHECKED in answer["message"]
    assert seen.count("b /v1/align") == 1  # asked once, then never again


def test_a_streamed_wav_with_a_bogus_length_is_read_to_its_end() -> None:
    raw = bytearray(SPOKEN)
    raw[40:44] = (2**31 - 1).to_bytes(4, "little")  # the data chunk's size, as Kokoro sends it
    samples, rate = sp.decode(bytes(raw))
    assert rate == RATE and len(samples) == int(2.2 * RATE)


HERE = Path(__file__).parent
VERSION = read_manifest(HERE)["version"]
"""The version this folder releases, so a release never reddens its own tests."""


def test_it_declares_the_gpu_resource_and_which_engines_run_on_it() -> None:
    m = sp.MANIFEST
    assert m["permissions"]["resources"] == ["gpu"]
    [field] = [f for f in m["config"] if f["key"] == "gpu_engines"]
    assert field["env"] == "SPEECH_GPU_ENGINES" and field["default"] == sp.DEFAULT_GPU_ENGINES


def test_the_manifest_passes_and_declares_what_the_tool_takes() -> None:
    m = read_manifest(HERE)
    assert m == sp.MANIFEST and (m["name"], m["kind"]) == ("speech", "stage")
    tools = {t.name: t for t in sp.mcp._tool_manager.list_tools()}
    assert set(m["params"]["properties"]) <= set(tools["speech"].parameters["properties"])
    assert m["world_types"] in tools
    endpoints = next(f for f in m["config"] if f["env"] == "SPEECH_ENDPOINTS")
    assert endpoints["default"] == sp.DEFAULT_ENDPOINTS  # V1's default, kept
    assert m["services"] == [{"name": "engines", "url": endpoints["key"], "health": "/health"}]


def test_it_declares_the_script_type_its_input_takes() -> None:
    assert sp.MANIFEST["input_types"] == ["script"]
    jsonschema.Draft202012Validator.check_schema(sp.SCRIPT)
    text = sp.SCRIPT["properties"]["scenes"]["items"]["properties"]["lines"]["items"]
    told = text["properties"]["text"]["description"]
    assert all(f"[{tag}]" in told for tag in sp.TAGS)  # the judge is told every direction


def test_a_script_of_the_declared_type_parses_and_a_bad_one_is_named_by_both() -> None:
    script = {
        "scenes": [{"id": "s01", "lines": [{"text": "Hi (beat) there.", "pause_after": 0.2}]}]
    }
    jsonschema.validate(script, sp.SCRIPT)
    (scene,) = sp.parse_script(f"# Hi\n\n```json\n{json.dumps(script)}\n```\n\nHi there.\n")
    assert [line["text"] for line in scene["lines"]] == ["Hi", "there."]
    bad = {"scenes": [{"id": "s01", "lines": ["Hi there."]}]}
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(bad, sp.SCRIPT)
    with pytest.raises(ValueError, match=r"scene s01, line 1: expected \{"):
        sp.parse_script(f"```json\n{json.dumps(bad)}\n```")


# Installed from this folder as a default package, as Kriflow does at startup.


def registry(data: Path, transport: Any) -> Connectors:
    db = data / "swarmify.db"
    with closing(connect(db)) as conn:
        migrate(conn, KERNEL_MIGRATIONS, MIGRATIONS)
    connectors = Connectors(SqliteStorage(db), transport, Credentials(data / ".env"), 0.05)
    connectors.packages.repo = HERE.parents[1]  # this repository
    return connectors


@pytest.fixture(scope="module")
def installed(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """One real install for the module: copied to the packages folder and `uv sync`ed there."""
    data = tmp_path_factory.mktemp("data")
    assert registry(data, FakeTransport()).install_defaults()["speech"] == VERSION
    return data / "packages"


@pytest.fixture
def given(installed: Path, tmp_path: Path) -> Callable[[Any], Connectors]:
    """A registry sharing that install, the speech package given to world `w` as a default."""

    def make(transport: Any) -> Connectors:
        (tmp_path / "packages").symlink_to(installed)
        connectors = registry(tmp_path, transport)
        connectors.install_defaults()  # installed already: only remembered
        connectors.offer_defaults("w")
        return connectors

    return make


def test_install_puts_its_dependencies_beside_it(installed: Path) -> None:
    folder = installed / "speech" / VERSION
    assert (folder / ".venv" / "bin" / "python").is_file() and (folder / "speech.py").is_file()


def test_a_speech_stage_is_checked_for_its_script_output_and_params(
    given: Callable[[Any], Connectors],
) -> None:
    connectors = given(FakeTransport())
    ok = {"calls": "speech", "input": "script.md", "output": "timings.json", "params": {"seed": 7}}
    assert connectors.stage_problems("w", ok) == []
    effect = {"text": "Uhhhhhhh", "pitch": -3, "takes": [{"room": 0.2}, {"cut": 1.5}]}
    ok = {"calls": "speech", "input": "need.md", "output": "uhh.json", "params": {"effect": effect}}
    assert connectors.stage_problems("w", ok) == []
    jsonschema.validate(effect, sp.MANIFEST["params"]["properties"]["effect"])
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"pitch": -13}, sp.MANIFEST["params"]["properties"]["effect"])
    ok = {**ok, "input": "script.md", "params": {"speed": 0.94}}
    assert connectors.stage_problems("w", ok) == []
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(2.5, sp.MANIFEST["params"]["properties"]["speed"])
    assert connectors.stage_problems("w", {"calls": "speech", "params": {"pace": 2}}) == [
        f"speech needs an input, {sp.MANIFEST['inputs'][0]['description']}",
        f"speech needs an output, {sp.MANIFEST['outputs'][0]['description']}",
        "speech does not take params.pace",
    ]


def test_the_engines_setting_reaches_the_process_as_speech_endpoints(
    given: Callable[[Any], Connectors],
) -> None:
    connectors = given(FakeTransport())
    speech = connectors.find("w", "speech")
    assert speech is not None and speech.version == VERSION
    assert connectors._env(speech) == {
        "SPEECH_ENDPOINTS": sp.DEFAULT_ENDPOINTS,
        "SPEECH_GPU_ENGINES": sp.DEFAULT_GPU_ENGINES,
    }
    connectors.save_setup("w", "speech", {"speech_endpoints": "http://a,http://b"}, {})
    assert connectors._env(speech)["SPEECH_ENDPOINTS"] == "http://a,http://b"


# Over stdio MCP, against a fake engine on a real port.


class Engine(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        pass

    def _send(self, code: int, body: bytes, kind: str = "application/json") -> None:
        self.send_response(code)
        self.send_header("content-type", kind)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        self._send(200, b'{"status": "ok"}')

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers["content-length"]))
        stamps = [{"word": w, "start_time": s, "end_time": e} for w, s, e in WORDS]
        audio = base64.b64encode(SPOKEN).decode()
        self._send(200, json.dumps({"audio": audio, "timestamps": stamps}).encode())


@pytest.fixture
def engine() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), Engine)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


def test_the_installed_package_voices_a_script_over_stdio(
    tmp_path: Path, given: Callable[[Any], Connectors], engine: str
) -> None:
    down = "http://127.0.0.1:9"  # nothing listens on discard
    real = given(McpTransport())
    real.save_setup("w", "speech", {"speech_endpoints": f"{down},{engine}"}, {})
    # where a run keeps them: the only files its sandbox lets it read and write (ADR 0021)
    run = tmp_path / "worlds" / "w" / "runs" / "run_1"
    script = run / "write" / "artifacts" / "script.md"
    script.parent.mkdir(parents=True)
    script.write_text(SCRIPT)
    out = run / "speak" / "artifacts" / "timings.json"
    out.parent.mkdir(parents=True)
    config = {
        "calls": "speech",
        "input": "script.md",
        "output": "timings.json",
        "params": {"input_path": str(script), "output_path": str(out), "seed": 7},
    }
    call = real.run_stage("w", "run_1", "speak", config)
    assert call.status == "done" and call.response is not None
    assert call.response["engine"] == engine and call.response["takes"] == 2
    timings = json.loads(out.read_text())
    assert [t["file"] for t in timings["takes"]] == ["narration/hook.wav", "narration/fact.wav"]
    assert sp.decode((out.parent / "narration" / "hook.wav").read_bytes())[1] == RATE
    assert timings["seed"] == 7

    speech = real.find("w", "speech")
    assert speech is not None
    checks = real.health(speech)  # its declared Service, one check per engine
    assert [(c.name, c.ok) for c in checks] == [(down, False), (engine, True)]


# The world's voice catalog (issue 140): parsed with the consent rule, offered to the judge as
# the script type's `voice`, and resolved per engine.

CLIP = wav([(6.0, True)])
CATALOG = [
    {"name": "narrator", "description": "Warm and calm, for bedtime facts", "tags": ["warm",
     "calm"], "engine": "chatterbox", "clip": "narrator.wav", "consent": "My own recording."},
    {"name": "heart", "description": "Bright and warm", "tags": ["warm", "bright"],
     "engine": "kokoro", "preset": "af_heart", "consent": "Kokoro's Apache 2.0 voices."},
    {"name": "puck", "description": "Playful", "tags": ["playful"], "engine": "kokoro",
     "preset": "am_puck", "consent": "Kokoro's Apache 2.0 voices."},
    {"name": "stranger", "description": "Someone", "engine": "kokoro", "preset": "af_x"},
    {"name": "ghost", "description": "Gone", "engine": "chatterbox", "clip": "ghost.wav",
     "consent": "Mine."},
    {"name": "heart", "description": "Again", "engine": "kokoro", "preset": "af_bella",
     "consent": "Kokoro's."},
]  # fmt: skip


@pytest.fixture
def assets(tmp_path: Path) -> Path:
    voices = tmp_path / "assets" / "voices"
    voices.mkdir(parents=True)
    (voices / "voices.json").write_text(json.dumps(CATALOG))
    (voices / "narrator.wav").write_bytes(CLIP)
    return tmp_path / "assets"


def test_the_catalog_keeps_voices_with_consent_and_warns_of_each_other(assets: Path) -> None:
    voices, warnings = sp.catalog(str(assets))
    assert [v["name"] for v in voices] == ["narrator", "heart", "puck"]
    narrator, heart, _ = voices
    assert narrator["clip"] == str(assets / "voices" / "narrator.wav") and not narrator["preset"]
    assert heart["preset"] == "af_heart" and heart["clip"] is None
    assert warnings == [
        "voice 4 in voices.json is ignored: stranger has no consent, the short statement of the"
        " right to use the voice",
        "voice 6 in voices.json is ignored: heart is named twice",
    ]
    # ghost's clip was deleted on the Assets page, so it is gone without a warning
    assert sp.catalog(str(assets.parent / "elsewhere")) == ([], [])
    assert sp.catalog("") == ([], [])
    (assets / "voices" / "voices.json").write_text("{nope")
    assert sp.catalog(str(assets))[1][0].startswith("voices.json is not JSON")


def test_a_clip_voices_json_does_not_describe_is_a_voice_named_by_its_file(assets: Path) -> None:
    folder = assets / "voices"
    (folder / "me.wav").write_bytes(CLIP)  # as the Assets page uploads one
    (folder / "short.wav").write_bytes(wav([(2.0, True)]))
    (folder / "heart.wav").write_bytes(CLIP)
    (folder / "notes.txt").write_text("not a clip")
    voices, warnings = sp.catalog(str(assets))
    assert [v["name"] for v in voices] == ["narrator", "heart", "puck", "me"]
    assert voices[-1] == {
        "name": "me",
        "description": "the voice in me.wav",
        "tags": [],
        "engine": "chatterbox",
        "consent": sp.UPLOADED,
        "clip": str(folder / "me.wav"),
        "preset": None,
        "options": {},
    }
    assert warnings[-2:] == [
        "heart.wav is not a voice: voices.json already names heart",
        "short.wav is not a voice: it is 2.0 s, not 5-10",
    ]
    (folder / "voices.json").unlink()  # the catalog is the folder; voices.json only describes
    assert [v["name"] for v in sp.catalog(str(assets))[0]] == ["heart", "me", "narrator"]


def test_the_manifest_owns_the_voices_folder() -> None:
    (owned,) = sp.MANIFEST["owned_folders"]
    assert owned["folder"] == sp.VOICES and owned["accept"] == ["audio/wav"]


@pytest.mark.parametrize(
    ("entry", "problem"),
    [
        ("narrator", "it is not an object"),
        ({"name": "a b"}, "a name is letters, digits, _ or -"),
        ({"name": "a", "consent": "Mine.", "engine": "k"}, "a has no description"),
        ({"name": "a", "consent": "Mine.", "description": "d", "engine": "k"}, "neither a clip"),
        ({"name": "a", "consent": "x", "description": "d", "engine": "k", "clip": "../a.wav"},
         "not a file name in voices/"),
        ({"name": "a", "consent": "x", "description": "d", "engine": "k", "preset": "p",
          "tags": "warm"}, "tags are not a list of words"),
        ({"name": "a", "consent": "x", "description": "d", "engine": "k", "preset": "p",
          "options": {"model": "xtts"}}, "model is one of chatterbox, chatterbox-turbo"),
        ({"name": "a", "consent": "x", "description": "d", "engine": "k", "preset": "p",
          "options": {"cfg_weight": 0}}, "cfg_weight is above 0 and up to 1, got 0"),
        ({"name": "a", "consent": "x", "description": "d", "engine": "k", "preset": "p",
          "options": {"exaggeration": 2.5}}, "exaggeration is 0.25 to 2, got 2.5"),
        ({"name": "a", "consent": "x", "description": "d", "engine": "k", "preset": "p",
          "options": {"temperature": "hot"}}, "temperature is 0.05 to 2, got 'hot'"),
        ({"name": "a", "consent": "x", "description": "d", "engine": "k", "preset": "p",
          "options": {"speed": 1}}, "unknown speed"),
        ({"name": "a", "consent": "x", "description": "d", "engine": "k", "preset": "p",
          "options": [1]}, "options are not usable: not an object"),
    ],
)  # fmt: skip
def test_an_entry_it_cannot_use_is_named(tmp_path: Path, entry: Any, problem: str) -> None:
    (tmp_path / "voices").mkdir()
    (tmp_path / "voices" / "voices.json").write_text(json.dumps([entry]))
    voices, (warning,) = sp.catalog(str(tmp_path))
    assert voices == [] and problem in warning


def test_the_world_s_script_type_offers_its_voices_to_the_judge(assets: Path) -> None:
    answer = sp.speech_types("world_1", str(assets))
    script = answer["types"]["script"]
    voice = script["properties"]["voice"]
    assert voice["enum"] == ["narrator", "heart", "puck"] and "voice" not in script["required"]
    assert "narrator: Warm and calm, for bedtime facts (warm, calm)" in voice["description"]
    jsonschema.Draft202012Validator.check_schema(script)
    scenes = [{"id": "s01", "lines": [{"text": "Hi.", "pause_after": 0.3}]}]
    jsonschema.validate({"voice": "puck", "scenes": scenes}, script)
    jsonschema.validate({"scenes": scenes}, script)  # no voice: the engine's default
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"voice": "nobody", "scenes": scenes}, script)
    assert "narrator, heart, puck" in answer["note"] and len(answer["warnings"]) == 2
    # a world without a catalog gets the declared type, and the planner hears nothing
    assert sp.speech_types("world_2", str(assets.parent / "none")) == {
        "types": {"script": sp.SCRIPT},
        "note": "",
        "warnings": [],
    }
    assert sp.MANIFEST["world_types"] == "speech_types"


def voiced(
    seen: list[dict[str, Any]],
    clips: bool = False,
    presets: list[str] | None = None,
    fail: bool = False,
    oom: int = 0,
    unloads: list[str] | None = None,
) -> Callable[[httpx.Request], httpx.Response]:
    """An engine that records each speech request's voice and reference clip. With `clips` it
    takes a reference; with `presets` it lists them as Kokoro-FastAPI's voices. Its first `oom`
    speech requests run out of GPU memory, as the Chatterbox server answers one; each
    `POST /unload` goes in `unloads`."""
    left = [oom]

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/health":
            return httpx.Response(200, json={"status": "ok", "clips": clips})
        if path == "/v1/audio/voices":
            listed = [{"id": p, "name": p} for p in presets or []]  # Kokoro-FastAPI's real shape
            return httpx.Response(200, json={"voices": listed}) if presets else httpx.Response(404)
        if path == "/dev/captioned_speech":
            return httpx.Response(404)
        if path == "/unload":
            (unloads if unloads is not None else []).append(request.url.host)
            return httpx.Response(200, json={"unloaded": True})
        if path == "/v1/align":  # hears every word
            stamps = json_stamps(said(form_text(request))[1])
            return httpx.Response(200, json={"timestamps": stamps, "heard": stamps})
        kind = request.headers["content-type"]
        if kind.startswith("multipart/"):
            parts = request.content.split(b"--" + kind.split("boundary=")[1].encode())
            fields = {
                p.split(b'name="')[1].split(b'"')[0].decode(): p.split(b"\r\n\r\n", 1)[1][:-2]
                for p in parts
                if b'name="' in p
            }
            heard = {k: v if k == "reference" else v.decode() for k, v in fields.items()}
        else:
            heard = json.loads(request.content)
        seen.append({"host": request.url.host, **heard})
        if left[0]:
            left[0] -= 1
            return httpx.Response(503, json={"detail": OOM})
        return httpx.Response(500) if fail else httpx.Response(200, content=SPOKEN)

    return handle


def test_a_clip_voice_goes_up_to_an_engine_that_takes_clips(assets: Path) -> None:
    voices, _ = sp.catalog(str(assets))
    seen: list[dict[str, Any]] = []
    with engines(c=voiced(seen, clips=True)) as http:
        _, spoke, _, _ = sp.voice_run(http, sp.parse_script(SCRIPT), ["http://c"], "narrator",
                                   voices=voices)  # fmt: skip
    assert spoke == "narrator" and len(seen) == 3  # one request per line
    assert all(s["reference"] == CLIP and "voice" not in s for s in seen)


def test_a_preset_goes_to_an_engine_that_has_it(assets: Path) -> None:
    voices, _ = sp.catalog(str(assets))
    seen: list[dict[str, Any]] = []
    with engines(k=voiced(seen, presets=["af_heart", "am_puck"])) as http:
        _, spoke, _, _ = sp.voice_run(http, sp.parse_script(SCRIPT), ["http://k"], "puck",
                                   voices=voices)  # fmt: skip
    assert spoke == "puck" and [s["voice"] for s in seen] == ["am_puck"] * 3
    assert all("reference" not in s for s in seen)


def test_a_fallback_engine_without_the_chosen_voice_never_speaks_another(assets: Path) -> None:
    """The cloner failing, Kokoro cannot speak narrator (a clip): the run fails rather than
    voicing heart, which shares a tag, or Kokoro's default (until speech 1.3.12 it did)."""
    voices, _ = sp.catalog(str(assets))
    seen: list[dict[str, Any]] = []
    cloner, kokoro_ = voiced(seen, clips=True, fail=True), voiced(seen, presets=["af_heart"])
    with engines(c=cloner, k=kokoro_) as http, pytest.raises(ToolError) as err:
        sp.voice_run(
            http, sp.parse_script(SCRIPT), ["http://c", "http://k"], "narrator", voices=voices
        )
    assert "http://k: ValueError: cannot speak the voice narrator" in str(err.value)
    assert [s["host"] for s in seen] == ["c"]  # k was never asked to speak


def test_an_engine_that_cannot_speak_the_chosen_voice_is_refused(assets: Path) -> None:
    voices, _ = sp.catalog(str(assets))
    seen: list[dict[str, Any]] = []
    with engines(c=voiced(seen, clips=True)) as http, pytest.raises(ToolError, match="puck"):
        sp.voice_run(http, sp.parse_script(SCRIPT), ["http://c"], "puck", voices=voices)
    assert seen == []


def test_a_fallback_engine_that_has_the_chosen_voice_speaks_it(assets: Path) -> None:
    voices, _ = sp.catalog(str(assets))
    seen: list[dict[str, Any]] = []
    broken = voiced(seen, presets=["af_heart"], fail=True)
    with engines(a=broken, k=voiced(seen, presets=["af_heart"])) as http:
        engine, spoke, _, _ = sp.voice_run(
            http, sp.parse_script(SCRIPT), ["http://a", "http://k"], "heart", voices=voices
        )
    assert (engine, spoke) == ("http://k", "heart")
    assert [s["voice"] for s in seen] == ["af_heart"] * 4


def test_an_engine_s_own_voice_goes_only_to_an_engine_that_lists_it(assets: Path) -> None:
    """A voice outside the catalog (Kokoro's af_heart) is never sent to an engine that does not
    list it: Chatterbox, which lists none, would speak its default (until speech 1.4.1 it did)."""
    voices, _ = sp.catalog(str(assets))
    seen: list[dict[str, Any]] = []
    cloner, kokoro_ = voiced(seen, clips=True), voiced(seen, presets=["af_heart"])
    with engines(c=cloner, k=kokoro_) as http:
        engine, spoke, _, _ = sp.voice_run(
            http, sp.parse_script(SCRIPT), ["http://c", "http://k"], "af_heart", voices=voices
        )
        assert (engine, spoke) == ("http://k", "af_heart")
        assert [s["host"] for s in seen] == ["k"] * 3 and {s["voice"] for s in seen} == {"af_heart"}
        with pytest.raises(ToolError) as err:
            sp.voice_run(http, sp.parse_script(SCRIPT), ["http://c"], "af_heart", voices=voices)
        assert "http://c: ValueError: cannot speak the voice af_heart" in str(err.value)
        with pytest.raises(ToolError, match="cannot speak the voice nobody"):
            sp.voice_run(http, sp.parse_script(SCRIPT), ["http://c", "http://k"], "nobody")
    assert len(seen) == 3  # neither refusal reached an engine's speech


def test_an_effect_in_a_voice_no_engine_lists_is_refused(
    tmp_path: Path, assets: Path, one_engine: list[dict[str, Any]]
) -> None:
    with pytest.raises(ToolError, match="cannot speak the voice nobody"):
        effect(tmp_path, assets, {}, voice="nobody")
    assert one_engine == []


OOM = "CUDA out of memory. Tried to allocate 20.00 MiB"


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The seconds the connector slept, without sleeping. `time` is shared, so another
    thread's sleep (a server or a test left running) still sleeps and is not counted."""
    slept: list[float] = []
    real = sp.time.sleep

    def nap(seconds: float) -> None:
        if threading.current_thread() is threading.main_thread():
            slept.append(seconds)
        else:
            real(seconds)

    monkeypatch.setattr(sp.time, "sleep", nap)
    return slept


def test_an_engine_out_of_gpu_memory_unloads_and_retries_the_same_voice(
    assets: Path, waits: list[float]
) -> None:
    voices, _ = sp.catalog(str(assets))
    seen: list[dict[str, Any]] = []
    unloads: list[str] = []
    cloner = voiced(seen, clips=True, oom=2, unloads=unloads)
    with engines(c=cloner, k=voiced(seen, presets=["af_heart"])) as http:
        engine, spoke, _, _ = sp.voice_run(
            http, sp.parse_script(SCRIPT), ["http://c", "http://k"], "narrator", voices=voices
        )
    assert (engine, spoke) == ("http://c", "narrator")
    assert [s["host"] for s in seen] == ["c"] * 5 and all(s["reference"] == CLIP for s in seen)
    assert waits == list(sp.OOM_WAITS[:2]) and unloads == ["c", "c"]


def test_an_engine_still_out_of_gpu_memory_fails_the_run_naming_the_voice(
    assets: Path, waits: list[float]
) -> None:
    """Never Kokoro's voice in its place: the run fails, to be retried as it is."""
    voices, _ = sp.catalog(str(assets))
    seen: list[dict[str, Any]] = []
    cloner = voiced(seen, clips=True, oom=99)
    with engines(c=cloner, k=voiced(seen, presets=["af_heart"])) as http:
        with pytest.raises(ToolError) as err:
            sp.voice_run(
                http, sp.parse_script(SCRIPT), ["http://c", "http://k"], "narrator", voices=voices
            )
    message = str(err.value)
    assert "out of GPU memory" in message and "narrator" in message and OOM in message
    assert [s["host"] for s in seen] == ["c"] * (len(sp.OOM_WAITS) + 1)
    assert waits == list(sp.OOM_WAITS)


def speak(tmp_path: Path, assets: Path, script: str, voice: str = "") -> dict[str, Any]:
    """The speech tool in process, against an engine taking clips and having every preset."""
    source = tmp_path / "script.md"
    source.write_text(script)
    out = tmp_path / "timings.json"
    sp.speech("k", str(out), str(source), voice=voice, assets_path=str(assets))
    return json.loads(out.read_text())


@pytest.fixture
def one_engine(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    seen: list[dict[str, Any]] = []
    handler = voiced(seen, clips=True, presets=["af_heart", "am_puck", "af_bella"])
    monkeypatch.setenv("SPEECH_ENDPOINTS", "http://e")
    monkeypatch.setattr(sp, "_client", lambda: engines(e=handler))
    return seen


def test_the_stage_s_voice_wins_over_the_script_s_and_timings_record_who_spoke(
    tmp_path: Path, assets: Path, one_engine: list[dict[str, Any]]
) -> None:
    chose = SCRIPT.replace('{"scenes"', '{"voice": "puck", "scenes"')
    timings = speak(tmp_path, assets, chose)
    assert (timings["voice"], timings["chosen"]) == ("puck", "puck")
    assert one_engine[-1]["voice"] == "am_puck"
    assert len(timings["warnings"]) == 2  # the ignored entries, in the stage's own record
    timings = speak(tmp_path, assets, chose, voice="narrator")
    assert timings["voice"] == "narrator" and one_engine[-1]["reference"] == CLIP
    timings = speak(tmp_path, assets, SCRIPT)  # no voice anywhere: the engine's default
    assert timings["voice"] is None and "voice" not in one_engine[-1]
    timings = speak(tmp_path, assets, SCRIPT, voice="af_bella")  # an engine's own, as before
    assert timings["voice"] == "af_bella" and one_engine[-1]["voice"] == "af_bella"
    gone = SCRIPT.replace('{"scenes"', '{"voice": "gone", "scenes"')
    timings = speak(tmp_path, assets, gone)
    assert timings["voice"] is None
    assert "the script's voice gone is not in the world's catalog" in timings["warnings"]


FULL = {"model": "chatterbox", "exaggeration": 1.6, "cfg_weight": 0.2, "temperature": 1.05}


def full_voice(assets: Path, seconds: float) -> None:
    """Adds `actor`, a voice whose options pick the full model, cloned from a clip this long."""
    folder = assets / "voices"
    (folder / "actor.wav").write_bytes(wav([(seconds, True)]))
    entry = {"name": "actor", "description": "An actor", "engine": "chatterbox",
             "clip": "actor.wav", "consent": "Mine.", "options": FULL}  # fmt: skip
    (folder / "voices.json").write_text(json.dumps([*CATALOG, entry]))


def test_a_voice_s_options_pick_the_full_model_which_clones_up_to_40_s(assets: Path) -> None:
    full_voice(assets, 32.0)
    voices, _ = sp.catalog(str(assets))
    assert voices[-1]["name"] == "actor" and voices[-1]["options"] == FULL
    assert voices[0]["options"] == {}  # narrator has none: Turbo
    full_voice(assets, 41.0)
    voices, warnings = sp.catalog(str(assets))
    assert "actor" not in [v["name"] for v in voices]
    assert warnings[-1] == (
        "voice 7 in voices.json is ignored: actor's clip actor.wav is 41.0 s, not 5-40"
    )


def test_a_voice_s_options_go_to_the_engine_with_its_clip_and_into_timings(
    tmp_path: Path, assets: Path, one_engine: list[dict[str, Any]]
) -> None:
    full_voice(assets, 32.0)
    timings = speak(tmp_path, assets, SCRIPT, voice="actor")
    assert timings["voice"] == "actor" and timings["options"] == FULL
    sent = one_engine[-1]
    assert sent["model"] == "chatterbox" and sent["reference"] == wav([(32.0, True)])
    assert (sent["exaggeration"], sent["cfg_weight"], sent["temperature"]) == ("1.6", "0.2", "1.05")
    timings = speak(tmp_path, assets, SCRIPT, voice="puck")  # a preset: Kokoro gets no options
    assert timings["options"] == {} and one_engine[-1]["model"] == "tts-1"


# The vocal-effect mode: a short non-word utterance in a voice, processed as declared.


def tone(seconds: float, hz: float = 220.0, lead: float = 0.0, tail: float = 0.0) -> array:
    """A tone this long between `lead` and `tail` seconds of silence, as samples at RATE."""
    loud = [int(12000 * math.sin(2 * math.pi * hz * i / RATE)) for i in range(int(seconds * RATE))]
    return array("h", [0] * int(lead * RATE) + loud + [0] * int(tail * RATE))


def pitch_of(samples: array) -> float:
    """Hz from rising zero crossings over the middle half, an independent measure."""
    mid = samples[len(samples) // 4 : 3 * len(samples) // 4]
    rises = sum(1 for a, b in zip(mid, mid[1:], strict=False) if a < 0 <= b)
    return rises / (len(mid) / RATE)


def test_an_effect_pitched_down_3_semitones_is_tape_slowed_by_default() -> None:
    out = sp.process(tone(1.0), RATE, pitch=-3)
    assert len(out) / RATE == pytest.approx(1.19, abs=0.01)  # 2^(3/12) slower, as tape
    assert pitch_of(out) == pytest.approx(185, abs=3)  # 220 Hz three semitones down


def test_speed_is_declared_apart_from_pitch() -> None:
    out = sp.process(tone(1.0), RATE, pitch=-3, speed=1.0)
    assert len(out) / RATE == pytest.approx(1.0, abs=0.03)
    assert pitch_of(out) == pytest.approx(185, abs=4)
    out = sp.process(tone(1.0), RATE, speed=0.5)
    assert len(out) / RATE == pytest.approx(2.0, abs=0.05)
    assert pitch_of(out) == pytest.approx(220, abs=4)


def test_room_adds_echoes_after_the_sound() -> None:
    click = array("h", [0] * RATE)
    click[100] = 20000
    dry, wet = sp.process(click, RATE, trim=False), sp.process(click, RATE, room=0.5, trim=False)
    for ms in sp.ECHOES:
        at = 100 + int(ms * RATE / 1000)
        assert dry[at] == 0 and wet[at] > 1000


def test_a_hard_cut_ends_the_clip_with_a_short_fade() -> None:
    out = sp.process(tone(2.0), RATE, cut=0.5)
    assert len(out) / RATE == pytest.approx(0.5, abs=0.001)
    assert abs(out[-1]) < 200 and max(map(abs, out[-int(0.05 * RATE) : -int(0.03 * RATE)])) > 8000


def test_silence_around_the_utterance_is_trimmed() -> None:
    out = sp.process(tone(0.5, lead=0.4, tail=0.6), RATE)
    assert len(out) / RATE == pytest.approx(0.5, abs=0.03)


def effect(tmp_path: Path, assets: Path, settings: dict[str, Any], **more: Any) -> dict[str, Any]:
    """The speech tool in effect mode, writing effect.json and its takes in tmp_path."""
    source = tmp_path / "need.md"
    source.write_text(more.pop("need", "Uhhhhhhh"))
    out = tmp_path / "effect.json"
    answer = sp.speech("k", str(out), str(source), effect=settings, assets_path=str(assets),
                       **more)  # fmt: skip
    assert json.loads(out.read_text())["takes"] == answer["takes"]
    return answer


def test_an_effect_voices_the_utterance_in_the_voice_and_processes_each_take(
    tmp_path: Path, assets: Path, one_engine: list[dict[str, Any]]
) -> None:
    answer = effect(tmp_path, assets, {"text": "Uhhhhhhh", "pitch": -3, "takes": 2},
                    voice="narrator", seed=7)  # fmt: skip
    assert answer["voice"] == "narrator" and answer["engine"] == "http://e"
    assert [s["input"] for s in one_engine] == ["Uhhhhhhh", "Uhhhhhhh"]
    assert all(s["reference"] == CLIP for s in one_engine)  # the voice's clip, no alignment
    first, second = answer["takes"]
    assert first["settings"] == {"text": "Uhhhhhhh", "seed": 7, "pitch": -3, "speed": 0.841,
                                 "room": 0.0, "cut": None, "min_length": None}  # fmt: skip
    assert second["settings"]["seed"] == 8 and [s["seed"] for s in one_engine] == ["7", "8"]
    assert first["file"] == "effect-1.wav" and second["file"] == "effect-2.wav"
    samples, rate = sp.decode((tmp_path / "effect-1.wav").read_bytes())
    assert first["duration"] == pytest.approx(len(samples) / rate, abs=0.001)
    # SPOKEN's 1.7 s of sound, three semitones down and tape slow: about 2 s
    assert 1.0 < first["duration"] < 2.5


def test_each_take_may_declare_its_own_settings(
    tmp_path: Path, assets: Path, one_engine: list[dict[str, Any]]
) -> None:
    takes = [{"seed": 3}, {"text": "Mmmmh", "pitch": -5, "speed": 1.0, "room": 0.3, "cut": 0.8}]
    answer = effect(tmp_path, assets, {"pitch": -3, "takes": takes})
    one, two = (t["settings"] for t in answer["takes"])
    assert one == {
        "text": "Uhhhhhhh",
        "seed": 3,
        "pitch": -3,
        "speed": 0.841,
        "room": 0.0,
        "cut": None,
        "min_length": None,
    }  # the text is the input's when not declared
    assert two["text"] == "Mmmmh" and (two["pitch"], two["speed"], two["room"]) == (-5, 1.0, 0.3)
    assert answer["takes"][1]["duration"] == 0.8 and isinstance(two["seed"], int)
    assert [s["input"] for s in one_engine] == ["Uhhhhhhh", "Mmmmh"]


def test_a_rerun_replaces_the_takes_of_the_last(
    tmp_path: Path, assets: Path, one_engine: list[dict[str, Any]]
) -> None:
    effect(tmp_path, assets, {"takes": 3})
    effect(tmp_path, assets, {"takes": 1})
    assert sorted(p.name for p in tmp_path.glob("effect-*.wav")) == ["effect-1.wav"]


def projected(*lines: str) -> str:
    """A script as a typed swarm stage projects it: a title, the fenced JSON, a body."""
    scenes = [{"id": "u", "lines": [{"text": t, "pause_after": 0} for t in lines]}]
    return f"# The utterance\n\n```json\n{json.dumps({'scenes': scenes})}\n```\n\nWhy it.\n"


def test_an_effect_reads_a_scripts_lines_as_the_utterance(
    tmp_path: Path, assets: Path, one_engine: list[dict[str, Any]]
) -> None:
    answer = effect(tmp_path, assets, {}, need=projected("Uhhhh (pause)", "hhh"))
    assert [s["input"] for s in one_engine] == ["Uhhhh hhh"]
    assert answer["takes"][0]["settings"]["text"] == "Uhhhh hhh"


def test_a_script_of_only_pauses_voices_no_effect(
    tmp_path: Path, assets: Path, one_engine: list[dict[str, Any]]
) -> None:
    effect(tmp_path, assets, {"takes": 2})
    answer = effect(tmp_path, assets, {"takes": 2}, need=projected("(pause)"))
    assert answer["takes"] == [] and answer["engine"] is None
    assert len(one_engine) == 2  # only the first run asked an engine
    assert list(tmp_path.glob("effect-*.wav")) == []


@pytest.mark.parametrize(
    ("settings", "need", "problem"),
    [
        ({"pitch": 13}, "Uhh", "pitch is -12 to 12 semitones, got 13"),
        ({"pitch": "low"}, "Uhh", "pitch is -12 to 12 semitones, got 'low'"),
        ({"speed": 0}, "Uhh", "speed is 0.5 to 2, got 0"),
        ({"room": 1.5}, "Uhh", "room is 0 to 1, got 1.5"),
        ({"cut": 0}, "Uhh", "cut is 0.1 to 10 seconds, got 0"),
        ({"takes": 0}, "Uhh", "takes is 1 to 8, or a list of 1 to 8 takes' settings, got 0"),
        ({"takes": [{}] * 9}, "Uhh", "takes is 1 to 8, or a list of 1 to 8 takes' settings"),
        ({"takes": ["x"]}, "Uhh", "take 1 is not an object of settings"),
        ({"takes": [{"pitch": -40}]}, "Uhh", "take 1: pitch is -12 to 12 semitones, got -40"),
        ({"echo": 1}, "Uhh", "effect does not take echo"),
        ({"takes": [{"voice": "x"}]}, "Uhh", "take 1: effect does not take voice"),
        ({}, "  ", "the effect needs a short utterance"),
        ({"text": 5}, "Uhh", "the effect needs a short utterance"),
        ({"text": "U" * 81}, "Uhh", "the effect needs a short utterance, at most 80 characters"),
        ({"seed": 1.5}, "Uhh", "seed is a whole number, got 1.5"),
        ({"takes": [{"seed": "x"}]}, "Uhh", "take 1: seed is a whole number, got 'x'"),
    ],
)
def test_bad_effect_settings_are_named(
    tmp_path: Path,
    assets: Path,
    one_engine: list[dict[str, Any]],
    settings: dict[str, Any],
    need: str,
    problem: str,
) -> None:
    with pytest.raises(ToolError, match=re.escape(problem)):
        effect(tmp_path, assets, settings, need=need)
    assert one_engine == []  # refused before any engine is asked


def test_an_effect_falls_back_to_the_next_engine(
    tmp_path: Path, assets: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[dict[str, Any]] = []
    broken, good = voiced(seen, presets=["af_heart"], fail=True), voiced(seen, presets=["af_heart"])
    monkeypatch.setenv("SPEECH_ENDPOINTS", "http://c,http://k")
    monkeypatch.setattr(sp, "_client", lambda: engines(c=broken, k=good))
    answer = effect(tmp_path, assets, {"takes": 2}, voice="heart")
    assert (answer["engine"], answer["voice"]) == ("http://k", "heart")
    assert [s["host"] for s in seen] == ["c", "k", "k"]
    with pytest.raises(ToolError, match="cannot speak the voice narrator"):
        effect(tmp_path, assets, {}, voice="narrator")  # never heart in its place
    monkeypatch.setattr(sp, "_client", lambda: engines(c=broken, k=broken))
    with pytest.raises(ToolError, match="no speech engine voiced the effect"):
        effect(tmp_path, assets, {})


def test_an_effect_out_of_gpu_memory_fails_never_in_another_voice(
    tmp_path: Path, assets: Path, monkeypatch: pytest.MonkeyPatch, waits: list[float]
) -> None:
    seen: list[dict[str, Any]] = []
    cloner = voiced(seen, clips=True, oom=99)
    monkeypatch.setenv("SPEECH_ENDPOINTS", "http://c,http://k")
    monkeypatch.setattr(
        sp, "_client", lambda: engines(c=cloner, k=voiced(seen, presets=["af_heart"]))
    )
    with pytest.raises(ToolError, match="out of GPU memory voicing narrator"):
        effect(tmp_path, assets, {}, voice="narrator")
    assert {s["host"] for s in seen} == {"c"} and len(waits) == len(sp.OOM_WAITS)


def test_a_take_shorter_than_min_length_is_voiced_again_with_the_next_seed(
    tmp_path: Path, assets: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seeds: list[int] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        seeds.append(seed := json.loads(request.content)["seed"])
        return httpx.Response(200, content=wav([(1.5 if seed in (9, 30) else 0.3, True)]))

    monkeypatch.setenv("SPEECH_ENDPOINTS", "http://e")
    monkeypatch.setattr(sp, "_client", lambda: engines(e=handle))
    answer = effect(tmp_path, assets, {"seed": 7, "min_length": 1.0})
    assert seeds == [7, 8, 9] and answer["takes"][0]["settings"]["seed"] == 9
    assert answer["takes"][0]["duration"] == pytest.approx(1.5, abs=0.03)
    seeds.clear()
    answer = effect(tmp_path, assets, {"seed": 20, "min_length": 1.0})  # never long enough
    assert seeds == [20, 21, 22, 23] and answer["takes"][0]["settings"]["seed"] == 20
    assert answer["warnings"][-1] == f"take 1 stays under min_length 1 s after {sp.TRIES} tries"
