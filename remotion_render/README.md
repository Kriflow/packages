# remotion_render

The Remotion render connector: our stdio MCP wrapper over `remotion render` (ADR 0015). It
renders a script artifact through a Remotion project's composition into a video. It is a
Connector Package (ADR 0019) and one of Kriflow's default packages: on startup Kriflow installs
it from its release tag here into `<data dir>/packages/remotion_render/<version>/` and enables it for
every world that has not decided otherwise, so workflows call `remotion_render` exactly as before.
Everything Kriflow knows of it is `kriflow-connector.toml`.

Its install step (ADR 0026) puts beside it its Python (`uv sync`: the MCP SDK and Pillow, which
lays out contact sheets), the Remotion CLI
(`npm ci` from `package-lock.json`) and the Chrome Headless Shell Remotion downloads for it
(`npx remotion browser ensure`), about 800 MB, reaching only npm and Remotion's host for the
browser (Google's storage where Remotion's own build does not fit the machine), its Manifest's
`install_network`. Every render uses that browser, so a render needs nothing of Kriflow's image
but Node and, in Docker, Chrome's shared libraries. When it is missing (an install from a copy
without `node_modules`) a Chrome Headless Shell on `PATH` is used instead, else the render fails
saying to reinstall the package: a render cannot download one.

## Setup

One Setting on the Connectors page, shared or per world:

- **Render concurrency** (`concurrency`, reaching it as `SWARMIFY_RENDER_CONCURRENCY`), empty by
  default: browser tabs rendering at once, as `2` or `50%`. Empty, Remotion picks half the CPUs;
  with no GPU (Docker) a 3D scene (`@remotion/three`) renders in software and that many run out
  of memory, so set 2 there. On a GPU a render always uses one tab and this Setting does not
  apply: tabs sharing the GPU sometimes captured a frame of a new 3D canvas before it was drawn
  (a black or garbled frame at random cuts), and one tab renders cleanly at about 6 frames a
  second, in chunks of 600 frames (The render, below). Upgrading from V1, the start that first installs the package copies a
  `SWARMIFY_RENDER_CONCURRENCY` set in the app's environment (V1's image set 2) into this Setting.

## The stage

```yaml
  - connector: render
    calls: remotion_render
    input: script.md          # the script artifact an earlier stage produced
    output: short.mp4
    params:
      project: shorts           # one of the world's Remotion Templates
      composition: Short        # the composition ID
      # optional: entry (src/index.ts), codec (h264), frames (0-29), props
```

