# reel_fetch

Fetches a reel or short (YouTube, Facebook, Instagram, TikTok) for a later stage to read: it downloads the
video with [yt-dlp](https://github.com/yt-dlp/yt-dlp), transcribes it with the
[speech](../speech) package's engine (its multilingual Whisper, shared with
[eleven](../eleven)) and cuts its frames with ffmpeg. It is a Connector Package, off until a world
enables it, and not on the Default List.

## The stage

```yaml
- connector: fetch
  calls: reel_fetch
  input: link.md      # its frontmatter's `url` is the link
  output: reel.md
```

The link comes from the input file's YAML frontmatter, `url: "https://..."`, or from
`params.url`, which wins when given. It writes, in the stage's folder:

- `reel.md`: YAML frontmatter (`url`, `platform`, `video_id`, `title`, `uploader`, `duration`,
  `view_count` and `like_count` when the site gives them, `language`), then `## Transcript`, timed
  lines (`- [00:05.0 - 00:07.0] ...`, or `(no speech)`), and `## Frames`, each
  frame's file and time.
- `frames/NNN.jpg`: a frame every 0.5 s plus each scene change, 360 px wide.
- `frames.png`: every frame as a thumbnail on one contact sheet, each labelled with its number
  and time.
- `reel.mp4`: the video.

The transcript comes from the engine's `POST /v1/align` with the reel's audio (16 kHz mono WAV),
`text` empty and `language` `auto` (speech 1.6.0 or later): Whisper detects the language, which
goes in the frontmatter, and its heard words become lines, a new one after a pause over 0.6 s or
at 12 words. A video with no sound track asks nothing and says `(no speech)`.

The video downloads at most 720p and is kept as `reel.mp4` beside the output, its picture and
sound as the site gave them. From TikTok it takes the H.264 file when there is one (often 576 px
wide), since the sharper H.265 one does not play in every browser. A 25 s YouTube Short
takes about 22 s on a Mac (download, the engine's Whisper and frames), so the call answers when
done rather than as a long job.

A refused download fails the stage with the reason in plain words, then the site's own message:
the site needs a login (add a cookies file, below), the video is private, removed or
unavailable, or the URL is unsupported.

## Setup

**Aligner** (`align_endpoint`, reaching the connector as `ALIGN_ENDPOINT`), shared, the same
Setting as eleven's: a speech engine's URL, `http://chatterbox-gpu:8881` in Docker beside the speech
compose file, or `http://localhost:8881` natively. The engine must be speech 1.6.0 or later
(rebuilt after upgrading); an older one is named in the error. The Connectors page shows whether
it answers `/health`.

One optional Credential, **Cookies file** (`cookies`, reaching the connector as
`REEL_FETCH_COOKIES`): a Netscape `cookies.txt` of a browser signed in to the site, pasted whole.
yt-dlp gets it only when it is set. Leave it empty until a site refuses without a login
(Instagram and Facebook do so at times); export it with a browser extension such as "Get
cookies.txt LOCALLY".

## What it needs

- **ffmpeg** on the sandbox's PATH (Kriflow's image has it): it cuts the frames and decodes the
  audio for Whisper.
- **Install step**: `uv sync` (yt-dlp, Pillow, the MCP SDK); no model, the engine has it.
- **Network at run time**: the video sites and their CDNs only, `youtube.com`, `*.youtube.com`,
  `youtu.be`, `*.googlevideo.com`, `facebook.com`, `*.facebook.com`, `fb.watch`, `*.fbcdn.net`,
  `instagram.com`, `*.instagram.com`, `*.cdninstagram.com`, `tiktok.com` and `*.tiktok.com` (its
  pages, short links and video files), and the Aligner's URL (a Service).

## Tests

`test_reel_fetch.py` runs with a fake downloader (an ffmpeg test video), a fake transcriber and
a fake engine (a local HTTP server), so nothing reaches the network: the output's format, the
frames, the link from the input file, the cookies reaching yt-dlp only when set, each refusal's
message, the engine's form and the lines made of its words. The real download and transcription
are a smoke run, by hand, with an engine running:

```sh
uv sync
ALIGN_ENDPOINT=http://localhost:8881 .venv/bin/python -c "import reel_fetch as r; print(r.fetch_reel('https://www.youtube.com/shorts/<id>', '/tmp/reel/reel.md', None))"
```
