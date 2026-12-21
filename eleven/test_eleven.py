"""The eleven connector against a fake ElevenLabs (a local HTTP server): no real key is read and
no request leaves the machine. First the quote, the money guard, retries and the key, in the
core's environment; then the whole flow (quote, design, takes, assemble) over stdio MCP from the
package's own environment, synced here; word timing against a fake aligner, and opt-in a speech
engine's Whisper on a fixture whose word starts are known (ELEVEN_TEST_ALIGN, the engine's URL)."""

import base64
import http.server
import io
import json
import math
import os
import shutil
import struct
import subprocess
import threading
import wave
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import anyio
import eleven as el
import pytest
from mcp import Client, StdioServerParameters
from mcp.server.mcpserver.exceptions import ToolError

from kriflow_connectors import setup
from kriflow_connectors.packages import read_manifest

HERE = Path(__file__).parent
SECRET = "sk-test-SECRET-5d1e"
SCRIPT = {
    "name": "toaster",
    "language": "en",
    "respell": {"Toastmaster": "Toast-master"},
    "cast": {
        "N": {"saved": "narrator"},
        "T": {"description": "a tinny, cheerful kitchen appliance voice", "seed": 31},
    },
    "lines": [
        {"line": "N1", "who": "N", "text": "Every morning the Toastmaster waits.", "tag": "flat"},
        {"line": "T1", "who": "T", "text": "Push the lever!", "tag": "eager", "gap": 0.5},
        {"line": "N2", "who": "N", "text": "Nobody pushes it.", "gap": 0.4},
        {"line": "T2", "who": "T", "text": "Please, anyone, push it now.", "gap": 0.6},
    ],
    "tail": 0.5,
}


