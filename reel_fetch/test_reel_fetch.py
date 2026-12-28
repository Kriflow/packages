"""reel_fetch with a fake downloader, a fake transcriber and a fake speech engine, so nothing
reaches the network: the output's frontmatter and sections, the frames ffmpeg cuts (a red second
then a blue one: the 0.5 s grid plus the cut), the link from the input file, the cookies reaching
yt-dlp only when set, a refused download's reason in plain words, and the engine asked to
transcribe (no text, language auto) with its heard words grouped into lines. The real download
and transcription are the README's smoke run."""

import email
import email.policy
import json
import shutil
import subprocess
import sys
import threading
import types
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
import reel_fetch as rf
from mcp.server.mcpserver.exceptions import ToolError

from kriflow_connectors.packages import read_manifest

HERE = Path(__file__).parent
INFO = {
    "extractor_key": "Youtube",
    "id": "abc123",
    "title": 'A "quoted": title',
    "uploader": "Someone",
    "duration": 2.2,
    "view_count": 1200,
    "like_count": None,  # not given: left out
}
needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg is not on PATH")


def fake_download(url: str, folder: Path, cookies: str | None) -> tuple[dict[str, Any], Path]:
    video = folder / "video.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=red:s=320x568:d=1.2:r=20",
         "-f", "lavfi", "-i", "color=blue:s=320x568:d=1:r=20",
         "-filter_complex", "[0][1]concat=n=2:v=1", "-pix_fmt", "yuv420p", str(video)],
        check=True,
    )  # fmt: skip
    return INFO, video


def fake_transcribe(video: Path) -> tuple[str, list[tuple[float, float, str]]]:
    assert video.is_file()
    return "ne", [(0.0, 1.25, "नमस्ते"), (61.5, 63.0, "second line")]


@needs_ffmpeg
def test_the_output_frontmatter_transcript_and_frames(tmp_path: Path) -> None:
    out = tmp_path / "reel.md"
    answer = rf.fetch_reel(
        "https://youtu.be/abc123", str(out), None, fake_download, fake_transcribe
    )
    assert answer["frames"] == 6 and answer["lines"] == 2 and answer["language"] == "ne"
    text = out.read_text()
    head, body = text.split("\n---\n", 1)
    assert head.splitlines() == [
        "---",
        'url: "https://youtu.be/abc123"',
        'platform: "youtube"',
        'video_id: "abc123"',
        'title: "A \\"quoted\\": title"',
        'uploader: "Someone"',
        "duration: 2.2",
        "view_count: 1200",
        'language: "ne"',
    ]
    assert "## Transcript\n\n- [00:00.0 - 00:01.2] नमस्ते\n- [01:01.5 - 01:03.0] second line" in body
    frames = [ln for ln in body.splitlines() if ln.startswith("- frames/")]
    assert frames == [
        "- frames/001.jpg at 0.00s",
        "- frames/002.jpg at 0.50s",
        "- frames/003.jpg at 1.00s",
        "- frames/004.jpg at 1.20s",  # the cut to blue
        "- frames/005.jpg at 1.50s",
        "- frames/006.jpg at 2.00s",
    ]
    assert sorted(p.name for p in (tmp_path / "frames").iterdir())[-1] == "006.jpg"
    assert (tmp_path / "frames.png").read_bytes()[:4] == b"\x89PNG"
    kept = (tmp_path / "reel.mp4").read_bytes()
    assert kept[4:8] == b"ftyp" and kept.index(b"moov") < kept.index(b"mdat")


@needs_ffmpeg
def test_no_speech_says_so(tmp_path: Path) -> None:
    out = tmp_path / "reel.md"
    rf.fetch_reel("https://x", str(out), None, fake_download, lambda v: ("", []))
    assert "## Transcript\n\n(no speech)\n" in out.read_text()


class FakeYDL:
    """yt_dlp.YoutubeDL: records its options, then answers or raises as told."""

    seen: list[dict[str, Any]] = []
    error: str | None = None

    def __init__(self, options: dict[str, Any]) -> None:
        jar = options.get("cookiefile")
        FakeYDL.seen.append({**options, "jar": Path(jar).read_text() if jar else None})

    def __enter__(self) -> "FakeYDL":
        return self

    def __exit__(self, *exc: object) -> None:
        pass

    def extract_info(self, url: str, download: bool) -> dict[str, Any]:
        if FakeYDL.error:
            raise DownloadError(FakeYDL.error)
        return {**INFO, "requested_downloads": [{"filepath": "/x/video.mp4"}]}


