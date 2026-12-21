# speech

The speech connector: it voices a script, one take per scene, and writes the word timings and cut
points a voice-first video is edited on. It is a Connector Package (ADR 0019) and one of
Kriflow's default packages: on startup Kriflow installs it from its release tag in this repository into
`<data dir>/packages/speech/<version>/`, where its install step (`uv sync`) puts httpx and the MCP
SDK beside it (ADR 0026), and enables it for every world that has not decided otherwise, new worlds
included, so workflows call `speech` exactly as before. Everything Kriflow knows of it is
`kriflow-connector.toml`.

## Setup

One Setting, **Speech engines** (`speech_endpoints`, reaching the connector as
`SPEECH_ENDPOINTS`): the engines' URLs, comma separated, in the order to try them. It defaults to
`http://localhost:8881,http://localhost:8880`, the engines started natively; set it on the
Connectors page, shared by every world or per world.

A second Setting, **Engines on the GPU** (`gpu_engines`, `SPEECH_GPU_ENGINES`), names which of
them run on this host's GPU; it defaults to Chatterbox's URLs (`http://localhost:8881`,
`http://chatterbox:8881`, `http://chatterbox-gpu:8881`). The package declares the `gpu`
Resource (Kriflow ADR 0030) and holds one of its Slots around all of a stage's requests to such
an engine, so a voice and a Blender or Remotion render never fight over the card's memory: while a
render holds it, the stage waits, `Waiting for the GPU` in the package's stderr, and the run page
names who holds it. Before letting the Slot go it asks the engine to drop its models (`POST
/unload`, Chatterbox from speech 1.3.11; rebuild the engine after upgrading), so the render that
takes it next gets the whole card. An engine off the list (Kokoro, a remote one) never waits.

Upgrading from V1, where it was an environment variable of the app: the start that first installs
the package copies a `SPEECH_ENDPOINTS` set in the app's environment into this shared Setting, so
a Docker deployment whose `.env` set it keeps its engines. After that the Setting is what counts.

The Manifest declares the engines as a Service (`[[services]]`, `engines`, its URLs from the
Setting), so the Connectors page shows whether each answers `GET /health`. Kriflow never starts
or stops them (ADR 0026): you run them, as below.

## Running the engines beside Kriflow

`compose.yaml` here holds the engines: Kokoro always, Chatterbox on the CPU under the
`chatterbox` profile, Chatterbox on an NVIDIA GPU under `chatterbox-gpu`. Start Kriflow first
(its compose file names its network `swarmify`, which this one joins), then from the repository
root:

```sh
docker compose -f speech/compose.yaml up -d                            # Kokoro
docker compose -f speech/compose.yaml --profile chatterbox-gpu up -d --build
```

From the api container the engines are then `http://kokoro:8880`, `http://chatterbox:8881` or
`http://chatterbox-gpu:8881`; set the Speech engines Setting to those, the first choice first, as
`http://chatterbox-gpu:8881,http://kokoro:8880`. Each also listens on `127.0.0.1` of the host
(8880, 8881) for a native Kriflow and for seeding voices; they have no sign-in, so never bind
them wider. The models volume is `swarmify_speech-models`, the one V1's compose file made, so an
upgrade keeps the models it downloaded. Updating: `git pull`, then the same command with
`--build`.

Upgrading from V1, where `kokoro` and the `chatterbox` profiles were in Kriflow's own compose
file: run `docker compose up -d --build --remove-orphans` there once, which stops V1's engines
(their ports would clash), then start them from this compose file as above. A `SPEECH_ENDPOINTS`
in Kriflow's `.env` (as `http://chatterbox-gpu:8881,http://kokoro:8880`) is carried into the
Setting on that first start and keeps working, since the engines keep their service names on the
shared network.

## Speech engines

Narration comes from text to speech engines that run as their own services, never inside the core
(ADR 0019). Each speaks OpenAI's `POST /v1/audio/speech` and answers `GET /health`, listing in
`tags` the delivery tags it understands written `[tag]` in the input (Chatterbox Turbo:
`whispering`, `happy`, `angry`, `sarcastic`, `surprised`, `fear`, `crying`, `dramatic`,
`narration`, `advertisement`, `laugh`, `chuckle`, `sigh`, `gasp`, `groan`, `cough`, `sniff`,
`shush`, `clear throat`; Kokoro none). The speech
connector tries them in the order its Speech engines Setting (`SPEECH_ENDPOINTS`) lists.

