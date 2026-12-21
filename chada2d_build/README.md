# chada2d_build

Builds a Chada Tatwa episode with [chada2d](https://github.com/Kriflow/chada2d) (private), the code-drawn 2D
engine: one sandboxed Build Session writes the episode folder over an approved voice track, checking it with
chada2d's own check, stills and contact sheets, then this package's render builds it, watermarks it, packs the
folder for the PR branch and sends the draft to the Chada app. It is a Connector Package with
`runtime = "bun"`, off until a world enables it. Spec: "Chada Episode Build On Kriflow Spec" in the vault
(Projects/Chada2d/specs), piece 4.

## Install

chada2d is private and Bun cannot send a token for a GitHub dependency, so the engine is bundled before the
install: `bundle.sh` clones chada2d at the release this package pins (`shortcraft-chada2d--v0.2.2`, commit
`5bd41e3`) into `./chada2d` with your own git credentials and records the commit; `package.json` takes it as
`file:./chada2d`, and the install step refuses any other commit. Install from the folder, by path, with no ref (a
ref would clone the repository and drop the bundle):

```sh
# on the box host
git clone --depth 1 --branch chada2d_build-v1.0.1 https://github.com/Kriflow/packages.git /tmp/kp
/tmp/kp/chada2d_build/bundle.sh
docker compose cp /tmp/kp/chada2d_build api:/data/sources/chada2d_build
# then Install a package: /data/sources/chada2d_build (no ref), and enable it in the Chada world
```

The install step (in the connector sandbox) runs `bun install --frozen-lockfile` (chada2d's `@napi-rs/canvas`
and the MCP SDK from npm) and makes `.mix`, a Python with numpy 2.2.6 as chada2d's `mix.py` pins it: a render
has no network, so chada2d's mixer runs through `mixpy` (its `CHADA2D_UV`) instead of `uv run --script`.

The session and the render run this one install of chada2d, so what the session checked is what renders. A new
chada2d release means a new version of this package (`bundle.sh`'s tag and commit, the install's commit), and
the world pinning it.

## The stage

```yaml
  - connector: build
    calls: chada2d_build
    inputs: [script.rpy, breakdown.md, episode.json, build.sh, SOURCE.md, voice.json, timings.json, pr.md]
    # on a send-back, add notes.md (the open notes from the Chada app, below)
    output: posted-phone.mp4      # the default
    params:                       # all optional
      brief: Keep the teeth gag on a held close-up.
      model: claude-opus-5-5
      max_turns: 200              # the default
      minutes: 120                # the session's limit; the render after it has none
      tools: [github]             # lent to the session: gh, for an engine issue
      soundlib: soundlib          # the world's assets folder holding the Chada Soundlib store
      min_free_gb: 22             # the render waits for this much free memory
      draft: true                 # send the draft to the Chada app
```

`timings.json` is `eleven_assemble`'s; the voice track, lines and words beside it are what the session copies
into `voice/` (`voice.md`, the note added to the brief for that input). `notes.md` adds `notes.md` to the brief:
fix exactly those notes, mapped to beats with the last build's `out/cuts.json`.

What the session gets: `system.md` (the rule book `chada-craft.md` from the world's assets, the pinned Skill
Packs `chada2d` (`filling-orders-with-chada2d`: `episode.md`, `critic-checklist.md`) and `shortcraft`, the
check/still/sheet loop, sounds from the world's library with licences, never `build`), `brief.md` and the
starter (a `.gitignore`). Its looks are this package's tools, allowed as `mcp__chada2d_build__*`:

- `check {project}`: `chada2d check`, the episode check and every lint that needs no render.
- `stills {project, seconds}`: `chada2d still`, full frames at voice-clock times as images, with reach warnings.
- `sheet {project, beat?}`: `chada2d sheet`, contact sheets as images.

Each runs chada2d with `CHADA2D_HOME` set to this install's chada2d, `CHADA2D_CONFIG` an empty file of this
package (no host config), `CHADA2D_SOUNDLIB` the world's `<soundlib>/` (when it holds `soundlib.db`),
`CHADA2D_BRAND_TOOL` and `CHADA2D_BADGE` the world's `brand/follow-card.mp4` and `brand/badge.png`, a cache
and TMPDIR in the stage folder, and `CHADA2D_WORKERS` from Setup (8). It links the episode's
`node_modules/chada2d` to the install before Bun starts. The world's assets are read through
`permissions.folders` (the sandbox hides the rest of the data directory); without a readable Soundlib store the
looks say so first, and `chada2d_render` refuses before starting anything.

**Engine changes.** The session never patches the engine. When the episode needs a chada2d change it opens an
issue on Kriflow/chada2d with github's `gh` (lent in `params.tools`) and writes `ENGINE.md` (the issue and the
change); the render then refuses, failing the stage with that text. After the change is released and this
package moved to it, send the stage back.

## The render

`chada2d_render` (a long job, polled with `chada2d_render_status`, `cancel` stops it) runs once the session
ends, detached, under `hold.py`: one Slot of the `chada_render` Resource, so one Chada render at a time on the
install, and it waits for `min_free_gb` of free memory (a render peaks near 21 GB). Then:

1. `chada2d build` (nice 10): segments, mix, finish, the post-render lints; out/ as chada2d writes it. A build
   that stops on the episode itself (`episode check failed:` or `lint failed:`, mostly the lints `check` cannot
   run: reach-warning, arm-cross, elbow-face, identical frames, the mix's) fails as fixable, carrying its FAIL
   lines (beat, frames, character, arm), so the core sends it back to the builder once; any other failure fails
   the stage.
2. The watermark (the rule book, Finish): the clean cuts kept as `*-nowm.mp4`, the badge 64 px at 15%
   drifting over `posted.mp4` and `posted-phone.mp4`, off from the follow card's first frame (the biggest
   brightness jump of the last 5 s). As the episodes' `watermark.sh` did.
3. The stage's output, `posted-phone.mp4`, with `posted.mp4`, `cuts.json`, `sound-sheet.json`, `licences.md`,
   `licences.json` and `reach.txt` beside it, a sidecar `posted-phone.mp4.md` (chada2d's version, the licences),
   and `episode.zip`: the episode folder as the repo keeps it (tools/ready.mjs: everything but `out/`,
   `node_modules/` and `ENGINE.md`, and in `voice/` no audio but the final track), paths relative to the folder,
   for github's `open_pr` to unpack under `episodes/<slug>` on the PR branch.
4. The draft, unless `draft: false`.

Before anything runs, the render refuses (as fixable: the core sends it back to the builder once) a folder that
lacks script.rpy, breakdown.md, SOURCE.md, episode.json, build.sh, shared.mjs, a beat or the voice files
episode.json names: github's `open_pr` with `update: true` makes the PR's folder exactly episode.zip, so a
missing file would be deleted there.

## The draft

The Chada app (chada-stats on the box) takes drafts only with `web.py add` on the host, which Kriflow's sandbox
cannot reach, and its HTTP API takes only notes and statuses from its own page. So the render leaves each draft
in the world's Owned Folder `chada_drafts/<slug>-<made>-box/` (written as a hidden `.part` folder, renamed when
whole): `video.mp4` (the phone cut), `doc.json` (lines named by the world's `brand/speakers.json`, else by `episode.json`'s cast (`say` to `name`), cuts, sounds
with licence flags, the script and breakdown: tools/draft.py's snapshot), `voice.m4a`, and `add.json`
(`where`, `by: box`, `made`, `title`). The app needs a pickup for it (it is not in this package): on the host,
for each finished folder, `docker cp` it out of the api container into `/data/chada-stats/incoming/`, run
`web.py add <where> box <made> <folder>` with the title on stdin, then remove it from the container.

Notes for a send-back live in the world's `episode-notes` list (the app writes them there). A swarm stage with
`tools: [lists]` before this one can write them to `notes.md`, open notes of the episode with their time,
draft and pinned line or cut, as `web.py notes` prints them.

## Tests

`test_chada2d_build.py` checks the Manifest, the install's pin, the brief and its notes and the system prompt,
and runs `server.test.ts` with Bun: the render job end to end against a fake chada2d (build, watermark,
episode.zip, the draft), a failing build, the engine stop, the looks' environment and the helpers. Run them as
the repository's README says (Tests), after `bundle.sh` and `bun install` here.

Proved by hand on the Mac, 2026-12-20: nepali-katha `episodes/tabij` from its committed sources through
`check`, `stills` and `chada2d_render`, against the Mac's `./build.sh` output: the same length (23.4 s,
1080x1920, 30 fps), the same `cuts.json` and sound levels, the card found at 20.2 s, 18 files in episode.zip
(the 18 git tracks for the episode).
