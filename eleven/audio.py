"""Signal measures (onsets, silences, cuts) and Whisper forced alignment of known text.

Vendored from voice-eleven (Kriflow/shortcraft-voice-eleven, src/voice_eleven/audio.py), whose
numbers were checked against hand cuts and a known-timing fixture; keep the two in step. Left
out: its read-back transcription, CER and ending pitch, which only its Work Order measured.
Whisper (MIT) replaces MMS-1b-all, which is non-commercial."""

import os
import re
import unicodedata
from pathlib import Path

import librosa
import numpy as np

SR = 48000  # the voice track's rate
HOP = 0.01  # 10 ms frames for the onset snap
PUNCT = r"[।॥,?!.…\"'“”‘’;:()\[\]-]"
WHISPER_MODEL = "medium"
WHISPER_ROOT = Path(os.environ.get("ELEVEN_WHISPER_ROOT") or Path(__file__).parent / "models")
"""Where the install step (fetch_whisper.py) put the model; the sandbox reaches no model host."""
HEARD = 0.15  # wrong words scored 0.04 to 0.10 on a test take, said words 0.3 to 0.9
_model = {}


def load(path, sr=SR):
    y, _ = librosa.load(str(path), sr=sr, mono=True)
    return y


def db_frames(y, sr, frame=1024, hop=256):
    return 20 * np.log10(librosa.feature.rms(y=y, frame_length=frame, hop_length=hop)[0] + 1e-9)


def edges(y, sr=SR):
    """Speech onset and end in seconds: frames within 40 dB of the peak."""
    db = db_frames(y, sr)
    on = np.where(db > db.max() - 40)[0]
    return on[0] * 256 / sr, (on[-1] + 1) * 256 / sr


