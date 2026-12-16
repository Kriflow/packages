# eleven

ElevenLabs voices for a cast's lines: designed voices (from a description and a seed) and a
world's saved voices speak each line, the takes are laid into one voice track, and Whisper times
its words. It writes `timings.json` in the [speech](../speech) package's shape, so a later build
stage can take either package's voice. It is a Connector Package, off until a world enables it.

The ElevenLabs calls, the quote, the design text, the preview cuts and the track's assembly are
ported from voice-eleven (Kriflow/shortcraft-voice-eleven), and its signal measures and Whisper
alignment are vendored in `audio.py`; keep the two in step.

## Money

ElevenLabs bills characters. Only two tools spend, `eleven_design` and `eleven_takes`, and only
with `params.confirm: true`. Each computes its quote first (the same one the `eleven` tool writes
for a gate) and refuses, making nothing, when the account's remaining characters, when the key
may read them, do not cover it. A workflow quotes with `eleven`, then a gate, then the paid
stage with `confirm: true`. A paid call that failed partway and is retried with the same
idempotency key reuses what it made and pays only for the rest; a send-back (a new key) makes
new takes. Every paid call is a line in `credits.log` beside the stage's output: time, path,
billed characters, characters sent.

## Setup

**ElevenLabs API key** (`api_key`, reaching the connector as `ELEVENLABS_API_KEY`), a
Credential, required. Make one at elevenlabs.io under Developers, API keys, with Text to Speech,
Voices and Voice Generation access; add User read so quotes show the remaining characters (a key
without it still works, and its quotes say they cannot see them). Saving runs the Setup test
(`check_setup`), which reads the account and spends nothing.

- **Shared, with a per-world override.** The key is a shared field: set once on the Connectors
  page, every world uses it. A world can use its own key instead: on that world's Connectors
  page open the package's Setup, then **This world only**, and save a key there. The world's key
  wins over the shared one for that world only; other worlds keep the shared key. The key is
  never shown again, only whether it is set.
- **Saved voices, per world.** A world's saved ElevenLabs voices are `eleven_voices/voices.json`
  in its assets, the package's Owned Folder (the Assets page's ElevenLabs voices group; add the
  file there). By short name:

  ```json
  {"narrator": {"name": "Narrator", "voice_id": "21m00Tcm4TlvDq8ikWAM"},
   "lead":     {"name": "Lead", "voice_id": "..."}}
  ```

  A script's cast names one as `{"saved": "narrator"}` (the short name or its `name`), or gives
  `{"voice_id": "..."}` directly. Voices are never created, changed or deleted on the account
  here. Each world has its own file, so two worlds can map `narrator` to different voices.

## The script

The input is a `voice.json`, voice-eleven's format:

```json
{"name": "toaster", "language": "en", "respell": {"Toastmaster": "Toast-master"},
 "cast": {"N": {"saved": "narrator"},
          "T": {"description": "a tinny, cheerful kitchen appliance voice", "seed": 31, "preview": 2}},
 "lines": [{"line": "N1", "who": "N", "text": "Every morning the toaster waits.", "tag": "flat", "gap": 0.1},
           {"line": "T1", "who": "T", "text": "Push the lever!", "tag": "eager", "gap": 0.5}],
 "tail": 1.0}
```

- `language` is Whisper's (`ne`, `en`, or `nepali`, `english`, `hindi`). `respell` changes what
  is spoken; captions keep the script's spelling.
- A cast member is a saved voice (`saved` or `voice_id`, on `eleven_v4`) or a designed one
  (`description`, an integer `seed`, and `preview`, the one of three previews picked; on
  `eleven_ttv_v4`). A designed voice is never saved to the account: its lines are cut from one
  preview that speaks them all, joined by pauses and repeated to the 100 characters the design
  endpoint wants.
- `tag` is spoken as `[tag]` before the line and is never a caption word. `gap` is the silence
  before the line (default 0.5 s), `tail` after the last. `seed` on a saved voice's line is sent
  with its take. `take` gives a line's take file (relative to the script, optionally
  `file@start-end`), which then wins over a made one.

## Tools

A stage `calls: eleven` runs the quote; `params.tool` picks another. Every tool writes its
output JSON (`output`) and its files beside it.