def tones(lengths: list[float], gap: float = 0.4, rate: int = 24000) -> bytes:
    """A WAV of tone bursts (each a line said) between silences, as a take or a preview."""
    frames: list[int] = [0] * int(rate * 0.2)
    for n in lengths:
        frames += [int(9000 * math.sin(2 * math.pi * 220 * i / rate)) for i in range(int(rate * n))]
        frames += [0] * int(rate * gap)
    b = io.BytesIO()
    with wave.open(b, "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(rate)
        w.writeframes(struct.pack(f"<{len(frames)}h", *frames))
    return b.getvalue()


class Fake(http.server.BaseHTTPRequestHandler):
    """ElevenLabs as the connector calls it. `state` sets the account and failures and records
    every request."""

    state: dict[str, Any] = {}

    def _send(self, code: int, data: Any) -> None:
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("character-cost", str(self.state.get("cost", 0)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        self.state["seen"].append(("GET", self.path, None))
        if self.headers.get("xi-api-key") != SECRET:
            return self._send(401, {"detail": f"invalid_api_key {self.headers.get('xi-api-key')}"})
        if self.state.get("no_user_read"):
            return self._send(401, {"detail": {"status": "missing_permissions user_read"}})
        self._send(200, {"character_count": 1000, "character_limit": self.state["limit"]})

    def do_POST(self) -> None:  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.state["seen"].append(("POST", self.path, body))
        if self.headers.get("xi-api-key") != SECRET:
            return self._send(401, {"detail": f"bad key {self.headers.get('xi-api-key')}"})
        if self.state.get("fail_after") is not None:
            if self.state["fail_after"] == 0:
                return self._send(500, {"detail": "busy"})
            self.state["fail_after"] -= 1
        if self.path.startswith("/v1/text-to-voice/design"):
            # the designed voice's two lines, said twice (the text was repeated to 100 chars)
            audio = base64.b64encode(tones([1.2, 0.6, 1.2, 0.6])).decode()
            previews = [{"generated_voice_id": f"g{i}", "audio_base_64": audio} for i in range(3)]
            return self._send(200, {"previews": previews})
        audio = base64.b64encode(tones([0.8])).decode()
        self._send(200, {"audio_base64": audio, "alignment": {"characters": []}})

    def log_message(self, *a: Any) -> None:
        pass


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    Fake.state = {"seen": [], "limit": 100000}
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Fake)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_port}"
    monkeypatch.setenv("ELEVENLABS_API_URL", url)
    monkeypatch.setenv(el.KEY_ENV, SECRET)
    Fake.state["url"] = url
    yield Fake.state
    srv.shutdown()


@pytest.fixture
def world(tmp_path: Path) -> dict[str, str]:
    """A world's assets with its saved voices, a script and a stage's output path."""
    assets = tmp_path / "assets"
    (assets / el.VOICES).mkdir(parents=True)
    voices = {"narrator": {"name": "Narrator", "voice_id": "vid-narrator"}}
    (assets / el.VOICES / "voices.json").write_text(json.dumps(voices))
    script = tmp_path / "script" / "voice.json"
    script.parent.mkdir()
    script.write_text(json.dumps(SCRIPT))
    out = tmp_path / "stage" / "artifacts"
    return {"assets_path": str(assets), "input_path": str(script), "out": str(out)}


def paid(seen: list) -> list:
    return [s for s in seen if s[0] == "POST"]


def no_secret_in(folder: Path) -> None:
    for f in folder.rglob("*"):
        if f.is_file():
            assert SECRET.encode() not in f.read_bytes(), f


def test_the_quote_counts_characters_as_voice_eleven_and_spends_nothing(api, world) -> None:
    out = Path(world["out"]) / "quote.json"
    q = el.eleven(
        output_path=str(out), input_path=world["input_path"], assets_path=world["assets_path"]
    )
    design = len(el.design_text([SCRIPT["lines"][1], SCRIPT["lines"][3]], SCRIPT["respell"])[0])
    n1 = len("[flat] Every morning the Toast-master waits.")  # the tag, the respelling
    assert q["design"] == {"T": design} and q["takes"] == {"N1": n1, "N2": 17}
    assert q["characters"] == design + n1 + 17 and q["calls"] == 3
    assert q["remaining"] == 99000 and q["enough"] is True
    assert json.loads(out.read_text())["characters"] == q["characters"]
    assert paid(api["seen"]) == []
    assert design >= el.MIN_DESIGN


def test_a_paid_step_spends_only_with_confirm(api, world) -> None:
    out = str(Path(world["out"]) / "design.json")
    with pytest.raises(ToolError, match="Nothing was made.*confirm"):
        el.eleven_design(output_path=out, input_path=world["input_path"])
    with pytest.raises(ToolError, match="Nothing was made.*confirm"):
        el.eleven_takes(
            output_path=out, input_path=world["input_path"], assets_path=world["assets_path"]
        )
    assert paid(api["seen"]) == []


def test_max_chars_spends_without_confirm_when_the_quote_fits(api, world) -> None:
    r = el.eleven_takes(
        output_path=str(Path(world["out"]) / "takes.json"),
        input_path=world["input_path"],
        assets_path=world["assets_path"],
        max_chars=61,  # the takes quote exactly
    )
    assert r["takes"] == 2 and r["characters"] == 61 and len(paid(api["seen"])) == 2


def test_over_max_chars_refuses_unless_confirmed(api, world) -> None:
    out = str(Path(world["out"]) / "takes.json")
    kw = {"input_path": world["input_path"], "assets_path": world["assets_path"], "max_chars": 60}
    with pytest.raises(ToolError, match=r"Nothing was made: over params.max_chars \(60\).*confirm"):
        el.eleven_takes(output_path=out, **kw)
    with pytest.raises(ToolError, match="Nothing was made.*max_chars"):
        el.eleven_design(output_path=out, input_path=world["input_path"], max_chars=10)
    assert paid(api["seen"]) == []
    assert el.eleven_takes(output_path=out, confirm=True, **kw)["takes"] == 2  # a yes wins


def test_max_chars_still_refuses_when_too_few_characters_are_left(api, world) -> None:
    api["limit"] = 1010  # 10 left
    with pytest.raises(ToolError, match="NOT ENOUGH"):
        el.eleven_takes(
            output_path=str(Path(world["out"]) / "takes.json"),
            input_path=world["input_path"],
            assets_path=world["assets_path"],
            max_chars=1500,
        )
    assert paid(api["seen"]) == []


def test_too_few_characters_left_refuses_before_any_spend(api, world) -> None:
    api["limit"] = 1010  # 10 left
    with pytest.raises(ToolError, match="NOT ENOUGH"):
        el.eleven_design(
            output_path=str(Path(world["out"]) / "d.json"),
            input_path=world["input_path"],
            confirm=True,
        )
    assert paid(api["seen"]) == []


def test_takes_speak_each_saved_line_on_the_worlds_voice(api, world) -> None:
    out = Path(world["out"]) / "takes.json"
    r = el.eleven_takes(
        idempotency_key="voice",
        output_path=str(out),
        input_path=world["input_path"],
        assets_path=world["assets_path"],
        confirm=True,
    )
    assert r["takes"] == 2
    bodies = [b for _, _, b in paid(api["seen"])]
    assert [b["inputs"][0] for b in bodies] == [
        {"voice_id": "vid-narrator", "text": "[flat] Every morning the Toast-master waits."},
        {"voice_id": "vid-narrator", "text": "Nobody pushes it."},
    ]
    assert all(b["model_id"] == el.SPEAK_MODEL for b in bodies)
    takes = json.loads(out.read_text())["takes"]
    assert Path(takes["N1"]["file"]).name == "N1_t1.mp3" and Path(takes["N2"]["file"]).is_file()
    assert len((out.parent / "credits.log").read_text().splitlines()) == 2


def test_a_retried_call_never_pays_twice(api, world) -> None:
    kw = {
        "idempotency_key": "voice",
        "output_path": str(Path(world["out"]) / "takes.json"),
        "input_path": world["input_path"],
        "assets_path": world["assets_path"],
        "confirm": True,
    }
    api["fail_after"] = 1  # the second line fails
    with pytest.raises(ToolError, match="HTTP 500"):
        el.eleven_takes(**kw)
    api["fail_after"] = None
    el.eleven_takes(**kw)
    texts = [b["inputs"][0]["text"] for _, _, b in paid(api["seen"])]
    assert texts.count("Nobody pushes it.") == 2  # failed once, then made
    assert sum("Toast-master" in t for t in texts) == 1  # made once, reused on the retry
    el.eleven_takes(**{**kw, "idempotency_key": "voice.1"})  # a send-back makes new takes
    assert len(paid(api["seen"])) == 5


def test_an_unknown_saved_voice_fails_before_any_spend(api, world) -> None:
    (Path(world["assets_path"]) / el.VOICES / "voices.json").write_text("{}")
    with pytest.raises(ToolError, match="no saved voice named 'narrator'"):
        el.eleven_takes(
            output_path=str(Path(world["out"]) / "t.json"),
            input_path=world["input_path"],
            assets_path=world["assets_path"],
            confirm=True,
        )
    assert api["seen"] == []


def test_design_makes_three_previews_per_designed_voice(api, world) -> None:
    out = Path(world["out"]) / "design.json"
    r = el.eleven_design(
        idempotency_key="d", output_path=str(out), input_path=world["input_path"], confirm=True
    )
    [(_, path, body)] = paid(api["seen"])
    assert path == "/v1/text-to-voice/design" and body["seed"] == 31
    assert body["model_id"] == el.DESIGN_MODEL and body["text"].startswith(
        "[eager] Push the lever!"
    )
    cast = json.loads(out.read_text())["cast"]
    assert [Path(p).name for p in cast["T"]["previews"]] == ["T_1.mp3", "T_2.mp3", "T_3.mp3"]
    assert cast["T"]["reps"] == 2 and '"T: 2"' in r["message"]


def test_the_key_never_appears_in_an_error_or_a_file(api, world, monkeypatch) -> None:
    monkeypatch.setenv(el.KEY_ENV, SECRET + "-wrong")  # the fake echoes a wrong key back
    with pytest.raises(ToolError) as e:
        el.eleven(output_path=str(Path(world["out"]) / "q.json"), input_path=world["input_path"])
    assert "HTTP 401" in str(e.value) and "***" in str(e.value) and SECRET not in str(e.value)
    assert el.check_setup()["ok"] is False and SECRET not in el.check_setup()["message"]
    no_secret_in(Path(world["out"]).parent)


def test_the_setup_test(api, monkeypatch) -> None:
    assert el.check_setup() == {"ok": True, "message": "99000 of 100000 characters remaining."}
    api["no_user_read"] = True
    assert el.check_setup()["ok"] is True and "user_read" in el.check_setup()["message"]
    assert el.eleven_credits()["remaining"] is None
    monkeypatch.delenv(el.KEY_ENV)
    assert el.check_setup() == {
        "ok": False,
        "message": "no ElevenLabs API key: set it on the package's Setup (ELEVENLABS_API_KEY)",
    }


def test_a_worlds_own_key_wins_over_the_shared_one() -> None:
    """The core's resolution of the Manifest's key field: shared, a world may override."""
    manifest = read_manifest(HERE)
    [field] = [f for f in manifest["config"] if f["key"] == "api_key"]
    assert field["secret"] and field["scope"] == "shared" and field["env"] == el.KEY_ENV
    shared, own = {"api_key": "shared-key"}, {"api_key": "world-key"}
    assert setup.environment(manifest, setup.resolve(manifest, shared, own), HERE) == {
        el.KEY_ENV: "world-key"
    }
    assert setup.environment(manifest, setup.resolve(manifest, shared, {}), HERE) == {
        el.KEY_ENV: "shared-key"
    }


# ---- the whole flow over stdio MCP, from the package's own environment ----


def package_env(tmp: Path, *extra: str) -> Path:
    """This folder copied and synced as its install step would, without the model fetch."""
    uv = shutil.which("uv")
    if not uv:
        pytest.skip("uv is not on PATH")
    folder = tmp / "eleven"
    shutil.copytree(HERE, folder, ignore=shutil.ignore_patterns(".venv", "models", "__pycache__"))
    sync = [uv, "sync", "--frozen", "--no-dev", *extra]
    subprocess.run(sync, cwd=folder, check=True, capture_output=True)
    return folder


@pytest.fixture(scope="module")
def server(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return package_env(tmp_path_factory.mktemp("pkg"))


def tool(folder: Path, env: dict[str, str], name: str, **arguments: Any) -> tuple[bool, Any]:
    params = StdioServerParameters(
        command=str(folder / ".venv/bin/python"), args=["eleven.py"], cwd=str(folder), env=env
    )

    async def go() -> Any:
        async with Client(params, cache=None) as client:
            return await client.call_tool(name, arguments)

    result = anyio.run(go)
    text = result.content[0].text
    return result.is_error, text if result.is_error else json.loads(text)


def test_quote_design_takes_assemble_over_mcp(server, api, world) -> None:
    env = {"ELEVENLABS_API_URL": api["url"], el.KEY_ENV: SECRET, "PATH": os.environ["PATH"]}
    out = Path(world["out"])
    base = {"input_path": world["input_path"], "assets_path": world["assets_path"]}

    err, q = tool(server, env, "eleven", output_path=str(out / "quote.json"), **base)
    assert not err and q["calls"] == 3 and paid(api["seen"]) == []
    err, d = tool(
        server, env, "eleven_design", output_path=str(out / "design.json"), confirm=True, **base
    )
    assert not err, d
    err, t = tool(
        server, env, "eleven_takes", output_path=str(out / "takes.json"), confirm=True, **base
    )
    assert not err and t["takes"] == 2
    err, a = tool(
        server,
        env,
        "eleven_assemble",
        output_path=str(out / "timings.json"),
        input_paths=[world["input_path"], str(out / "takes.json"), str(out / "design.json")],
        assets_path=world["assets_path"],
        pick={"T": 2},
        align=False,
        input="voice.json",  # the core also sends the artifact names; they are ignored
        output="timings.json",
    )
    assert not err, a
    assert [p.name for p in sorted((out / "takes").glob("T*"))] == ["T1_p2.wav", "T2_p2.wav"]
    lines = json.loads((out / "toaster-lines.json").read_text())
    assert [ln["line"] for ln in lines] == ["N1", "T1", "N2", "T2"]
    assert all(b["start"] - a["end"] >= 0.39 for a, b in zip(lines, lines[1:], strict=False))
    timings = json.loads((out / "timings.json").read_text())
    [take] = timings["takes"]
    assert take["file"] == "toaster-voice.wav" and (out / take["file"]).is_file()
    assert abs(take["duration"] - a["seconds"]) < 0.01
    first = take["lines"][0]
    assert set(first) >= {"text", "pause_after", "directions", "cut_in", "cut_out", "words"}
    assert first["directions"] == ["flat"] and first["words"] == []
    assert not any(ln["joined_next"] for ln in take["lines"])
    assert all(ln["cut_in"] < ln["cut_out"] for ln in take["lines"])
    no_secret_in(out)


def test_assemble_says_which_line_has_no_take(server, world) -> None:
    env = {"PATH": os.environ["PATH"]}
    err, text = tool(
        server,
        env,
        "eleven_assemble",
        output_path=str(Path(world["out"]) / "timings.json"),
        input_path=world["input_path"],
        assets_path=world["assets_path"],
        align=False,
    )
    assert err and "give eleven_assemble its design.json" in text


# ---- word timing: a fake aligner, and opt-in the speech engine's real Whisper ----


HEARD = "Push the liver. Please anyone push it now"  # one letter wrong of 33


class Aligner(http.server.BaseHTTPRequestHandler):
    """A speech engine's /v1/align with `forced`: every word a second long, probability 0.9.
    `state` records each form it was sent."""

    state: dict[str, Any] = {}

    def do_POST(self) -> None:  # noqa: N802
        body = self.rfile.read(int(self.headers["Content-Length"]))
        form = {}
        for part in body.split(b"\r\n--")[:-1]:
            head, _, value = part.partition(b"\r\n\r\n")
            name = head.split(b'name="')[1].split(b'"')[0].decode()
            form[name] = value if name == "file" else value.decode()
        self.state["seen"].append(form)
        if not form["text"]:  # transcription (speech 1.6.0): only what was heard
            heard = [{"word": w, "start_time": 0, "end_time": 1} for w in HEARD.split()]
            return self._json({"timestamps": [], "heard": heard, "language": form["language"]})
        words = form["text"].split()
        stamps = [
            {"word": w, "start_time": i, "end_time": i + 1.0, "probability": 0.9}
            for i, w in enumerate(words)
        ]
        self._json({"timestamps": stamps, "heard": None})

    def _json(self, answer: dict) -> None:
        data = json.dumps(answer).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *_: Any) -> None:
        pass


@pytest.fixture
def aligner() -> Iterator[dict[str, Any]]:
    Aligner.state = {"seen": []}
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Aligner)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield {**Aligner.state, "url": f"http://127.0.0.1:{srv.server_port}"}
    srv.shutdown()


