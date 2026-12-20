"""hold.py <resource> -- <command...>: run the command holding one Slot of a Kriflow Resource
(ADR 0030), so one Chada render runs at a time on the install. Bun has no flock, so this stdlib
copy of remotion_render's _slot does it: an exclusive non-blocking flock on each <i>.lock in
turn, else a waiting note (held locked too) and another try every half second. Without the
Resource (an older core, a test) the command runs unheld."""

import fcntl
import json
import os
import subprocess
import sys
import time
from pathlib import Path


def locked(path: Path):
    f = open(path, "a")  # noqa: SIM115, closed by the caller to let go
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return f
    except BlockingIOError:
        f.close()
        return None


def env(suffix: str) -> str:
    return os.environ.get(f"KRIFLOW_{suffix}") or os.environ.get(f"SWARMIFY_{suffix}") or ""


def main(resource: str, argv: list[str]) -> int:
    name = f"RESOURCE_{resource.upper()}"
    if not (folder := env(name)):
        return subprocess.run(argv).returncode
    place, slots = Path(folder), int(env(f"{name}_SLOTS") or 1)
    note = {
        "run": env("RUN_ID"),
        "root": env("RUN_ROOT"),
        "stage": env("STAGE_ID"),
        "package": "chada2d_build",
    }
    mine = place / "waiting" / f"{os.getpid()}.json"
    waiting = None
    try:
        while True:
            for i in range(slots):
                if (slot := locked(place / f"{i}.lock")) is None:
                    continue
                if waiting:
                    waiting.close()
                    mine.unlink(missing_ok=True)
                    waiting = None
                holder = place / f"{i}.holder"
                holder.write_text(json.dumps({**note, "since": time.time()}))
                try:
                    return subprocess.run(argv).returncode
                finally:
                    holder.unlink(missing_ok=True)
                    slot.close()
            mine.parent.mkdir(parents=True, exist_ok=True)
            if waiting is None and (waiting := locked(mine)):
                waiting.write(json.dumps({**note, "since": time.time()}))
                waiting.flush()
                print("Waiting for the render slot: another Chada render is running", flush=True)
            time.sleep(0.5)
    finally:
        if waiting:
            waiting.close()
            mine.unlink(missing_ok=True)


if __name__ == "__main__":
    split = sys.argv.index("--")
    sys.exit(main(sys.argv[1], sys.argv[split + 1 :]))
