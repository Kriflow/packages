# remotion_build

The Remotion build connector: one sandboxed coding session writes a Remotion project for the
run's script, then the remotion_render package's own render, not the agent, turns it into the
stage's video. It is a Connector Package (ADR 0019) and one of Kriflow's default packages, so
workflows call `remotion_build` exactly as before. Everything Kriflow knows of it is
`kriflow-connector.toml`: it requests a Build Session (see Build Sessions in Kriflow's README,
which covers the session, its sandbox, its budget and revisions after a send-back) and has no
server of its own.

What it gives the session, all files beside this one:

- `system.md`, the builder's system prompt: how to work in the seeded project, assets and fonts
  under `public/` because the render has no network, how to keep a 3D scene
  (`@remotion/three`) deterministic, and to look at stills of its composition (below) until
  they are right, never rendering the video itself.
- `brief.md`, the task: build composition `$composition` from the script at `$input`.
- `voice_first.md`, added when one of the stage's inputs is a `timings.json` (below).
- `starter/`, the minimal project a build starts from when it names no `base`: `src/index.ts`
  registering a Root with composition `Main`, and `@remotion/captions` among its dependencies.
- The network the session may reach (`permissions.network`): the npm registry and Google Fonts.

The builder installs with pnpm (npm only if pnpm cannot run), `pnpm import` first so a project's
package-lock.json keeps its versions. Every session shares one store, `<data dir>/pnpm-store`,
with pnpm's global virtual store: a build's node_modules holds links into it, not copies (the
sandbox mounts the build folder and the store apart, so hardlinks could not cross). The render
reads the store (remotion_render's `permissions.folders`). A library's types there cannot see the
project's `@types/react`, so the starter's tsconfig.json maps `react` to it in `paths`. The
builder runs `pnpm exec remotion versions` after installing and pins every package it lists as
wrong to the exact version it names (zod 4.5.4 for Remotion 4.0.538), since a mismatch makes
every Remotion command warn first (Kriflow/kriflow#645).

The render is remotion_render's `remotion_render` tool, called on the build folder with the
composition (`[build_session]` `connector`, `tool` and `arguments`), so a world enables both
(both are defaults). Sharing that code path, rather than a copy of it, keeps one render and one
Chrome Headless Shell (800 MB) for both.

## Stills

The builder cannot render the video, but it sees its own frames while it builds: the session is
offered remotion_render's `stills` (`[build_session] tools = ["stills"]`, allowed as
`mcp__remotion_render__stills`), its server confined to the stage. The builder calls it with the
build folder (its working directory) as `project`, the frames it chooses (the first frame of each
scene, every key word's frame and a spread, up to 24 a call), the composition and the script as
`input_path`, so the frames get a render's input props; a Template's `TEMPLATE.md` may name an
audit prop to pass in `props`. It answers with the frames as images, and past 4 a labelled sheet
of them all; the files land in `<stage>/stills/`, outside `build/`. The builder fixes what it
sees and looks again, and finishes only when every scene has stills it read since its last
change. Stills draw in software and never wait for the GPU (remotion_render's README, Stills).
The video's render after the session also leaves contact sheets beside `video.mp4`
(`video.contact_1.png`, ...), a frame every 2 s.

The session may also run the Remotion CLI itself (`remotion still`). Kriflow (from its issue
638) lets a Build Session read, never write, the install of the package it renders with and
names that folder in its prompt, so the system prompt tells the builder to pass
`--browser-executable=` the Chrome Headless Shell remotion_render's install step put in its
`node_modules/.remotion/`. Without it the CLI tries to download Chrome from remotion.media,
which the session's network refuses.

## A finished export

A build that finishes its own export (a cut levelled and encoded by its own ffmpeg step, say) writes
the file's path in the project to `final.txt` in the build folder, one line (`public/final.mp4`).
remotion_render then delivers that file as the stage's video, byte for byte, and renders nothing, so
the range, bitrate and loudness its finishing step checked are what the stage hands on
(remotion_render's README, A finished export). A revision starts from the last build, `final.txt`
and all, so the render refuses a declared file when an asset of `public/` (narration, timings)
changed after it or code of `src/` changed after `final.txt`: the builder exports again or deletes
`final.txt`. Its report, `work/` files and a composition that plays the export may follow the
export; `final.txt` comes last, and rewriting it declares the export current against `src/`, so a
scene edited after the export needs a new export, not just a new `final.txt`. `final.txt` needs
remotion_render 1.2.0 or later, and the Manifest cannot say so (`[build_session].connector` takes no
version): an older one renders the composition instead. Pin the two together, as `index.toml` moves
them; the system prompt has the builder read the render install's version and leave `final.txt` out
below 1.2.0. Save as Template strips `final.txt` (`[templates].strip`), so no build seeded from a
Template delivers an old export.

## The stage

```yaml
  - connector: video
    calls: remotion_build
    input: script.md            # the script artifact an earlier stage produced
    # or inputs: [script.md, timings.json], the script first, the rest named to the builder
    output: video.mp4           # the default
    params:                     # all optional
      base: shorts              # one of the world's Templates to start from (a name)
      composition: Main         # the default
      brief: Bold captions, 20 seconds, a cold open.
      model: claude-sonnet-5-5  # over the world's worker model (the Cast), else the default
      max_turns: 80             # the default
      minutes: 30               # optional: a time limit in minutes; none by default
```

`base` copies a Template by name from the world's `assets/remotion_templates/` folder (ADR 0028, on the
world's Assets page) instead of the starter, without its `node_modules`; the workflow check
reports one the world does not have. The stage's call records the Template's name and
fingerprint, the run page shows the name, and when the Template has a `TEMPLATE.md` the brief
tells the builder to read it first.

When one of `inputs` is a `timings.json` (the speech package's), the brief turns voice
first, as the spike on branch `spike/voice-first-video` proved: copy the timings and their takes
into `public/`, take the composition's length from the voice timeline, play each line as a trimmed
`<Audio>` in a `<Sequence>` spaced by its pause (scaled for the style, none after a
`joined_next` line), page karaoke captions per line with `createTikTokStyleCaptions` and
`white-space: pre`, and duck a music bed from the world's assets under speech. `voice_first.md`
carries a sample composition doing all of it, which a test type-checks in the starter.

The render executes the agent's code (its `remotion.config.ts`, its `node_modules`), in the
remotion_render package's connector sandbox (ADR 0021, Kriflow's README): no network beyond its
own loopback (fonts and images must be files in `public/`, which the builder is told), nothing of
the data directory readable but that package, the world's Templates and the run's folders, and
nothing writable but the stage's folder. It never installs: a build that left no `node_modules` fails.
Chrome Headless Shell is the one the remotion_render package's install step downloaded beside it
(else one on `PATH`).

Tests drive the builder with the scripted CLI and the render with a fake `npx` inside the real
connector sandbox. One real build, on your subscription and the real Remotion CLI, runs when you opt in:
`KRIFLOW_REAL_BUILD=1 uv run pytest apps/api/tests/test_build_http.py -k real -s` (about a
minute on a Mac, most of it the first pnpm install and the Chrome download).