| Engine | Port | License | Start it |
|---|---|---|---|
| Chatterbox Turbo (Resemble AI), the first choice: natural takes | 8881 | MIT; every take carries Resemble's PerTh watermark, inaudible | natively, below, or a compose profile |
| Kokoro-FastAPI, the fallback: fast on a CPU, plainer voice | 8880 | Apache 2.0 | `docker compose -f speech/compose.yaml up -d kokoro` |

- `chatterbox/` is its own uv project: PyTorch, `chatterbox-tts`, `faster-whisper` and
  `setuptools<81` (the watermarker needs `pkg_resources`). Natively, from the repository root:
  `cd speech/chatterbox && uv sync --frozen && PYTORCH_ENABLE_MPS_FALLBACK=1 uv run
  --frozen uvicorn server:app --port 8881`. The first start downloads the models from Hugging
  Face, later starts load them in about 30 seconds, once. On a Mac it runs on the GPU (MPS), so run
  it natively there, not in Docker; elsewhere it runs on the CPU.
- Besides speech it serves `POST /v1/align`: form fields `file` (a take) and `text` (what it says)
  give `{"timestamps": [{"word", "start_time", "end_time"}]}` in seconds, the shape Kokoro-FastAPI's
  `/dev/captioned_speech` returns with its speech. faster-whisper hears the words
  and they are matched back to the text, so the text's spelling wins; words it missed or merged
  share the gap between their heard neighbours. Since speech 1.3.5 it also answers `heard`, the
  words faster-whisper heard in the same shape, which the connector checks every take against
  (rebuild the engine after upgrading: `docker compose -f speech/compose.yaml --profile
  chatterbox-gpu up -d --build`). Since speech 1.5.0 the model is the multilingual `medium`
  (`WHISPER_MODEL`; it was `small.en`), on an NVIDIA GPU when there is one and a clip of silence
  goes through it there (int8_float16, about 1 GB of GPU memory), else on the CPU
  (`WHISPER_DEVICE` `cpu` or `cuda` forces one), and `/v1/align` takes two optional fields:
  `language`, a Whisper code as `ne` (default `en`, as before), and `forced`, `true` to time the
  text itself by forced alignment instead of matching what was heard (a clip under 30 s), each
  timestamp then carrying `probability` and `heard` null. The [eleven](../eleven) package times
  its words this way (its Aligner Setting), so both share one Whisper. Since speech 1.6.0
  `language` may be `auto` (Whisper detects it), every answer says the `language`, and an empty
  `text` without `forced` transcribes: `timestamps` [] and `heard`, what the
  [reel_fetch](../reel_fetch) package writes as its transcript (rebuild the engine after
  upgrading: `docker compose -f speech/compose.yaml --profile chatterbox-gpu up -d --build`). Speech takes an optional `seed` for repeatable
  takes; it returns 16-bit WAV only, and Turbo speaks its built-in voice whatever `voice` says,
  unless the request is a multipart form (the same fields) with a `reference` file: then it
  clones that clip (5 to 10 s of speech; a shorter one is a 400), conditioning Turbo once per
  clip and caching it, and `/health` says `"clips": true`. `model` `chatterbox` speaks with the
  full `ChatterboxTTS` instead, loaded on first use and conditioned per clip on its own, and
  takes `exaggeration`, `cfg_weight` and `temperature` (Voices, `options`); `/health` lists both
  in `models`. `test_speech_server.py` checks this with fake models. Since speech 1.5.1 the first word starts where the sound
  does, not at 0 through the take's leading silence (Whisper's habit, forced or heard), and a
  word after a pause where the sound resumes, within 0.25 s of Whisper's time: the onset snaps
  eleven makes, measured the same way (10 ms RMS frames), so every caller gets them.
- On a host without an Apple GPU, Compose runs Chatterbox too: `docker compose -f
  speech/compose.yaml --profile chatterbox up -d --build`, with the Speech engines
  Setting `http://chatterbox:8881,http://kokoro:8880`. Its models stay in the
  `swarmify_speech-models` volume. It needs about 7 GB of memory on the CPU
  (its peak while loading), more than Docker Desktop's default leaves beside other containers. Both engines bind to `127.0.0.1` only:
  they have no sign-in.