class DownloadError(Exception):
    pass


@pytest.fixture
def ydl(monkeypatch: pytest.MonkeyPatch) -> type[FakeYDL]:
    FakeYDL.seen, FakeYDL.error = [], None
    module = types.ModuleType("yt_dlp")
    module.YoutubeDL = FakeYDL  # type: ignore[attr-defined]
    module.utils = types.SimpleNamespace(DownloadError=DownloadError)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "yt_dlp", module)
    return FakeYDL


def test_cookies_reach_yt_dlp_only_when_set(ydl, tmp_path: Path) -> None:
    rf.download("https://www.instagram.com/reel/x/", tmp_path, None)
    jar = "# Netscape HTTP Cookie File\n.instagram.com\tTRUE\t/\tTRUE\t0\tsessionid\tabc\n"
    rf.download("https://www.instagram.com/reel/x/", tmp_path, jar)
    assert "cookiefile" not in ydl.seen[0]
    assert ydl.seen[1]["jar"] == jar


def test_tiktok_prefers_h264_and_the_other_sites_keep_their_format(ydl, tmp_path: Path) -> None:
    before = "b[height<=720]/bv*[height<=720]+ba/b"
    for url, wanted in {
        "https://www.tiktok.com/@someone/video/1": f"b[vcodec=h264]/{before}",
        "https://vm.tiktok.com/abc/": f"b[vcodec=h264]/{before}",
        "https://www.youtube.com/shorts/x": before,
        "https://www.facebook.com/reel/1": before,
        "https://www.instagram.com/reel/x/": before,
    }.items():
        rf.download(url, tmp_path, None)
        assert ydl.seen[-1]["format"] == wanted
    text = rf.markdown("https://x", {**INFO, "extractor_key": "TikTok"}, "ne", [], [])
    assert 'platform: "tiktok"' in text


def test_the_tool_reads_the_setup_cookies(monkeypatch: pytest.MonkeyPatch) -> None:
    got = []
    monkeypatch.setattr(rf, "fetch_reel", lambda url, out, cookies: got.append(cookies) or {})
    monkeypatch.delenv(rf.COOKIES_ENV, raising=False)
    rf.reel_fetch(url="https://x", output_path="/o/reel.md", output="reel.md")
    monkeypatch.setenv(rf.COOKIES_ENV, "  ")
    rf.reel_fetch(url="https://x", output_path="/o/reel.md")
    monkeypatch.setenv(rf.COOKIES_ENV, "jar")
    rf.reel_fetch(url="https://x", output_path="/o/reel.md")
    assert got == [None, None, "jar"]


def test_the_url_comes_from_the_input_files_frontmatter(monkeypatch, tmp_path: Path) -> None:
    got = []
    monkeypatch.setattr(rf, "fetch_reel", lambda url, out, cookies: got.append(url) or {})
    link = tmp_path / "link.md"
    link.write_text('---\nstatus: picked\nurl: "https://www.instagram.com/reel/x/"\n---\n\nnote\n')
    rf.reel_fetch(input="link.md", input_path=str(link), output_path="/o/reel.md")
    rf.reel_fetch(input_paths=[str(link)], output_path="/o/reel.md")
    rf.reel_fetch(url="https://youtu.be/y", input_path=str(link), output_path="/o/reel.md")
    link.write_text("no frontmatter\nurl: https://not-this\n")
    rf.reel_fetch(input_path=str(link), output_path="/o/reel.md")
    assert got == ["https://www.instagram.com/reel/x/"] * 2 + ["https://youtu.be/y", ""]


@pytest.mark.parametrize(
    ("site_said", "plain"),
    [
        (
            "ERROR: [instagram] x: Requested content is not available, rate-limit reached or"
            " login required. Use --cookies",
            "the site needs a login",
        ),
        ("ERROR: [youtube] x: Sign in to confirm you're not a bot.", "the site needs a login"),
        ("ERROR: [youtube] x: Private video. Sign in if you've been granted access", "private"),
        ("ERROR: [youtube] x: Video unavailable. This video has been removed", "removed"),
        ("ERROR: Unsupported URL: https://example.com/v", "unsupported URL"),
        ("ERROR: something new", "Could not download the video: something new"),
    ],
)
def test_a_refused_download_says_why(ydl, tmp_path: Path, site_said: str, plain: str) -> None:
    ydl.error = site_said
    with pytest.raises(ToolError) as e:
        rf.download("https://x", tmp_path, None)
    message = str(e.value)
    assert message.startswith("Could not download the video: ") and plain in message
    assert site_said.removeprefix("ERROR: ") in message  # the site's own words too