| Tool | Does | Spends |
|---|---|---|
| `eleven` | The quote: characters and calls a step would take, per designed voice and per line, and the account's remaining characters (`step`: `all`, `design` or `takes`; `lines`, `who` narrow it). | no |
| `eleven_credits` | The account: characters used, limit, remaining. | no |
| `eleven_design` | Three previews per designed voice (`who` narrows): `design/<who>_<n>.mp3`; the output (design.json) lists them with the seed and text. | yes, with `confirm` |
| `eleven_takes` | One take of each saved voice's line (`lines` narrows; `take` numbers them): `takes/<line>_t<n>.mp3` and `.json` (the text spoken, the API's character alignment); the output is takes.json. | yes, with `confirm` |
| `eleven_assemble` | Inputs: the script, then takes.json and design.json. Cuts each designed voice's picked preview into its lines at measured silences (`params.pick`, as `{"T": 2}`, else the cast's `preview`), lays every take in order after its gap (trimmed to its speech, 30 ms before and 80 ms after, 10 ms fades), and times the words: `<name>-voice.wav` (48 kHz mono), `<name>-lines.json`, `<name>-words.json` and the output, timings.json. `align: false` skips the word timing. | no |
| `eleven_align` | Inputs: any voice track and its lines.json (`[{line, who, text, start, end}]`); `language`. Writes timings.json and words.json beside it. | no |
| `check_setup` | The Setup test. | no |

timings.json is the speech package's: one take, the whole track (`file`, `duration`), and per
line `text`, `pause_after`, `directions` (its tag), `cut_in` and `cut_out` (its sound with 0.05 s
before and 0.15 s after, never past the middle of the silence to its neighbour), `joined_next`
(a cut that is not silence) and `words` in Remotion's Caption shape (`startMs`, `endMs`, and
`confidence`, Whisper's probability), plus each line's `line` and `who`. Its `check.coverage` is
the share of words Whisper heard (probability 0.15 or more); each unheard word is a warning.
`<name>-words.json` is voice-eleven's: `[{line, who, word, start, end}]` in seconds.

## Word timing

Whisper `medium` (MIT) aligns the known text of each line (forced alignment, not transcription),
then each word that starts after a pause is snapped to where the sound resumes and each line's
first word to its measured onset (the first 10 ms frame at 10% of the line's loudest). It runs on
the CPU: about 30 s for a 15 s track on an M3 Max, model load included. The install step syncs
the `whisper` extra (PyTorch's CPU wheels on Linux; the environment is about 650 MB on a Mac) and fetches the
1.5 GB model once into the package's `models/`, checked against its SHA-256
(`fetch_whisper.py`), so a run never reaches a model host. Where that is too heavy, the rest
works without it: `eleven_assemble` with `align: false` still writes the track, lines.json and
timings.json with cut points but no words.

## Example workflow

```yaml
- swarm: script
  goal: Write the episode's voice.json.
  done_when: A voice.json with cast and lines.
  produces: [voice.json]
- connector: quote
  calls: eleven
  input: voice.json
  output: quote.json
- gate: spend
  ask: Spend the quoted ElevenLabs characters (quote.json)?
  kind: confirm
- connector: design
  calls: eleven
  input: voice.json
  output: design.json
  params: {tool: eleven_design, confirm: true}
- connector: takes
  calls: eleven
  input: voice.json
  output: takes.json
  params: {tool: eleven_takes, confirm: true}
- gate: preview
  ask: Listen to design/<who>_1..3.mp3 and pick one per voice (set the assemble stage's params.pick).
  kind: approve
- connector: voice
  calls: eleven
  inputs: [voice.json, takes.json, design.json]
  output: timings.json
  params: {tool: eleven_assemble, pick: {T: 2}}
- connector: video
  calls: remotion_build
  inputs: [voice.json, timings.json]
```

The pick reaches the assemble stage as its `params.pick`: change it with a Stage Edit while the
run waits at the preview gate, or set `preview` in the cast. A cast with only saved voices skips
the design stage and the preview gate; one with only designed voices skips the takes stage.

## Tests

`tools/test_packages.sh <core checkout> eleven` runs them against a fake ElevenLabs (a local
HTTP server): no real key is read, no request leaves the machine, no credits. They check the
quote against voice-eleven's counting, that nothing is spent without `confirm` or with too few
characters left, that a retried call never pays twice, that the key never reaches an error or a
file, the Setup test, that a world's key wins over the shared one (the core's resolution), and
the whole flow (quote, design, takes, assemble) over stdio MCP from the package's own
environment, synced there without the whisper extra. `ELEVEN_TEST_WHISPER=1`, with the medium
model in `ELEVEN_WHISPER_ROOT` (default `~/.cache/whisper`), also syncs the extra and aligns
`fixtures/say.flac`, 24 words spoken one at a time by macOS `say` with each start known: at least
90% of the starts land within one frame (1/30 s).