- On a host with an NVIDIA GPU (a driver for CUDA 12.4 or newer and the NVIDIA Container Toolkit),
  use `docker compose -f speech/compose.yaml --profile chatterbox-gpu up -d --build`
  instead, with the Setting `http://chatterbox-gpu:8881,http://kokoro:8880`. It builds with PyTorch's CUDA
  wheels and `/health` says `"device": "cuda"`; on the CPU Chatterbox runs at about 11x real
  time. Natively on Linux, `uv sync --extra cpu` or `--extra cu124` picks the wheels.
- `tools/test_packages.sh <core checkout> speech --no-cov` includes a smoke test (`test_engines_smoke.py`) that
  speaks a sentence on every engine in `SPEECH_ENDPOINTS` (the environment variable, default the
  two native ports) and aligns it where the engine can, and on an engine advertising
  `whispering` checks a whispered take differs from the plain one and aligns to the same words;
  it skips each engine that is not up.

## The speech connector

`speech` is a stage connector, a plain MCP server (`speech.py`, started as `.venv/bin/python
speech.py` in its installed folder). Everything Kriflow knows about it (name, kind, stage types,
its Setup, a JSON schema of its params, inputs, outputs, the `script` type, its Service) is
`kriflow-connector.toml`; the core never names `speech`.

```yaml
- swarm: script
  goal: Write the voice-over.
  done_when: A script of short scenes.
  output_type: script         # the type speech declares for its input; the check needs it
  produces: [script.md]
- connector: voice
  calls: speech
  input: script.md
  output: timings.json
  params: {seed: 7}           # optional: voice (wins over the script's), engines, seed
- connector: video
  calls: remotion_build
  inputs: [script.md, timings.json]
```

- Its input is the declared type `script` (`[types.script]` in the Manifest, the JSON Schema of
  the block below),
  so the swarm stage writing `script.md` declares `output_type: script` and its judge writes the
  block. A hand-written script, prose included, still works where no swarm stage produces it.
- The script is a fenced JSON block, `{"scenes": [{"id", "lines": [{"text", "pause_after"}]}]}`
  (`pause_after` in seconds, default 0.3; ids are letters, digits, `_` or `-`), else each
  paragraph is a scene and each sentence a line. Frontmatter and `#` headings are skipped. A
  line that is not an object with a `text` string is refused with the scene, the line and the
  shape expected.
- Directions in a line's text, screenplay style, in round or square brackets:
  - `(pause)` and `(beat)` are 0.5 s of silence, `(long pause)` 1.2 s, `(pause 1.5s)` as said.
    At the end of a line they add to its `pause_after`; mid-line they split it in two lines
    with that gap.
  - A delivery direction becomes a tag: `[whispering]` or (whispers), `[laugh]` (laughs),
    `[chuckle]`, `[sigh]`, `[gasp]` and so on as the tag's name or its verb; `[happy]`
    (excited, cheerful, happily), `[dramatic]` (dramatically), `[crying]` (sadly), `[angry]`
    (angrily), `[sarcastic]` (sarcastically), `[surprised]`, `[fear]` (scared, fearfully),
    `[clear throat]`, `[cough]`, `[groan]`, `[sniff]`, `[shush]`, `[narration]`,
    `[advertisement]` (`TAGS` in the connector). An engine hears a tag only when its `/health`
    lists it; for the others it is taken out, so no engine reads a direction aloud.
  - Anything else in brackets is spoken without them and listed in the line's `unrecognized`.
  - Words for alignment and captions never hold a tag or a pause.
