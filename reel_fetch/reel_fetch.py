"""The reel_fetch connector: a stdio MCP server whose one tool, `reel_fetch`, takes a reel or short
link (YouTube, Facebook, Instagram), downloads the video with yt-dlp, transcribes it with
faster-whisper (model small, CPU, int8, language detected) and cuts its frames with ffmpeg: one
every 0.5 s plus each scene change, as `frames/NNN.jpg` beside the output and a labelled contact
sheet `frames.png`. The output (`reel.md`) is YAML frontmatter (the video's facts) and two
sections, Transcript and Frames. The link comes from the stage's input file (link.md), its
frontmatter's `url`, or from params.url, which wins when given.

It is a Connector Package (ADR 0019): `kriflow-connector.toml` beside it is everything Kriflow
knows of it. Its one Setup field, an optional Netscape cookies.txt, arrives as
`REEL_FETCH_COOKIES` and goes to yt-dlp only when set. The install step fetches the Whisper model
into `models/small` (`python reel_fetch.py --fetch-model`), so a run downloads no model.
"""

import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

HERE = Path(__file__).parent
MODEL = HERE / "models" / "small"
COOKIES_ENV = "REEL_FETCH_COOKIES"
STEP = 0.5  # seconds between grid frames
SCENE = 0.3  # ffmpeg's scene score above which a frame is a scene change
FRAME_WIDTH = 360
SHEET_COLUMNS = 8
THUMB_WIDTH = 180
PLATFORMS = {"Youtube": "youtube", "Facebook": "facebook", "Instagram": "instagram"}

Downloader = Callable[[str, Path, str | None], tuple[dict[str, Any], Path]]
Transcriber = Callable[[Path], tuple[str, list[tuple[float, float, str]]]]

mcp = MCPServer("reel_fetch")

# The site's refusal in plain words, first match wins; the site's own message follows it.
REFUSALS = [
    (r"unsupported url|no suitable extractor", "unsupported URL"),
    (r"private", "the video is private"),
    (
        r"sign in|log ?in|login|cookies|age.restricted|confirm your age|not a bot",
        "the site needs a login: add a cookies file in this package's Setup",
    ),
    (
        r"removed|unavailable|not available|does not exist|deleted|404",
        "the video was removed or is unavailable",
    ),
]


def refusal(message: str) -> str:
    """A refused download's reason in plain words, with the site's message after it."""
    said = re.sub(r"^ERROR:\s*", "", message.strip())
    for pattern, plain in REFUSALS:
        if re.search(pattern, said, re.I):
            return f"Could not download the video: {plain} ({said})"
    return f"Could not download the video: {said}"


def download(url: str, folder: Path, cookies: str | None) -> tuple[dict[str, Any], Path]:
    """yt-dlp's info and the downloaded file, at most 720p."""
    import yt_dlp

    options: dict[str, Any] = {
        "format": "b[height<=720]/bv*[height<=720]+ba/b",
        "merge_output_format": "mp4",
        "outtmpl": str(folder / "video.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "js_runtimes": {"deno": {}, "node": {}},
    }
    if cookies:
        jar = folder / "cookies.txt"
        jar.write_text(cookies)
        options["cookiefile"] = str(jar)
    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(url, download=True)
            path = Path(info["requested_downloads"][0]["filepath"])
    except yt_dlp.utils.DownloadError as e:
        raise ToolError(refusal(str(e))) from None
    return info, path


def transcribe(video: Path) -> tuple[str, list[tuple[float, float, str]]]:
    """The detected language and each segment (start, end, text)."""
    from faster_whisper import WhisperModel

    if not (MODEL / "model.bin").is_file():
        raise ToolError(f"the Whisper model is missing from {MODEL}: reinstall the package")
    # ffmpeg decodes the audio (16 kHz mono float), not PyAV: newer PyAV drops an argument
    # faster-whisper 1.2.1 passes it.
    pcm = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", str(video), "-vn", "-ac", "1", "-ar", "16000",
         "-f", "f32le", "-"],
        capture_output=True,
    )  # fmt: skip
    if pcm.returncode != 0:
        raise ToolError(f"ffmpeg could not read the audio: {pcm.stderr.decode()[-500:]}")
    audio = numpy.frombuffer(pcm.stdout, numpy.float32)
    if not audio.size:
        return "", []  # no sound track
    model = WhisperModel(str(MODEL), device="cpu", compute_type="int8")
    segments, info = model.transcribe(audio, vad_filter=True)
    return info.language, [(s.start, s.end, s.text.strip()) for s in segments]


def cut_frames(video: Path, folder: Path) -> list[tuple[str, float]]:
    """Frames on the 0.5 s grid plus scene changes, as folder/NNN.jpg; each name and time."""
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.glob("*.jpg"):
        old.unlink()
    pick = f"eq(n\\,0)+gt(floor(t/{STEP})\\,floor(prev_t/{STEP}))+gt(scene\\,{SCENE})"
    run = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-nostdin", "-i", str(video),
            "-vf", f"select='{pick}',showinfo,scale={FRAME_WIDTH}:-2",
            "-fps_mode", "vfr", "-q:v", "4", str(folder / "%03d.jpg"),
        ],
        capture_output=True,
        text=True,
    )  # fmt: skip
    if run.returncode != 0:
        raise ToolError(f"ffmpeg could not cut the frames: {run.stderr.strip()[-500:]}")
    times = [float(t) for t in re.findall(r"pts_time:\s*([\d.]+)", run.stderr)]
    names = sorted(p.name for p in folder.glob("*.jpg"))
    return list(zip(names, times, strict=False))