def test_missing_url_or_output_is_named(tmp_path: Path) -> None:
    with pytest.raises(ToolError, match="link"):
        rf.fetch_reel(" ", str(tmp_path / "reel.md"), None, fake_download, fake_transcribe)
    with pytest.raises(ToolError, match="output"):
        rf.fetch_reel("https://x", "", None, fake_download, fake_transcribe)


def test_the_manifest_reads() -> None:
    manifest = read_manifest(HERE)
    assert "required" not in manifest["params"]  # the link may come from the input file
    aligner, cookies = manifest["config"]
    assert aligner["scope"] == "shared" and aligner["env"] == rf.ALIGN_ENV
    assert manifest["services"] == [
        {"name": "aligner", "url": "align_endpoint", "health": "/health"}
    ]
    assert cookies["secret"] and not cookies["required"] and cookies["env"] == rf.COOKIES_ENV


def word(w: str, a: float, b: float) -> dict[str, Any]:
    return {"word": w, "start_time": a, "end_time": b}


def test_heard_words_become_lines_on_pauses_and_at_twelve_words() -> None:
    heard = [word("Hi", 0.0, 0.3), word("there.", 0.35, 0.8), word("Next", 1.5, 1.7)]
    heard += [word(f"w{i}", 2.5 + i * 0.2, 2.65 + i * 0.2) for i in range(14)]
    lines = rf.lines_of(heard)
    assert lines[0] == (0.0, 0.8, "Hi there.")  # 0.7 s pause: a new line
    assert lines[1][2].split() == ["Next"]
    assert len(lines[2][2].split()) == 12 and lines[3][2] == "w12 w13"
    assert rf.lines_of([]) == []


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """A fake speech engine's /v1/align: records the form, answers `answer`."""
    seen: dict[str, Any] = {"answer": {"timestamps": [], "language": "ne", "heard": [
        word("नमस्ते", 0.1, 0.6), word("दाइ", 0.7, 1.0)]}}  # fmt: skip

    class Align(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            form = email.message_from_bytes(
                b"Content-Type: " + self.headers["Content-Type"].encode() + b"\r\n\r\n" + body,
                policy=email.policy.HTTP,
            )
            seen["path"] = self.path
            seen["form"] = {p.get_param("name", header="content-disposition"): p.get_content()
                            for p in form.iter_parts()}  # fmt: skip
            out = json.dumps(seen["answer"]).encode()
            self.send_response(seen.get("status", 200))
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, *_: Any) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Align)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv(rf.ALIGN_ENV, f"http://127.0.0.1:{server.server_port}/")
    yield seen
    server.shutdown()


@needs_ffmpeg
def test_the_engine_transcribes_with_no_text_and_language_auto(engine, tmp_path: Path) -> None:
    _, video = fake_download("", tmp_path, None)
    with_sound = tmp_path / "sound.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(video), "-f", "lavfi", "-i", "sine=d=2.2",
         "-shortest", str(with_sound)],
        check=True,
    )  # fmt: skip
    language, lines = rf.transcribe(with_sound)
    assert engine["path"] == "/v1/align"
    assert engine["form"]["text"] == "" and engine["form"]["language"] == "auto"
    assert engine["form"]["file"][:4] == b"RIFF"  # 16 kHz mono WAV
    assert language == "ne" and lines == [(0.1, 1.0, "नमस्ते दाइ")]
    assert rf.transcribe(video) == ("", [])  # no sound track: nothing to ask


@needs_ffmpeg
def test_an_engine_too_old_or_missing_is_named(engine, monkeypatch, tmp_path: Path) -> None:
    _, video = fake_download("", tmp_path, None)
    sound = tmp_path / "s.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=d=1", str(sound)], check=True
    )
    engine["answer"] = {"timestamps": [], "heard": []}  # before speech 1.6.0: no language
    with pytest.raises(ToolError, match="before speech 1.6.0"):
        rf.transcribe(sound)
    engine["status"], engine["answer"] = 422, {"detail": "text missing"}
    with pytest.raises(ToolError, match="answered 422"):
        rf.transcribe(sound)
    monkeypatch.delenv(rf.ALIGN_ENV)
    with pytest.raises(ToolError, match="ALIGN_ENDPOINT"):
        rf.transcribe(sound)