def align_tool(folder: Path, tmp: Path, endpoint: str | None) -> tuple[bool, Any]:
    """eleven_align on a Nepali line of the `say` fixture's track, from the package's own
    environment, with ALIGN_ENDPOINT set to `endpoint` (left out when None)."""
    lines = tmp / "lines.json"
    lines.write_text(
        json.dumps([{"line": "N1", "who": "N", "text": "नमस्ते, साथी!", "start": 0.6, "end": 2.0}])
    )
    env = {"PATH": os.environ["PATH"], **({el.ALIGN_ENV: endpoint} if endpoint else {})}
    out = tmp / "stage" / "timings.json"
    out.parent.mkdir(exist_ok=True)
    paths = [str(HERE / "fixtures" / "say.flac"), str(lines)]
    return tool(folder, env, "eleven_align", output_path=str(out), input_paths=paths, language="ne")


def test_words_are_timed_by_the_aligner_in_the_lines_language(server, aligner, tmp_path) -> None:
    err, r = align_tool(server, tmp_path, aligner["url"])
    assert not err, r
    words = json.loads((tmp_path / "stage" / "words.json").read_text())
    assert [w["word"] for w in words] == ["नमस्ते", "साथी"]
    (form,) = aligner["seen"]
    assert form["language"] == "ne" and form["forced"] == "true" and form["text"] == "नमस्ते साथी"
    assert form["file"].startswith(b"RIFF")
    timed = json.loads((tmp_path / "stage" / "timings.json").read_text())
    assert [w["confidence"] for w in timed["takes"][0]["lines"][0]["words"]] == [0.9, 0.9]


