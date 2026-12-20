"""One voices.json from several, for a world's eleven_voices/voices.json (README, Saved voices).

    python3 sync_voices.py SOURCE... > voices.json

Each SOURCE is merged in order, a later one winning on the same short name: a voices.json
({"N": {"name", "voice_id"}}) or a folder of pinned designed voices, one subfolder each holding
a voice.json whose cast pins it ({"DON": {"description", "seed", "preview"}}), saved under the
subfolder's name. A cast member with no preview is no pick yet (a line-up) and is left out."""

import json
import sys
from pathlib import Path


def merged(sources: list[str]) -> dict:
    out: dict = {}
    for src in map(Path, sources):
        if src.is_file():
            out.update(json.loads(src.read_text()))
            continue
        for f in sorted(src.glob("*/voice.json")):
            cast = json.loads(f.read_text()).get("cast", {})
            picked = {k: c for k, c in cast.items() if c.get("description") and c.get("preview")}
            for k, c in picked.items():
                slug = f.parent.name if len(picked) == 1 else f"{f.parent.name}-{k}"
                keep = ("description", "seed", "preview")
                out[slug] = {
                    "name": k,
                    **{x: c[x] for x in keep if x in c},
                    "from": f"{src.name}/{f.parent.name}/voice.json",
                }
    return out


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    print(json.dumps(merged(sys.argv[1:]), ensure_ascii=False, indent=1))
