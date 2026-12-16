"""Words heard in the audio matched to the text that was spoken: the text's spelling wins, the
times come from the audio. Kept free of the models so it is tested without them."""

import difflib
import re

import numpy as np

HOP = 0.01  # 10 ms frames for the onset snap


def _norm(word: str) -> str:
    return re.sub(r"[^a-z0-9]", "", word.lower())


def match_words(
    text: str, heard: list[tuple[str, float, float]], duration: float
) -> list[tuple[str, float, float]]:
    want = text.split()
    sm = difflib.SequenceMatcher(
        a=[_norm(w) for w in want], b=[_norm(h[0]) for h in heard], autojunk=False
    )
    times: list[tuple[float, float] | None] = [None] * len(want)
    for a, b, n in sm.get_matching_blocks():
        for k in range(n):
            times[a + k] = heard[b + k][1:]
    spans: list[tuple[str, float, float]] = []
    i = 0
    while i < len(want):
        span = times[i]
        if span is not None:
            spans.append((want[i], *span))
            i += 1
            continue
        # A run of words not heard (or heard merged, "Goodnight") shares the gap between its
        # heard neighbours evenly.
        j = next((k for k in range(i, len(want)) if times[k] is not None), len(want))
        start = spans[-1][2] if spans else 0.0
        nxt = times[j] if j < len(want) else None
        end = nxt[0] if nxt else duration
        step = (end - start) / (j - i)
        spans += [
            (want[k], start + (k - i) * step, start + (k - i + 1) * step) for k in range(i, j)
        ]
        i = j
    return spans


def join_pieces(
    words: list[str], pieces: list[tuple[str, float, float, float]]
) -> list[tuple[str, float, float, float]]:
    """Whisper's word pieces (word, start, end, probability) from a forced alignment of `words`
    joined back onto them by character count: each word timed from its first piece to its last,
    its probability their mean. A word with no piece left takes the time the last one ended, and
    probability 0."""
    i, out = 0, []
    for w in words:
        acc, start, end, probs = "", None, None, []
        while i < len(pieces) and len(acc.replace(" ", "")) < len(w):
            start = pieces[i][1] if start is None else start
            acc += pieces[i][0]
            end = pieces[i][2]
            probs.append(pieces[i][3])
            i += 1
        last = out[-1][2] if out else 0.0
        prob = sum(probs) / len(probs) if probs else 0.0
        out.append((w, last if start is None else start, last if end is None else end, prob))
    return out


def snap_onsets(times: list[tuple], y: np.ndarray, sr: int = 16000) -> list[tuple]:
    """Word times (word, start, end, ...) with the first word's start moved to where the sound
    starts, and a word after a pause to where the sound resumes when that is within 0.25 s of
    Whisper's start. Whisper starts the first word at 0 through any leading silence. The
    measures are eleven's (audio.py, onset and gap_onsets): 10 ms RMS frames, the sound starting
    at the first frame at 10% of the loudest, a pause at least 50 ms under 1% of it."""
    n = int(HOP * sr)
    r = np.sqrt(np.mean(np.square(y[: len(y) // n * n].reshape(-1, n)), axis=1))
    if not times or not len(r) or r.max() <= 0:
        return times
    out = [list(t) for t in times]
    ons, run = [], 0
    for i, quiet in enumerate(r < 0.01 * r.max()):
        if quiet:
            run += 1
            continue
        if run * HOP >= 0.05 and i > run:
            ons.append(i * HOP)
        run = 0
    for k in range(1, len(out)):
        near = [t for t in ons if abs(t - out[k][1]) <= 0.25 and t > out[k - 1][1]]
        if near:
            t = min(near, key=lambda t: abs(t - out[k][1]))
            out[k][1], out[k - 1][2] = t, min(out[k - 1][2], t)
            out[k][2] = max(out[k][2], t + 0.05)
    t = float(np.argmax(r >= 0.1 * r.max()) * HOP)
    out[0][1], out[0][2] = t, max(out[0][2], t + 0.05)
    return [tuple(round(v, 3) if isinstance(v, float) else v for v in w) for w in out]