def test_no_aligner_fails_only_when_words_are_timed(server, tmp_path) -> None:
    err, r = align_tool(server, tmp_path, None)
    assert err and "no aligner" in r and "ALIGN_ENDPOINT" in r and "align: false" in r


def test_an_unreachable_aligner_is_named(server, tmp_path) -> None:
    err, r = align_tool(server, tmp_path, "http://127.0.0.1:9")
    assert err and "the aligner at http://127.0.0.1:9 cannot be reached" in r


# ---- line-ups and picks: previews and takes read back, then a gate's note picks ----


def made_previews_and_two_takes(world: dict[str, str]) -> dict[str, str]:
    """design.json, takes.json (take 1) and takes2.json (take 2) as three paid stages leave
    them, each in its own stage folder."""
    kw = {"input_path": world["input_path"], "assets_path": world["assets_path"], "confirm": True}
    root = Path(world["out"]).parent.parent
    files = {
        "design": str(root / "design" / "design.json"),
        "takes": str(root / "takes" / "takes.json"),
        "takes2": str(root / "takes2" / "takes2.json"),
    }
    el.eleven_design(idempotency_key="d", output_path=files["design"], **kw)
    el.eleven_takes(idempotency_key="t", output_path=files["takes"], **kw)
    el.eleven_takes(idempotency_key="t2", output_path=files["takes2"], take=2, lines=["N1"], **kw)
    return files


