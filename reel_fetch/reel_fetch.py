"""The reel_fetch connector: a stdio MCP server whose one tool, `reel_fetch`, takes a reel or short
link (YouTube, Facebook, Instagram, TikTok), downloads the video with yt-dlp, transcribes it with
the speech package's engine (its Whisper, `/v1/align` with no text and language auto, which detects
the language) and cuts its frames with ffmpeg: one
every 0.5 s plus each scene change, as `frames/NNN.jpg` beside the output and a labelled contact
sheet `frames.png`. The video itself is kept beside them as `reel.mp4`. The output (`reel.md`) is
YAML frontmatter (the video's facts) and two sections, Transcript and Frames. The link comes from
the stage's input file (link.md), its frontmatter's `url`, or from params.url, which wins when
given.

It is a Connector Package (ADR 0019): `kriflow-connector.toml` beside it is everything Kriflow
knows of it. Its Setup: `ALIGN_ENDPOINT`, the engine's URL, shared with the eleven package, and an
optional Netscape cookies.txt as `REEL_FETCH_COOKIES`, given to yt-dlp only when set.
"""

import json
import os
import re
import subprocess
import tempfile
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

ALIGN_ENV = "ALIGN_ENDPOINT"
LINE_GAP = 0.6  # seconds of silence between heard words that start a new transcript line
LINE_WORDS = 12  # at most this many words a line
COOKIES_ENV = "REEL_FETCH_COOKIES"
STEP = 0.5  # seconds between grid frames
SCENE = 0.3  # ffmpeg's scene score above which a frame is a scene change
FRAME_WIDTH = 360
SHEET_COLUMNS = 8
THUMB_WIDTH = 180
PLATFORMS = {
    "Youtube": "youtube",
    "Facebook": "facebook",
    "Instagram": "instagram",
    "TikTok": "tiktok",
}
FORMAT = "b[height<=720]/bv*[height<=720]+ba/b"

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

    # TikTok's best file is often H.265, which many browsers cannot play: H.264 first there.
    first = "b[vcodec=h264]/" if "tiktok.com/" in url.lower() else ""
    options: dict[str, Any] = {
        "format": first + FORMAT,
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


def _form(fields: dict[str, str], wav: bytes) -> tuple[bytes, str]:
    """A multipart form of `fields` and `wav` as `file`: (body, content type)."""
    edge = uuid.uuid4().hex
    parts = [
        f'--{edge}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
        for k, v in fields.items()
    ]
    head = f'--{edge}\r\nContent-Disposition: form-data; name="file"; filename="reel.wav"\r\n'
    parts.append(head.encode() + b"Content-Type: audio/wav\r\n\r\n" + wav + b"\r\n")
    return b"".join(parts) + f"--{edge}--\r\n".encode(), f"multipart/form-data; boundary={edge}"


def lines_of(heard: list[dict[str, Any]]) -> list[tuple[float, float, str]]:
    """Heard words as transcript lines (start, end, text): a new line after a pause over
    LINE_GAP seconds or at LINE_WORDS words."""
    out: list[list[dict[str, Any]]] = []
    for w in heard:
        if out and w["start_time"] - out[-1][-1]["end_time"] <= LINE_GAP:
            if len(out[-1]) < LINE_WORDS:
                out[-1].append(w)
                continue
        out.append([w])
    return [
        (ws[0]["start_time"], ws[-1]["end_time"], " ".join(w["word"] for w in ws)) for ws in out
    ]


def transcribe(video: Path) -> tuple[str, list[tuple[float, float, str]]]:
    """The detected language and the timed lines, from the speech engine's Whisper."""
    endpoint = os.environ.get(ALIGN_ENV, "").strip()
    if not endpoint:
        raise ToolError(
            f"no speech engine to transcribe with: set Aligner ({ALIGN_ENV}) on this package's"
            " Setup, a speech engine's URL such as http://chatterbox-gpu:8881"
        )
    wav = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", str(video), "-vn", "-ac", "1", "-ar", "16000",
         "-c:a", "pcm_s16le", "-f", "wav", "-"],
        capture_output=True,
    )  # fmt: skip
    if wav.returncode != 0:
        if b"does not contain any stream" in wav.stderr or b"matches no streams" in wav.stderr:
            return "", []  # no sound track
        raise ToolError(f"ffmpeg could not read the audio: {wav.stderr.decode()[-500:]}")
    body, kind = _form({"text": "", "language": "auto"}, wav.stdout)
    url = f"{endpoint.rstrip('/')}/v1/align"
    req = urllib.request.Request(url, data=body, headers={"Content-Type": kind}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=900) as r:
            answer = json.loads(r.read())
    except urllib.error.HTTPError as e:
        said = e.read()[:300].decode(errors="replace")
        raise ToolError(f"the speech engine at {endpoint} answered {e.code}: {said}") from None
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise ToolError(f"the speech engine at {endpoint} cannot be reached: {e}") from None
    if "language" not in answer or answer.get("heard") is None:
        raise ToolError(
            f"the speech engine at {endpoint} cannot transcribe (one before speech 1.6.0?):"
            " rebuild it from the speech package"
        )
    return answer["language"] or "", lines_of(answer["heard"])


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


def keep_video(video: Path, to: Path) -> None:
    """The downloaded video as an MP4 that starts playing before it is all loaded; its picture and
    sound are copied, not encoded again."""
    run = subprocess.run(
        ["ffmpeg", "-nostdin", "-y", "-v", "error", "-i", str(video), "-map", "0:v:0",
         "-map", "0:a:0?", "-c", "copy", "-movflags", "+faststart", str(to)],
        capture_output=True,
        text=True,
    )  # fmt: skip
    if run.returncode != 0:
        raise ToolError(f"ffmpeg could not keep the video: {run.stderr.strip()[-500:]}")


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
        keep_video(video, out.parent / "reel.mp4")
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
    description="Download a reel or short (YouTube, Facebook, Instagram, TikTok) from params.url,"
    " transcribe it and cut its frames: writes the output (reel.md) with the video's facts, a"
    " timed transcript and the frames; frames/NNN.jpg, frames.png and the video, reel.mp4,"
    " beside it."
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


if __name__ == "__main__":
    mcp.run("stdio")