def contact_sheet(folder: Path, frames: list[tuple[str, float]], to: Path) -> None:
    """Every frame as a thumbnail in a grid, each labelled with its file number and time."""
    from PIL import Image, ImageDraw, ImageFont

    thumbs = []
    for name, _ in frames:
        with Image.open(folder / name) as im:
            thumbs.append(
                im.convert("RGB").resize((THUMB_WIDTH, THUMB_WIDTH * im.height // im.width))
            )
    w, h = THUMB_WIDTH, max(t.height for t in thumbs)
    rows = -(-len(thumbs) // SHEET_COLUMNS)
    sheet = Image.new("RGB", (w * min(len(thumbs), SHEET_COLUMNS), h * rows), "black")
    draw = ImageDraw.Draw(sheet)
    font = ImageFont.load_default(size=16)
    for i, (thumb, (name, at)) in enumerate(zip(thumbs, frames, strict=True)):
        x, y = i % SHEET_COLUMNS * w, i // SHEET_COLUMNS * h
        sheet.paste(thumb, (x, y))
        label = f"{Path(name).stem} {at:.1f}s"
        box = draw.textbbox((x + 4, y + 4), label, font=font)
        draw.rectangle((box[0] - 3, box[1] - 3, box[2] + 3, box[3] + 3), fill="black")
        draw.text((x + 4, y + 4), label, fill="white", font=font)
    sheet.save(to)


def clock(seconds: float) -> str:
    m, s = divmod(seconds, 60)
    return f"{int(m):02d}:{s:04.1f}"


def markdown(
    url: str,
    info: dict[str, Any],
    language: str,
    segments: list[tuple[float, float, str]],
    frames: list[tuple[str, float]],
) -> str:
    """The output: YAML frontmatter, then Transcript and Frames."""
    facts = {
        "url": url,
        "platform": PLATFORMS.get(info.get("extractor_key", ""), info.get("extractor_key")),
        "video_id": info.get("id"),
        "title": info.get("title"),
        "uploader": info.get("uploader") or info.get("channel"),
        "duration": info.get("duration"),
        "view_count": info.get("view_count"),
        "like_count": info.get("like_count"),
        "language": language,
    }
    # JSON scalars are YAML scalars, so json.dumps quotes every value safely.
    head = "\n".join(
        f"{k}: {json.dumps(v, ensure_ascii=False)}" for k, v in facts.items() if v is not None
    )
    lines = [f"- [{clock(a)} - {clock(b)}] {text}" for a, b, text in segments] or ["(no speech)"]
    shots = [f"- frames/{name} at {at:.2f}s" for name, at in frames]
    return (
        f"---\n{head}\n---\n\n# {info.get('title') or url}\n\n"
        "## Transcript\n\n" + "\n".join(lines) + "\n\n"
        "## Frames\n\nContact sheet: frames.png\n\n" + "\n".join(shots) + "\n"
    )


def fetch_reel(
    url: str,
    output_path: str,
    cookies: str | None,
    download: Downloader = download,
    transcribe: Transcriber = transcribe,
) -> dict[str, Any]:
    if not url.strip():
        raise ToolError(
            "reel_fetch needs the reel or short's link: an input file with `url` in its"
            " frontmatter (link.md), or params.url"
        )
    if not output_path:
        raise ToolError("the stage needs an `output`, a file name such as reel.md")
    out = Path(output_path)
    with tempfile.TemporaryDirectory() as tmp:
        info, video = download(url.strip(), Path(tmp), cookies or None)
        language, segments = transcribe(video)
        frames = cut_frames(video, out.parent / "frames")
    if frames:
        contact_sheet(out.parent / "frames", frames, out.parent / "frames.png")
    out.write_text(markdown(url.strip(), info, language, segments, frames))
    return {
        "output": output_path,
        "title": info.get("title"),
        "language": language,
        "lines": len(segments),
        "frames": len(frames),
    }


@mcp.tool(
    description="Download a reel or short (YouTube, Facebook, Instagram) from params.url,"
    " transcribe it and cut its frames: writes the output (reel.md) with the video's facts, a"
    " timed transcript and the frames, frames/NNN.jpg and frames.png beside it."
)
def reel_fetch(
    url: str = "",
    idempotency_key: str = "",
    output_path: str = "",
    input_path: str = "",
    input_paths: list[str] | None = None,
    assets_path: str = "",
    frontmatter: dict[str, Any] | None = None,
    input: str = "",
    inputs: list[str] | None = None,
    output: str = "",
) -> dict[str, Any]:
    link = url or url_from(input_path or (input_paths or [""])[0])
    return fetch_reel(link, output_path, os.environ.get(COOKIES_ENV, "").strip() or None)


def url_from(path: str) -> str:
    """The `url` of the input file's YAML frontmatter, the stage's link.md; "" when none."""
    if not path:
        return ""
    try:
        text = Path(path).read_text()
    except OSError as e:
        raise ToolError(f"could not read the input file {path}: {e.strerror}") from None
    head = re.match(r"---\n(.*?)\n---", text, re.S)
    found = re.search(r"^url:[ \t]*(.+?)[ \t]*$", head.group(1) if head else "", re.M)
    return found.group(1).strip("\"'") if found else ""


def fetch_model() -> None:
    """The install step's second half: the Whisper model into models/small, over plain HTTPS
    checked against certifi's roots: on macOS both hf_xet and httpx2's default (truststore) ask
    the system's trust service, which the sandbox refuses (OSStatus -26276)."""
    import certifi

    os.environ["HF_HUB_DISABLE_XET"] = "1"
    os.environ.setdefault("SSL_CERT_FILE", certifi.where())
    from faster_whisper.utils import download_model

    download_model("small", output_dir=str(MODEL))


if __name__ == "__main__":
    if sys.argv[1:] == ["--fetch-model"]:
        fetch_model()
    else:
        mcp.run("stdio")