`project` is a Template by name (ADR 0028): a folder of the world's `assets/remotion_templates/`,
the Owned Folder this package shares with `remotion_build`, so a Template one makes the other
renders. Add one on the world's Assets page by uploading a zip (or Save as Template on a finished
build); the core runs `npm ci` in it once, with only npm's registry reachable, and a stage
rendering it while that runs, or after it failed, is refused saying so. The core resolves the
name to the Template's folder and records the Template's name and fingerprint on the stage's
call. A render runs the project's own Remotion CLI, `node_modules/.bin/remotion`, and never
installs (the sandbox gives it no network, and a Template's scripts would run with it): keep the
fonts and images it uses in it, as files, since a render cannot fetch them either.

The workflow check reports a stage without an input, an output, a `project` or a `composition`
(from the Manifest), and a `project` the world has no Template of:
`the Template shorts is not one of this world's Remotion render Templates`.

## The render

The composition gets the script as input props, `{"script": <text>, "scriptPath": <path>, ...props}`
(read them with `getInputProps()`). `remotion_render` answers with a long job and runs the render
in a process of its own, which the stage polls with `remotion_render_status` in the same session,
and which outlives a restart of Kriflow, whose stage then resumes polling it; progress comes from the CLI's `Rendered n/N` and `Encoded n/N` lines and
shows on the timeline. On success the video gets a sidecar, `short.mp4.md`, with frontmatter (type
video, author remotion_render, world, run, stage, created, source script, composition, bytes, and
the template's git commit when the project is a git checkout). On failure the stage fails with
the last 40 lines of CLI output. Aborting the run cancels the render (`remotion_render_status` with
`cancel: true`): SIGTERM to its process, then SIGKILL to its process group, the CLI and its browser
included, once it is gone or after 5 s; the job fails with `the render was cancelled`. Every render serves its bundle on a port the OS just handed out
(`--port`), never Remotion's default 3000, where another server (an open-webui container, say)
would answer and fail the render with `window.getStaticCompositions is not defined`.

On a GPU an h264 or h265 render runs as steps, each a fresh process of the project's CLI, since
one long-lived tab runs out of WebGL contexts (a project mounting a new 3D canvas per shot failed
at frame 1661 with `Error creating WebGL context`):

1. `remotion bundle <entry> --out-dir=.short.mp4.bundle`, once, which every later step renders from.
2. `remotion compositions .short.mp4.bundle --props=...` for the composition's frame count, read
   from its table (the CLI has no JSON output), unless `frames` gives the range.
3. `remotion render .short.mp4.bundle <composition> .short.mp4.parts/<n>.mp4 --frames=a-b
   --separate-audio-to=.short.mp4.parts/<n>.wav` for each 600 frames, one tab each
   (`--concurrency=1`), with the same codec, props and browser. Each chunk writes its own audio,
   silent when the composition has none, so no process walks the whole length (an audio-only
   `--codec=aac` render still renders every frame in the browser).
4. `remotion ffmpeg` joins the parts and the audio with the concat demuxer, the video copied and
   the audio encoded once to AAC at 320k, into `short.mp4`.
5. The hidden bundle and parts are deleted, whether it succeeded or not.

Each chunk's render holds a Slot of the gpu Resource (`KRIFLOW_RESOURCE_GPU`, see Resources
under the connector sandbox in Kriflow's README; `SWARMIFY_GPU_LOCK` from an older Kriflow)
while it runs, so another GPU job never draws on the card at the same time;
while one does, the render waits and its progress says `waiting for the GPU`. Between chunks the
lock is let go, so other jobs take turns with a long render.

Progress counts frames done over the whole range across chunks; a failing step fails the stage
with its name (`remotion render of frames 600-1199 exited with 1`) and the log's last 40 lines,
which hold every step's output. A GPU render therefore always has an audio track. Other codecs,
and every render in software, stay one `remotion render`.

## A finished export

A project that holds `final.txt` (one line: a file's path in the project, `public/final.mp4`) says
it finished its own export: the render copies that file to the stage's output unchanged and runs no
CLI, so a build whose finishing step cut, levelled and encoded the video delivers exactly that file
(remotion_build's README). The sidecar says `finished by its build, <path>, delivered unchanged`,
and contact sheets are made as for a render. A `final.txt` that is a link, symbolic or hard (the
render would read its target with its own rights), or that names a file outside the project, a hard-
linked file, a file that is not there or one of another kind than the output (`.mov` for an `.mp4`
stage) fails the call before anything runs. So does a `src/` or `public/` that is a link, and a
stale export. Freshness counts only what feeds the picture, the project's `src/` and `public/`
(`node_modules/`, the export and its sidecar `<export>.json` aside): an asset of `public/`
(narration, timings) changed after the export, or code of `src/` changed after `final.txt`, which a
revision copies from the last build, means that file is not this build's video. What a finish
session writes after the export, its report, `work/` files and the composition that plays the
export, then `final.txt` last, is no input and never counts (issue 640). So rewriting `final.txt`
declares the export current against `src/`: a scene edited after the export and before `final.txt`
is trusted. Root config (`package.json`, `remotion.config.ts`) and assets `src/` imports from other
root folders are not counted either. The render job checks `final.txt` again right before it copies
the file. An error repeats at most a short first line of `final.txt`. Each of these refusals says
`fixable:`, so Kriflow sends it back to the build's own session once, to export again or fix
`final.txt`, and calls the render again; a second refusal fails the stage (Kriflow/kriflow#651). A
call with `frames` is refused too: the declared file is the whole video, never a range of it.

## Contact sheets

Every successful mp4 render, a render stage's or a Build Session's, leaves contact sheets beside
its video: `short.contact_1.png`, `short.contact_2.png`, ..., a frame every 2 s laid out 6 across
and 5 down (60 s a sheet), each frame 320 px wide under its time (`0:02`). The sidecar names
them. The project's `remotion ffmpeg` decodes the video to small PNGs down a pipe and the
package keeps every 2 s worth of frames, exactly (frame 60, 120, ... at 30 fps); Pillow lays
them out. Remotion's bundled ffmpeg (4.0.538) has no `fps`, `tile`, `drawtext` or `rawvideo`
muxer, only `scale` and a few more, so it cannot make the sheet itself. A 70 s 1080x1920 video
takes about 2 s on a Mac, a 10 min 1920x1080 one about 9 s. The Remotion CLI may write to stdout
before its ffmpeg does (its version check, when a package such as zod is at another version than
Remotion requires, puts blank lines there), so the package skips anything before a PNG's
signature; until 1.3.0 those bytes made the whole pipe unreadable and a render ended with no
sheets and no word of it (Kriflow/kriflow#645).

A sheet that cannot be made never fails the render, but the render says so: its done answer has
`contact_sheets` (their names) and a `message`, `rendered, with 10 contact sheets` or `rendered,
but made no contact sheets: <why>`, the sidecar says `No contact sheets were made: <why>.`, and
the job's log has the whole error. The package owns its sheets, so it is the one to say so: the
core passes the message on as any Connector's, and a stage or gate reading the sidecar sees it.
A new render of the same output removes the old sheets first.

## Stills

`stills` is the tool a Build Session calls to see its own frames while it builds (remotion_build's
`[build_session] tools = ["stills"]`, allowed as `mcp__remotion_render__stills`). It takes:

- `project`: the project folder, a full path (the build folder);
- `frames`: 1 to 24 frame numbers from 0;
- `composition` (`Main`), `entry` (`src/index.ts`);
- `input_path`: the script, optional, and `props`, optional: the input props are a render's,
  `{...props, "script": <text>, "scriptPath": <path>}`, so a Template's audit prop passes here;
- `scale` (0.5) of the composition's size.

It bundles once (`remotion bundle`), then runs `remotion still <bundle> <composition>
--frame=<n> --scale=<scale> --image-format=jpeg` per frame, each on a free port, and answers with
every frame as an image, then, past 4 frames, one sheet of them all (4 across, 320 px each,
labelled `frame <n>`), then a text naming each frame's file in order. The frames go in the
stage's folder, beside the build: `stills/<composition>/<frame>.jpeg`, the sheet at
`stills/<composition>.jpeg`, the CLI's output at `stills/<composition>.log`; the bundle is
deleted. A call has 300 s for all of it; a step past that, or one that fails, answers with an
error carrying the log's last 40 lines.

Stills draw in software with Chrome Headless Shell, never on the GPU, so they never wait for or
hold the gpu Slot a render's chunks take: a builder is never stuck behind another run's long
render, at the cost of a 3D frame drawing about 10x slower, which a few frames afford.

## In Docker

Kriflow's image carries Node and the shared libraries and fonts Chrome needs, not Remotion or
Chrome: this package's install step puts both in `/data/packages`. Renders run in the `sandbox`
service (Kriflow's README, Deployment), which mounts the volume's `worlds/` folder, where each
world's Templates are, so an uploaded Template renders there as natively. Set **Render concurrency** to 2 there, or 1 on a small Docker Desktop VM (above);
no `--gl` flag is passed: the default renders 3D on the Mac and in the image, and `--gl=angle`
crashes in the image.

## A project an agent wrote

A `remotion_build` stage renders the project its coding session wrote, in the stage's `build`
folder, through this package. That render executes the agent's code (its `remotion.config.ts`,
its `node_modules`), and it does so in this package's connector sandbox (ADR 0021): no network
beyond its own loopback, nothing of the data directory readable but this package, the world's
Remotion Templates and the run's folders, nothing writable but its stage's folder and its scratch folder, and no
other package's keys (it has none of its own). A build that left no `node_modules` fails; it never
installs.

## Tests

`test_remotion_render.py` installs the package through the real install path (with the test
suite's `npm` and `npx` that only log), gives it to a world and renders over stdio MCP with a
fake Remotion CLI on `PATH` (`fake_npx.py`), all in the real connector sandbox, where an
agent-written project trying to read the data directory's keys or the world's other assets, write
outside its stage or into a Template and reach the internet is refused each time and each block
logged. The fake CLI also fakes `still`, an ffmpeg probe and the PNG pipe contact sheets read.
One real render (with its contact sheets) and one real `stills` call run when you opt in:
`KRIFLOW_REMOTION_PROJECT=<project> KRIFLOW_REMOTION_COMPOSITION=<id> uv run pytest --no-cov connectors/remotion_render -k real` in a core checkout that `tools/test_packages.sh <core> remotion_render` has filled,
the project copied into a world's Templates (or a build folder) first, with the Chrome Headless
Shell its CLI downloaded beside it (the test install's npm is fake).