- One take per scene, voiced line by line: Chatterbox stops generating at about 33 s, so a whole
  scene sent at once lost its ending (Kriflow/packages#9). A line over 50 words (about 20 s) is
  voiced in parts split at sentences, then clauses. Each part is trimmed to its sound (0.05 s
  before, 0.15 s after); the parts of a line are joined with 0.2 s of silence between them, and
  the lines with their `pause_after`.
- Every part is heard back by Whisper: the engine's own `/v1/align`, or for an engine without
  one (Kokoro) the first engine of the list that has it. The check is there to catch a take cut
  short, so the words are compared loosely: without case or punctuation, a number in digits or
  in words alike ("a hundred and five" is "105", "nineteen ninety-nine" is "1999",
  "twenty-first" is "21st", "fifth" is "5th"), letters spelled apart as one word ("G P S" is "GPS"), digits read one by one with "oh" for zero as one number ("four oh two" is "402"), words that differ only in
  spaces alike ("load balancer", "loadbalancer"), and a word Whisper heard as one alike, as
  "sync" for "sink", counts; a word it heard nothing for, or something unlike, is missing. A part
  is said whole when at least 95% of its words were heard, two of its last three among them, the
  last ending within 1.5 s of its sound, which does not end mid-sound. A part not said whole is
  voiced again with the next seed (a random one without `seed`), up to 4 tries, and the best
  kept. Only a cut-off fails the stage, naming the scene, line and words missing: the part's end
  unheard (that tail and end rule, or its sound ending mid-sound) or under 70% of its words
  heard from the first one Whisper heard on (Whisper can drop a short clip's first words). A part between 70% and 95% with its end heard is kept, and a warning names the scene,
  line, coverage and words missing (since speech 1.3.7; before, it failed the stage). With no engine to hear them (Kokoro
  alone, or a Chatterbox engine from before 1.3.5) the takes are kept as before and `warnings`
  says they were not checked, rather than pass them quietly.
- The engines are tried in the order of `SPEECH_ENDPOINTS` (or of
  `params.engines`, which may only reorder or narrow that list, since the script is sent there);
  when one fails, the whole run is redone on the next, so one video never mixes two voices.
  `seed` goes to the engine; the voice is resolved per engine (Voices, below).
- `params.speed` (0.5 to 2, default 1) paces the speech: each line is played that many times as
  fast at the same pitch (ffmpeg's `atempo`, the ffmpeg imageio-ffmpeg installs beside the
  package), its word times and cut points scaled with it, the pauses between lines unchanged.
  Chatterbox Turbo has no pace of its own, so it is done in the connector for every engine;
  `timings.json` records it. A take at about 165 words a minute lands near 153 at `0.92`. Since
  speech 1.4.0; an effect keeps its own `effect.speed`.
- Word times come with the speech when the engine serves Kokoro-FastAPI's
  `/dev/captioned_speech`, else from its `/v1/align`. Either way they are matched back to the
  script, whose spelling wins; words the engine missed or merged share the gap between their
  neighbours.
- It writes the takes to `narration/<scene id>.wav` beside `timings.json`, which holds `engine`,
  `voice` (the voice that spoke: a catalog name, an engine's own voice, or null for the engine's
  default), `chosen` (the voice asked for), `seed`, `warnings` (catalog entries it ignored, and
  a script voice no longer in the catalog) and per take its `file`, `duration` (seconds) and `lines`: each line's `text`,
  `pause_after`, `directions` (its tags, as `["whispering"]`), `unrecognized`, `words` in
  Remotion's `Caption` shape (`text` with the space before it,
  `startMs` and `endMs` from the take's start, `timestampMs` and `confidence` null), and
  `cut_in` and `cut_out` (seconds into the take): the line's own sound, 0.05 s before its first
  sound and 0.15 s after its last, so the take's silence between two lines (their `pause_after`)
  falls outside both and a build adds the pause itself. A line whose cut or the next line's is
  not silence after all (the 10 ms inside it louder than about -34 dBFS) has `joined_next:
  true`, and the call's `joined` and `message` name it: cut there and the word edge shows, so
  keep the two lines together or voice them again. Each take's `check` holds `coverage` (the
  share of its words Whisper heard, null when nothing could hear them), `retries` and its
  `warnings` (parts said whole only on a later try, parts kept short of 95% heard, a part ending
  mid-sound, takes not checked),
  which also join the file's `warnings`.
- The workflow check wants an input and an output and refuses params outside the Manifest's.
- The run page's speech panel shows the voice that spoke, the one chosen when the engine could
  not speak it, and the warnings.
- Measured on an M3 Max with both engines warm, the spike's four scenes (11 lines): Kokoro 6.6 s
  for 17.7 s of speech, Chatterbox Turbo 33 s for 20.6 s, which flagged "sleep all winter
  long." running into "Good night" as the spike heard it.

## Vocal effects

With `params.effect` the speech connector voices a short non-word utterance instead of a script
("Uhhhhhhh", a moan, a groan) and processes each take as declared, so a meme-style sound comes
from a voice the world may use rather than a downloaded clip.

```yaml
- connector: uhh
  calls: speech
  input: need.md               # its text is the utterance, unless effect.text names one
  output: uhh.json
  params:
    voice: narrator
    effect: {text: Uhhhhhhh, pitch: -3, room: 0.3, cut: 2.5, min_length: 1, takes: 3, seed: 7}
```

- `pitch` is semitones (-12 to 12). `speed` is the playback rate (0.5 to 2); when not given it
  follows the pitch as tape does, 2^(pitch/12), so `pitch: -3` alone is about 19% slower. Given
  apart from pitch, the take is time-stretched (WSOLA) before it is resampled.
- `room` (0 to 1) adds a small room's two echoes, at 45 and 80 ms. `cut` (0.1 to 10 s) ends the
  clip hard on a 20 ms fade. The silence the engine leaves around the utterance is trimmed first.
- An engine's take of a short utterance varies a lot in length from seed to seed (Chatterbox
  gave 0.1 to 1.9 s for one "Uhhhhhhh"). `min_length` (seconds) voices a take shorter than it
  again with the next seed, up to 4 tries, keeps the longest and records its seed; one still
  short is named in `warnings`.