def test_a_lineup_reads_back_each_preview_and_take(server, api, aligner, world) -> None:
    made = made_previews_and_two_takes(world)
    out = Path(world["out"]) / "line-up.md"
    env = {"PATH": os.environ["PATH"], el.ALIGN_ENV: aligner["url"]}
    inputs = [world["input_path"], made["design"], made["takes"], made["takes2"]]
    err, r = tool(server, env, "eleven_lineup", output_path=str(out), input_paths=inputs)
    assert not err, r
    assert sorted((out.parent / "lineup").iterdir()) == [
        out.parent / "lineup" / "T.mp3",
        out.parent / "lineup" / "takes.mp3",
    ]
    assert (out.parent / "lineup" / "T.mp3").read_bytes()[:2] == b"\xff\xfb"  # an MP3 frame
    md = out.read_text()
    said = "Push the lever! Please, anyone, push it now."
    assert f"Says: {said}" in md and "seed 31" in md
    # each preview cut to one time through its lines, read back, its CER against the lines
    rows = [r for r in md.splitlines() if r.startswith("| ")]
    cer = 0.03
    assert [r.split(" | ")[0] for r in rows[1:4]] == ["| 1", "| 2", "| 3"]
    assert all(f"| {HEARD} | {cer} |" in r and "uncut" not in r for r in rows[1:4])
    takes = [r.split(" | ")[:3] for r in rows if r.startswith(("| N1", "| N2"))]
    assert takes == [["| N1", "N", "1"], ["| N1", "N", "2"], ["| N2", "N", "1"]]
    assert "`T: 1, N1: 2`" in md
    forms = aligner["seen"]
    assert len(forms) == 6 and all(f["text"] == "" and f["language"] == "en" for f in forms)
    assert paid(api["seen"]) and len(paid(api["seen"])) == 4  # the line-up spent nothing more
    err, r = tool(
        server,
        {"PATH": os.environ["PATH"]},
        "eleven_lineup",
        output_path=str(out),
        input_paths=inputs,
    )
    assert err and "no aligner" in r and "align: false" in r
    err, r = tool(
        server,
        {"PATH": os.environ["PATH"]},
        "eleven_lineup",
        output_path=str(out),
        input_paths=inputs,
        align=False,
        language="auto",
    )
    assert not err and "| 1 | " in out.read_text() and "| - | - |" in out.read_text()
    assert el._cell(0.0) == "0.0"  # a perfect read-back is a CER, not an empty cell