def rms10(y, sr):
    n = int(HOP * sr)
    return np.sqrt(np.mean(np.square(y[: len(y) // n * n].reshape(-1, n)), axis=1))


def onset(y, sr, frac=0.1):
    """First 10 ms frame whose RMS reaches frac of the loudest frame: where the sound starts."""
    rms = rms10(y, sr)
    return float(np.argmax(rms >= frac * rms.max()) * HOP) if len(rms) and rms.max() > 0 else 0.0


def gap_onsets(y, sr, quiet=0.01, min_s=0.05):
    """Times where sound resumes after a pause: the first 10 ms frame at or over `quiet` of the
    loudest frame, after at least `min_s` under it."""
    r = rms10(y, sr)
    q = r < quiet * r.max()
    out, run = [], 0
    for i, v in enumerate(q):
        if v:
            run += 1
        else:
            if run * HOP >= min_s and i > run:
                out.append(i * HOP)
            run = 0
    return out


def silences(y, sr=SR, under=40, min_s=0.15):
    """(start, end) of runs quieter than `under` dB below the peak, inside the speech, longest
    first."""
    db = db_frames(y, sr)
    quiet = db < db.max() - under
    t0, t1 = edges(y, sr)
    runs, i = [], 0
    while i < len(quiet):
        if quiet[i]:
            j = i
            while j < len(quiet) and quiet[j]:
                j += 1
            a, b = i * 256 / sr, j * 256 / sr
            if b - a >= min_s and a > t0 and b < t1:
                runs.append((a, b))
            i = j
        else:
            i += 1
    return sorted(runs, key=lambda r: r[0] - r[1])


def cut_points(y, n, weights=None, sr=SR):
    """Split a preview that speaks n segments in order at n-1 of its silences; returns n
    (start, end) ranges. With weights (each segment's text length) the silences are chosen,
    among the longest few, so the segments' lengths follow the text's; without, the n-1 longest
    win."""
    from itertools import combinations

    gaps = silences(y, sr)
    if len(gaps) < n - 1:
        raise ValueError(f"found {len(gaps)} silences, need {n - 1} to cut {n} lines")
    t0, t1 = edges(y, sr)
    cands = gaps[: max(n + 3, 2 * n)]

    def cost(combo):
        marks = [t0] + [(a + b) / 2 for a, b in sorted(combo)] + [t1]
        dur = np.diff(marks) / (t1 - t0)
        w = np.asarray(weights, float) / sum(weights)
        # ponytail: brute force over the longest few silences, fine for a voice's handful of lines
        return float(np.sum(np.abs(dur - w))) - 0.1 * sum(b - a for a, b in combo)

    pick = min(combinations(cands, n - 1), key=cost) if weights else gaps[: n - 1]
    marks = [0.0] + [round((a + b) / 2, 3) for a, b in sorted(pick)] + [round(len(y) / sr, 3)]
    return list(zip(marks[:-1], marks[1:], strict=True))


def words_of(text):
    """Caption words of a line: the text without bracketed tags, split at spaces, punctuation
    dropped."""
    text = re.sub(r"\[[^\]]*\]", " ", text)
    return [w for w in re.split(r"\s+", re.sub(r"[।॥,?!.…]", " ", text)) if w]


def respell(text, table):
    for a, b in (table or {}).items():
        text = text.replace(a, b)
    return text


def norm(s):
    return re.sub(r"\s+", "", re.sub(PUNCT, "", unicodedata.normalize("NFC", s)))


def plain(rows):
    """words.json rows: line, who, word, start, end."""
    return [{k: r[k] for k in ("line", "who", "word", "start", "end")} for r in rows]


def whisper_ready():
    """None when Whisper can align here, else why not."""
    try:
        import whisper  # noqa: F401
    except ImportError:
        return "Whisper is not installed (the package's whisper extra)"
    if not (WHISPER_ROOT / f"{WHISPER_MODEL}.pt").is_file():
        return f"the Whisper {WHISPER_MODEL} model is not in {WHISPER_ROOT} (fetch_whisper.py)"
    return None


def whisper_model():
    if "m" not in _model:
        import whisper

        _model["m"] = whisper.load_model(
            WHISPER_MODEL, device="cpu", download_root=str(WHISPER_ROOT)
        )
    return _model["m"]


def tokenizer(lang):
    from whisper.tokenizer import get_tokenizer

    m = whisper_model()
    return get_tokenizer(
        m.is_multilingual, num_languages=m.num_languages, language=lang, task="transcribe"
    )


def align(y16, words, lang):
    """Whisper forced alignment of known words on a 16 kHz clip (under 30 s). Returns
    [(start, end, prob)] per word, in seconds from the clip's start. Whisper's own word pieces
    are joined back onto ours by character count."""
    import whisper
    from whisper.timing import find_alignment

    m, tok = whisper_model(), tokenizer(lang)
    mel = whisper.log_mel_spectrogram(whisper.pad_or_trim(y16.astype(np.float32)), m.dims.n_mels)
    tokens = tok.encode(" " + " ".join(words))
    got = [w for w in find_alignment(m, tok, tokens, mel, len(y16) // 160) if w.word.strip()]
    i, out = 0, []
    for w in words:
        acc, start, end, probs = "", None, None, []
        while i < len(got) and len(acc.replace(" ", "")) < len(w):
            start = got[i].start if start is None else start
            acc += got[i].word
            end = got[i].end
            probs.append(got[i].probability)
            i += 1
        last = out[-1][1] if out else 0.0
        out.append(
            (
                start if start is not None else last,
                end if end is not None else last,
                float(np.mean(probs)) if probs else 0.0,
            )
        )
    return out


def align_lines(track, lines, lang, respelled=None, snap=True, pad=0.15):
    """Word times for every line of a voice track (48 kHz array): Whisper on the line's range
    plus `pad`, then each word starting after a pause snapped to where the sound resumes and the
    first word's start to the measured sound onset. Returns words.json rows plus "prob",
    Whisper's mean token probability for the word under the known text (under HEARD it was most
    likely not said)."""
    out = []
    for k, L in enumerate(lines):
        lo = max(0.0, L["start"] - pad, lines[k - 1]["end"] if k else 0.0)
        nxt = lines[k + 1]["start"] if k + 1 < len(lines) else 1e9
        hi = min(len(track) / SR, L["end"] + pad, nxt)
        seg = track[int(lo * SR) : int(hi * SR)]
        y16 = librosa.resample(seg, orig_sr=SR, target_sr=16000)
        shown = words_of(L["text"])
        said = respelled and len(words_of(respelled[k])) == len(shown)
        spoken = words_of(respelled[k]) if said else shown
        times = align(y16, spoken, lang)
        rows = [
            {
                "line": L["line"],
                "who": L["who"],
                "word": w,
                "start": round(float(lo + a), 3),
                "end": round(float(lo + b), 3),
                "prob": round(p, 3),
            }
            for w, (a, b, p) in zip(shown, times, strict=True)
        ]
        if snap and rows:
            # a word after a pause starts where the sound resumes, within 0.25 s of Whisper's
            ons = [lo + t for t in gap_onsets(seg, SR)]
            for k2, r in enumerate(rows[1:], 1):
                near = [t for t in ons if abs(t - r["start"]) <= 0.25 and t > rows[k2 - 1]["start"]]
                if near:
                    t = min(near, key=lambda t: abs(t - r["start"]))
                    r["start"] = round(t, 3)
                    rows[k2 - 1]["end"] = min(rows[k2 - 1]["end"], r["start"])
                    r["end"] = max(r["end"], round(t + 0.05, 3))
            t = round(lo + onset(seg, SR), 3)
            rows[0]["start"] = t
            rows[0]["end"] = max(rows[0]["end"], round(t + 0.05, 3))
        out.extend(rows)
    return out