- `takes` is a count (1 to 8), each with the next seed, or a list of each take's own settings
  over the effect's (`text`, `seed`, `pitch`, `speed`, `room`, `cut`, `min_length`). A take
  without a seed gets a random one, recorded, so every take can be made again.
- The voice is resolved per engine as for a script (Voices, below), with the voice's options;
  the engines are tried in order, and one that fails has the whole effect redone on the next.
  No alignment is asked for.
- The input may be a script (a stage typed `output_type: script` writes one, which is what the
  connector's `script` input type asks of a swarm stage): its lines, joined, are the utterance,
  with pause directions taken out. A script whose lines are only `(pause)` voices no take and
  asks no engine, so a workflow that needs an effect only some of the time pays nothing when it
  does not: the output then lists no takes.
- The output, `uhh.json` here, holds `engine`, `voice`, `chosen`, `options`, `warnings` and per
  take its `file`, `duration` and `settings`; the takes are beside it as `uhh-1.wav`, `uhh-2.wav`
  and so on, replacing a rerun's. Settings out of range or of the wrong kind are refused before
  any engine is asked, naming the setting and the take.

## Voices

A voice is chosen per piece of content, and only the speech connector knows what a voice is. A
world's voices are `assets/voices/`, the folder its Manifest declares as its Owned Folder
(`[[owned_folders]]`): each clip there is a voice, and `voices.json`, a list of entries, describes
them:

```json
[
  {"name": "narrator", "description": "Warm and calm, for bedtime facts",
   "tags": ["warm", "calm"], "engine": "chatterbox", "clip": "narrator.wav",
   "consent": "My own recording, 2026-10-29."},
  {"name": "af_heart", "description": "Warm, friendly American woman",
   "tags": ["warm", "friendly"], "engine": "chatterbox", "clip": "af_heart.wav",
   "preset": "af_heart", "consent": "synthetic: Kokoro preset af_heart, Apache 2.0"}
]
```

- `name` is letters, digits, `_` or `-`; `description` and `tags` tell the judge what it fits;
  `engine` is the engine it was made for. `clip` is a reference recording in the same folder
  (Chatterbox clones from 5 to 10 s of clear speech) and `preset` an engine's own voice name
  (Kokoro's `af_heart`); an entry needs one of them, and may have both.
- `options`, optional, picks the Chatterbox model and its delivery for a voice spoken from its
  clip: `{"model": "chatterbox", "exaggeration": 1.6, "cfg_weight": 0.2, "temperature": 1.05}`.
  `model` is `chatterbox-turbo` (the default) or `chatterbox`, the full `ChatterboxTTS`, which
  the Chatterbox service loads the first time a voice asks for it. `exaggeration` is 0.25 to 2.0,
  `cfg_weight` above 0 and up to 1, and `temperature` 0.05 to 2.0; Turbo takes only
  `temperature`. `cfg_weight` 0 is refused because it crashes chatterbox-tts 0.1.7 ("Sizes of
  tensors must match" in `t3.inference`). The options go in the speech request with the clip, to
  an engine whose `/health` says `"clips": true`, and `timings.json` records them; an engine
  speaking the voice's preset (Kokoro) gets none. A voice whose options pick `chatterbox` may
  clone from a clip of 5 to 40 s of 16-bit WAV (its speaker embedding uses the whole clip).
  Options of the wrong kind or out of range leave the voice out with a warning.
- `consent` is required: a short statement of the right to use the voice (your own recording, or
  a license that allows synthesis). An entry without it, or with a name used twice or a field of
  the wrong kind, is ignored, and a warning names it in the speech stage's `timings.json`, its
  call's message and the run page. An entry whose clip is no longer in the folder (deleted on
  the Assets page) is dropped without a warning.
- Every other `<name>.wav` in the folder, as the Assets page uploads them, is a voice of that
  name (letters, digits, `_` or `-`), described only as "the voice in <name>.wav", for
  Chatterbox, its consent the confirm the upload asked for. One that is not 5 to 10 s of 16-bit
  WAV, or whose name an entry already has, is left out with a warning.
- With a catalog, the connector answers its `script` type for the world with an optional
  top-level `voice` whose enum is the catalog's names, described by each one's description and
  tags (`speech_types`), so the judge of the stage writing the script picks one that fits. It is
  a typed field, so it shows on the script's approval gate and in the script's frontmatter. The
  planner is told the world's voices.
- Selection order: the speech stage's `params.voice` wins (a catalog name, else an engine's own
  voice, spoken only by an engine that lists it in `GET /v1/audio/voices`, as Kokoro-FastAPI
  does; Chatterbox lists none, so it is passed over, never speaking its default instead, since
  speech 1.4.1), then the script's `voice`, then the engine's default. A script voice no
  longer in the catalog speaks the default, with a warning.
- Per engine: an engine whose `/health` says `"clips": true` (the Chatterbox service) gets the
  clip as an upload; an engine that lists the preset in `GET /v1/audio/voices` (Kokoro-FastAPI)
  gets the preset. An engine that cannot speak the chosen voice is passed over: the run falls
  back only to an engine that speaks that same voice (a starter voice, with its clip and its
  preset, does on both), else fails naming the voice; no other voice ever speaks in its place
  (since speech 1.3.12; before, the catalog entry sharing the most tags, else the engine's
  default, spoke). `timings.json` records which voice spoke.
- Out of GPU memory: a Chatterbox take that runs out answers 503 "out of GPU memory" (rebuild the
  engine after upgrading; an older one answers a plain 500). The connector unloads the engine's
  models (`POST /unload`) and asks again in the same voice after 5, 15 and 45 s; out of memory
  once more, the stage fails saying so and naming the voice, never falling back to another
  engine, so the run can be retried as it is (since speech 1.3.12).
- Starter voices without recording anyone: `uv run --project speech python
  speech/voices.py <world id> [presets...]` (in Docker, `docker compose exec api sh -c
  'cd /data/packages/speech/<version> && .venv/bin/python voices.py <world id>'`) has Kokoro
  (`KOKORO_URL`, default `http://localhost:8880`; started from this folder's compose file when it
  is not up, or it says so when Docker is unavailable) speak one neutral 9 s
  sentence in each preset, by default eight varied ones (`af_heart` and `am_michael` warm,
  `af_bella` and `am_puck` bright, `am_onyx` and `am_fenrir` deep, `bf_emma` British, `bm_fable`
  a calm narrator), each checked against the engine's voices. It saves each take as
  `<preset>.wav` in the world's `assets/voices/` and writes its entry, clip and preset both, so
  Chatterbox clones the clip and Kokoro speaks the preset itself and a fallback keeps the voice,
  with consent `synthetic: Kokoro preset <name>, Apache 2.0`. Entries of other names stay. It
  reads `KRIFLOW_DATA_DIR` like the app.
- On the world's Assets page the folder is the Voices group (Kriflow's README, Owned Folders on
  the Assets page): every file a card you can play, rename and delete, and "Add to Voices"
  uploads or records a clip, saved as `<name>.wav`, after you confirm it is your voice or you
  have the speaker's permission. Renaming a clip renames the voice; a described one keeps its
  description only if voices.json is edited to match. Kriflow never writes voices.json.

## Tests

`tools/test_packages.sh <core checkout> speech --no-cov` runs the connector against fake engines, installs
this folder through Kriflow's real install path and voices a script over stdio MCP; `chatterbox/`
has its own tests of the service with a fake model.