def decision(folder: Path, note: str) -> str:
    """A gate's decision.md as the core writes it, its frontmatter numbers included."""
    folder.mkdir(parents=True, exist_ok=True)
    f = folder / "decision.md"
    f.write_text(
        f'---\ntype: "decision"\nstage_index: 3\nkind: "approve"\n---\n'
        f"# Decision at voices\n\nApproved.\n\nNote: {note}\n"
    )
    return str(f)


def test_the_gates_note_picks_previews_and_takes_and_pins_the_voice(server, api, world) -> None:
    made = made_previews_and_two_takes(world)
    root = Path(world["out"]).parent.parent
    note = decision(root / "gate", "t: 3, N1: 2. Lovely.")
    out = root / "pick" / "voice.json"
    inputs = [made["design"], made["takes"], made["takes2"], note]
    r = el.eleven_pick(
        output_path=str(out),
        input_path=world["input_path"],
        input_paths=inputs,
        assets_path=world["assets_path"],
    )
    assert r["picks"] == {"T": 3, "N1": 2} and r["pinned"] == ["T"]
    picked = json.loads(out.read_text())
    assert picked["cast"]["T"]["preview"] == 3 and picked["cast"]["N"] == {"saved": "narrator"}
    assert [ln.get("take") for ln in picked["lines"]] == [
        str(Path(made["takes2"]).parent / "takes" / "N1_t2.mp3"),
        None,
        None,
        None,
    ]
    voices = json.loads((Path(world["assets_path"]) / el.VOICES / "voices.json").read_text())
    assert voices["narrator"]["voice_id"] == "vid-narrator"  # kept
    t = voices["T"]
    assert (t["seed"], t["preview"], t["generated_voice_id"]) == (31, 3, "g2")
    assert t["description"] == SCRIPT["cast"]["T"]["description"]
    assert t["from"].startswith("toaster design T_3 (eleven_ttv_v4, seed 31)")
    # a later script names the pinned voice like a saved one: it is designed again, same seed
    later = root / "later.json"
    later.write_text(
        json.dumps({**SCRIPT, "cast": {"N": {"saved": "narrator"}, "T": {"saved": "T"}}})
    )
    q = el.eleven(
        output_path=str(Path(world["out"]) / "q.json"),
        input_path=str(later),
        assets_path=world["assets_path"],
    )
    assert set(q["design"]) == {"T"}
    assert el.Script(str(later), world["assets_path"]).cast["T"]["preview"] == 3
    # the picked script assembles with the picked preview and take
    env = {"PATH": os.environ["PATH"]}
    err, a = tool(
        server,
        env,
        "eleven_assemble",
        output_path=str(root / "voice" / "timings.json"),
        input_paths=[str(out), made["takes"], made["design"]],
        assets_path=world["assets_path"],
        align=False,
    )
    assert not err, a
    lines = json.loads((root / "voice" / "toaster-lines.json").read_text())
    assert lines[0]["take"].endswith("N1_t2.mp3") and lines[1]["take"].endswith("T1_p3.wav")
    assert len(paid(api["seen"])) == 4


def test_a_pick_says_what_is_missing_or_wrong(api, world) -> None:
    made = made_previews_and_two_takes(world)
    root = Path(world["out"]).parent.parent
    out = str(root / "pick" / "voice.json")
    kw = {
        "output_path": out,
        "input_path": world["input_path"],
        "assets_path": world["assets_path"],
    }
    note = decision(root / "gate", "Approved, all good.")
    with pytest.raises(ToolError, match="no preview picked for T.*`T: 2`"):
        el.eleven_pick(input_paths=[made["design"], note], **kw)
    with pytest.raises(ToolError, match="preview 4 is not one of 1 to 3"):
        el.eleven_pick(input_paths=[made["design"], note], pick={"T": 4}, **kw)
    with pytest.raises(ToolError, match="line N2 has no take 2"):
        el.eleven_pick(
            input_paths=[made["design"], made["takes"], note], pick={"T": 1, "N2": 2}, **kw
        )
    with pytest.raises(ToolError, match="neither a designed voice"):
        el.eleven_pick(input_paths=[made["design"], note], pick={"T": 1, "X9": 1}, **kw)
    assert not (Path(world["assets_path"]) / el.VOICES / "voices.json").read_text().count("seed")


