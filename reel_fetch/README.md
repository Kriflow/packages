# reel_fetch

Fetches a reel or short (YouTube, Facebook, Instagram) for a later stage to read: it downloads the
video with [yt-dlp](https://github.com/yt-dlp/yt-dlp), transcribes it with
[faster-whisper](https://github.com/SYSTRAN/faster-whisper) (model `small`, on the CPU, int8, the
language detected) and cuts its frames with ffmpeg. It is a Connector Package, off until a world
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
  `view_count` and `like_count` when the site gives them, `language`), then `## Transcript`, one
  timed line per Whisper segment (`- [00:05.0 - 00:07.0] ...`, or `(no speech)`), and `## Frames`,
  each frame's file and time.
- `frames/NNN.jpg`: a frame every 0.5 s plus each scene change, 360 px wide.
- `frames.png`: every frame as a thumbnail on one contact sheet, each labelled with its number
  and time.

The video downloads at most 720p into a temporary folder and is not kept. A 25 s YouTube Short
takes about 15 s on a Mac (download, Whisper and frames), so the call answers when done rather
than as a long job.

A refused download fails the stage with the reason in plain words, then the site's own message:
the site needs a login (add a cookies file, below), the video is private, removed or
unavailable, or the URL is unsupported.

## Setup

One optional Credential, **Cookies file** (`cookies`, reaching the connector as
`REEL_FETCH_COOKIES`): a Netscape `cookies.txt` of a browser signed in to the site, pasted whole.
yt-dlp gets it only when it is set. Leave it empty until a site refuses without a login
(Instagram and Facebook do so at times); export it with a browser extension such as "Get
cookies.txt LOCALLY".

## What it needs

- **ffmpeg** on the sandbox's PATH (Kriflow's image has it): it cuts the frames and decodes the
  audio for Whisper.
- **Install step**: `uv sync`, then `reel_fetch.py --fetch-model` fetches the Whisper model
  (about 480 MB) into `models/small` of the version's folder, so a run downloads no model. It
  reaches PyPI and Hugging Face (`huggingface.co`, and `*.hf.co`, where its files are served).
- **Network at run time**: the video sites and their CDNs only, `youtube.com`, `*.youtube.com`,
  `youtu.be`, `*.googlevideo.com`, `facebook.com`, `*.facebook.com`, `fb.watch`, `*.fbcdn.net`,
  `instagram.com`, `*.instagram.com` and `*.cdninstagram.com`.

## Tests

`test_reel_fetch.py` runs with a fake downloader (an ffmpeg test video) and a fake transcriber,
so nothing reaches the network or loads a model: the output's format, the frames, the link from
the input file, the cookies reaching yt-dlp only when set, and each refusal's message. The real
download and Whisper are a smoke run, by hand:

```sh
uv sync && .venv/bin/python reel_fetch.py --fetch-model
.venv/bin/python -c "import reel_fetch as r; print(r.fetch_reel('https://www.youtube.com/shorts/<id>', '/tmp/reel/reel.md', None))"
```