def test_a_pin_never_replaces_another_voice(api, world) -> None:
    made = made_previews_and_two_takes(world)
    root = Path(world["out"]).parent.parent
    f = Path(world["assets_path"]) / el.VOICES / "voices.json"
    f.write_text(json.dumps({"T": {"name": "Toby", "voice_id": "vid-toby"}}))
    r = el.eleven_pick(
        output_path=str(root / "pick" / "voice.json"),
        input_path=world["input_path"],
        input_paths=[made["design"], decision(root / "gate", "T: 1")],
        assets_path=world["assets_path"],
    )
    assert r["pinned"] == ["T-toaster"]
    voices = json.loads(f.read_text())
    assert voices["T"]["voice_id"] == "vid-toby" and voices["T-toaster"]["preview"] == 1


def test_sync_voices_merges_saved_and_pinned_voices(tmp_path: Path) -> None:
    import sync_voices

    box = tmp_path / "box.json"
    box.write_text(json.dumps({"N": {"name": "Narrator", "voice_id": "n-old"}, "_note": "x"}))
    mac = tmp_path / "mac.json"
    mac.write_text(
        json.dumps({"N": {"name": "Narrator", "voice_id": "n"}, "DL": {"voice_id": "dl"}})
    )
    pinned = {"DON": {"description": "a don", "seed": 73, "preview": 2}}
    (tmp_path / "voices" / "don").mkdir(parents=True)
    (tmp_path / "voices" / "don" / "voice.json").write_text(json.dumps({"cast": pinned}))
    (tmp_path / "voices" / "don-lineup").mkdir()  # three candidates, none picked
    lineup = {
        "cast": {"D1": {"description": "x", "seed": 1}, "D2": {"description": "y", "seed": 2}}
    }
    (tmp_path / "voices" / "don-lineup" / "voice.json").write_text(json.dumps(lineup))
    got = sync_voices.merged([str(box), str(mac), str(tmp_path / "voices")])
    assert list(got) == ["N", "_note", "DL", "don"] and got["N"]["voice_id"] == "n"
    assert got["don"] == {
        "name": "DON",
        "description": "a don",
        "seed": 73,
        "preview": 2,
        "from": "voices/don/voice.json",
    }
    (tmp_path / "assets" / el.VOICES).mkdir(parents=True)
    (tmp_path / "assets" / el.VOICES / "voices.json").write_text(json.dumps(got))
    script = tmp_path / "v.json"
    script.write_text(
        json.dumps({"cast": {"D": {"saved": "don"}, "L": {"saved": "DL"}}, "lines": []})
    )
    s = el.Script(str(script), str(tmp_path / "assets"))
    assert s.designed() == ["D"] and s.cast["D"]["seed"] == 73 and s.voice_id("L") == "dl"


ENGINE = os.environ.get("ELEVEN_TEST_ALIGN", "")


@pytest.mark.skipif(not ENGINE, reason="ELEVEN_TEST_ALIGN, a running speech engine's URL")
def test_the_engine_times_known_words(tmp_path: Path) -> None:
    """24 words spoken one at a time by macOS `say`, each start known (voice-eleven's fixture):
    at least 90% start within a frame (1/30 s) of the truth, and the first on its onset."""
    folder = package_env(tmp_path)
    k = json.loads((HERE / "fixtures" / "say.json").read_text())
    line = {"line": "T1", "who": "N", "text": k["text"], "start": k["words"][0]["start"]}
    lines = tmp_path / "lines.json"
    lines.write_text(json.dumps([{**line, "end": k["end"]}]))
    env = {"PATH": os.environ["PATH"], el.ALIGN_ENV: ENGINE}
    out = tmp_path / "stage" / "timings.json"
    out.parent.mkdir()
    err, r = tool(
        folder,
        env,
        "eleven_align",
        output_path=str(out),
        input_paths=[str(HERE / "fixtures" / "say.flac"), str(lines)],
        language="en",
    )
    assert not err, r
    got = json.loads((out.parent / "words.json").read_text())
    assert [g["word"] for g in got] == k["text"].split()
    errors = [g["start"] - w["start"] for g, w in zip(got, k["words"], strict=True)]
    assert sum(abs(e) <= 1 / 30 + 0.001 for e in errors) >= 0.9 * len(errors), errors
    assert json.loads(out.read_text())["takes"][0]["check"]["coverage"] > 0.9


# ---- max_pause: pauses inside a take shortened to chada2d's silence-in-line rule ----


def line_track(spans: list[tuple[float, float]], dur: float) -> Any:
    """A 48 kHz track that sounds (a 220 Hz tone) over `spans` and is exactly silent between."""
    import numpy as np

    y = np.zeros(int(dur * 48000), np.float32)
    for a, b in spans:
        i, j = int(a * 48000), int(b * 48000)
        y[i:j] = 0.3 * np.sin(2 * np.pi * 220 * np.arange(j - i) / 48000)
    return y


def test_a_pause_inside_a_line_is_shortened_and_later_times_shift() -> None:
    """Run H2 of the map episode: the aligner stretched नक्सा over a 0.31 s pause after it."""
    track = line_track([(33.017, 33.38), (33.69, 35.092), (36.0, 37.0)], 38.0)
    rows = [
        {"line": "H2", "who": "harke", "text": "नक्सा बनाउनेले नि!", "start": 33.017, "end": 35.092},
        {"line": "N3", "who": "N", "text": "अनि?", "start": 36.0, "end": 37.0},
    ]
    words = [
        {"line": "H2", "who": "harke", "word": "नक्सा", "start": 33.207, "end": 34.327, "prob": 0.9},
        {
            "line": "H2",
            "who": "harke",
            "word": "बनाउनेले",
            "start": 34.327,
            "end": 34.947,
            "prob": 0.9,
        },
        {"line": "H2", "who": "harke", "word": "नि", "start": 34.947, "end": 35.067, "prob": 0.9},
        {"line": "N3", "who": "N", "word": "अनि", "start": 36.0, "end": 37.0, "prob": 0.9},
    ]
    before = el.quiet_runs(track[::6], 33.207, 35.067)
    assert [round(b - a, 2) for a, b in before if b - a > 0.05] == [0.31]
    y, rows2, words2, cut = el.shorten_pauses(track, rows, words, 0.25, track[::6])
    assert round(cut, 2) == 0.16 and len(track) - len(y) == round(cut * 48000)
    after = el.quiet_runs(y[::6], 33.207, words2[2]["end"])
    assert [round(b - a, 2) for a, b in after if b - a > 0.05] == [0.15]
    assert rows2[0]["start"] == 33.017 and rows2[0]["end"] == round(35.092 - cut, 3)
    assert rows2[1]["start"] == round(36.0 - cut, 3)
    assert words2[0]["start"] == 33.207 and words2[0]["end"] == round(34.327 - cut, 3)
    assert [w["start"] for w in words2[1:]] == [round(w["start"] - cut, 3) for w in words[1:]]
    assert rows[0]["end"] == 35.092 and words[1]["start"] == 34.327  # the inputs are untouched


def test_a_pause_at_a_sentence_end_inside_a_line_is_kept() -> None:
    track = line_track([(1.0, 1.8), (2.3, 3.0)], 4.0)
    rows = [{"line": "B1", "who": "B", "text": "नरुनुस् भाउजू। अबदेखि", "start": 1.0, "end": 3.0}]
    words = [
        {"line": "B1", "who": "B", "word": "नरुनुस्", "start": 1.0, "end": 1.4, "prob": 0.9},
        {"line": "B1", "who": "B", "word": "भाउजू", "start": 1.4, "end": 2.25, "prob": 0.9},
        {"line": "B1", "who": "B", "word": "अबदेखि", "start": 2.3, "end": 3.0, "prob": 0.9},
    ]
    assert el.sentence_pause(rows[0], words, 2.3)
    y, rows2, words2, cut = el.shorten_pauses(track, rows, words, 0.25, track[::6])
    assert cut == 0 and len(y) == len(track) and rows2 == rows and words2 == words


def test_without_words_every_long_pause_in_a_line_is_shortened() -> None:
    track = line_track([(0.5, 1.0), (1.4, 2.0)], 3.0)
    rows = [{"line": "A1", "who": "A", "text": "one. two", "start": 0.5, "end": 2.0}]
    y, rows2, _, cut = el.shorten_pauses(track, rows, [], 0.25, track[::6])
    assert round(cut, 2) == 0.25 and rows2[0]["end"] == round(2.0 - cut, 3)


def test_assemble_shortens_pauses_only_with_max_pause(server, tmp_path) -> None:
    """A take with a 0.4 s pause inside: without max_pause the track is the same bytes as
    before; with it the pause is cut to 0.15 s."""
    folder = tmp_path / "script"
    folder.mkdir()
    (folder / "a.wav").write_bytes(tones([0.5, 0.5]))
    script = {
        "name": "p",
        "language": "en",
        "cast": {"N": {"voice_id": "v"}},
        "lines": [{"line": "N1", "who": "N", "text": "one two", "take": "a.wav"}],
        "tail": 0.5,
    }
    (folder / "voice.json").write_text(json.dumps(script))
    env = {"PATH": os.environ["PATH"]}
    secs = {}
    for name, extra in (("plain", {}), ("cut", {"max_pause": 0.25})):
        out = tmp_path / name / "timings.json"
        out.parent.mkdir()
        err, a = tool(
            server,
            env,
            "eleven_assemble",
            output_path=str(out),
            input_path=str(folder / "voice.json"),
            align=False,
            **extra,
        )
        assert not err, a
        secs[name] = a["seconds"]
    assert round(secs["plain"] - secs["cut"], 2) == 0.25
    plain = (tmp_path / "plain" / "p-voice.wav").read_bytes()
    assert plain != (tmp_path / "cut" / "p-voice.wav").read_bytes()
