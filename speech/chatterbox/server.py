"""Chatterbox speech and faster-whisper word times over HTTP, for Kriflow's speech connector.

POST /v1/audio/speech  OpenAI-style JSON {"input", "voice", "response_format": "wav", "seed"}: a WAV
                       (16-bit). The same fields as a multipart form with a `reference` file (5
                       to 10 s of speech) clone that voice; its conditioning is cached per model
                       and clip. `model` "chatterbox" speaks with the full model (loaded on first
                       use), which takes `exaggeration`, `cfg_weight` and `temperature`; any
                       other model is Turbo, which takes `temperature` only
POST /v1/align         form fields `file` (audio) and `text`: {"timestamps": [{"word", "start_time",
                       "end_time"}]}, the shape Kokoro-FastAPI's captioned speech returns, each
                       word of the text timed, and `heard`, the words Whisper heard in that shape,
                       so a caller can tell what was never said. Optional `language`, a Whisper
                       code as ne (default en). `forced` true times the text itself by forced
                       alignment instead (a clip under 30 s): each timestamp then has
                       `probability`, Whisper's mean token probability for the word (under about
                       0.15 it was most likely not said), and `heard` is null. `language`
                       auto lets Whisper detect it; every answer says the `language`. An empty
                       `text` (not forced) is transcription: `timestamps` [] and `heard`
POST /unload           drops both Chatterbox models now, as an idle unload does: the speech
                       connector asks before it lets the gpu Slot go, so a render holding it next
                       gets the GPU memory (Kriflow/kriflow#515). {"unloaded": bool}; a take in
                       progress, or CHATTERBOX_IDLE_UNLOAD 0, keeps them
GET  /health           ok once the server is up, with `loaded` (the models in memory), the
                       delivery `tags` Turbo understands written in brackets in the input, as
                       "[whispering] Who sleeps?", `clips: true`, since it takes a reference clip,
                       and the `models` it serves

A take that runs out of GPU memory is answered 503 with "out of GPU memory: <the error>", its
cache given back; the speech connector unloads the models and asks again, the same voice.

faster-whisper (WHISPER_MODEL, default the multilingual medium) loads at start; Turbo loads on the
first take. Chatterbox runs on an NVIDIA GPU (CUDA) or the Apple GPU (MPS) when there is one, else
on the CPU; faster-whisper on an NVIDIA GPU when there is one and it works (int8_float16, about
1 GB), else on the CPU (WHISPER_DEVICE cpu or cuda forces one).

After CHATTERBOX_IDLE_UNLOAD seconds without a take (default 120; 0 loads Turbo at start and keeps
both forever) both Chatterbox models and their cached voices are dropped and the GPU memory is
given back, so other GPU work (renders) can use it; the next take loads its model again (some
seconds, once per burst of takes).
"""

import gc
import hashlib
import io
import math
import os
import tempfile
import threading
import time
import wave
from contextlib import asynccontextmanager
from typing import Any

import numpy as np
from fastapi import FastAPI, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response
from pydantic import BaseModel, Field, ValidationError

from wordmatch import join_pieces, match_words, snap_onsets

models: dict[str, Any] = {}
"""`tts` (Turbo) and `asr` once loaded, `full` (ChatterboxTTS) once first asked for, and `device`;
a test puts fakes here and skips the lifespan."""
# ponytail: one take at a time across both models; Chatterbox keeps its voice on the model object.
tts_lock, asr_lock = threading.Lock(), threading.Lock()
voices: dict[tuple[str, str], Any] = {}
"""Each model's conditioning by (model key, the clip's sha256); "" is the model's built-in voice."""
FULL = "chatterbox"
"""The `model` that picks the full ChatterboxTTS; anything else is Turbo."""
# ponytail: kept until the models unload when idle; a catalog holds a handful of clips.
IDLE_UNLOAD = float(os.environ.get("CHATTERBOX_IDLE_UNLOAD", "120"))
last_used = time.monotonic()
# Turbo's added tokens (its added_tokens.json), each spoken as `[tag]`.
TAGS = [
    "whispering", "happy", "angry", "sarcastic", "surprised", "fear", "crying", "dramatic",
    "narration", "advertisement", "laugh", "chuckle", "sigh", "gasp", "groan", "cough", "sniff",
    "shush", "clear throat",
]  # fmt: skip


def device(torch: Any) -> str:
    """Where Chatterbox runs: an NVIDIA GPU, else an Apple one, else the CPU."""
    if torch.cuda.is_available():
        return "cuda"
    if torch.backends.mps.is_available():
        return "mps"
    return "cpu"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    import torch
    from chatterbox.tts_turbo import ChatterboxTurboTTS
    from faster_whisper import WhisperModel

    models["device"] = device(torch)
    if IDLE_UNLOAD <= 0:
        models["tts"] = ChatterboxTurboTTS.from_pretrained(device=models["device"])
    models["asr"] = whisper(WhisperModel)
    if IDLE_UNLOAD > 0:
        threading.Thread(target=_watch_idle, daemon=True).start()
    yield


def whisper(load: Any) -> Any:
    """faster-whisper on the GPU when there is one and a clip of silence goes through it there (its
    CUDA libraries can be missing), else on the CPU."""
    import ctranslate2

    name, want = os.environ.get("WHISPER_MODEL", "medium"), os.environ.get("WHISPER_DEVICE", "")
    if want != "cpu" and ctranslate2.get_cuda_device_count() > 0:
        try:
            model = load(name, device="cuda", compute_type="int8_float16")
            list(model.transcribe(np.zeros(16000, np.float32), language="en")[0])
            return model
        except Exception as exc:  # noqa: BLE001
            if want == "cuda":
                raise
            print(f"faster-whisper falls back to the CPU: {exc}", flush=True)
    return load(name, device="cpu", compute_type="int8")


def decode(audio: Any) -> np.ndarray:
    """Any audio file as faster-whisper hears it: mono 16 kHz float samples."""
    from faster_whisper.audio import decode_audio

    return decode_audio(audio, sampling_rate=16000)


def force_align(
    asr: Any, y: np.ndarray, text: str, language: str
) -> list[tuple[str, float, float, float]]:
    """Forced alignment of `text`'s words on `y` (16 kHz samples), as openai-whisper's
    find_alignment: Whisper's pieces (word, start, end, probability), seconds from the clip's
    start."""
    from faster_whisper.audio import pad_or_trim
    from faster_whisper.tokenizer import Tokenizer

    if len(y) > 30 * 16000:
        raise HTTPException(400, "forced alignment takes a clip under 30 s")
    tok = Tokenizer(asr.hf_tokenizer, asr.model.is_multilingual, "transcribe", language)
    mel = pad_or_trim(asr.feature_extractor(y))
    tokens = tok.encode(" " + text.strip())
    found = asr.find_alignment(tok, [tokens], asr.encode(mel), len(y) // 160)[0]
    return [(w["word"], w["start"], w["end"], w["probability"]) for w in found]


def _watch_idle() -> None:
    while True:
        time.sleep(60)
        unload_idle()


def unload_idle(now: float | None = None) -> bool:
    """Drop both Chatterbox models and their voices when no take came for IDLE_UNLOAD seconds, and
    give the GPU memory back. True when something was unloaded. A take in progress keeps them."""
    now = time.monotonic() if now is None else now
    if IDLE_UNLOAD <= 0 or now - last_used < IDLE_UNLOAD or not (models.keys() & {"tts", "full"}):
        return False
    if not tts_lock.acquire(blocking=False):
        return False
    try:
        models.pop("tts", None)
        models.pop("full", None)
        voices.clear()
        free_gpu()
        return True
    finally:
        tts_lock.release()


def free_gpu() -> None:
    """Give the memory torch caches back to the GPU."""
    gc.collect()
    try:
        import torch

        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except ImportError:
        pass


def out_of_memory(exc: BaseException) -> bool:
    """Whether torch ran out of GPU memory: CUDA's OutOfMemoryError, or MPS's RuntimeError."""
    return isinstance(exc, RuntimeError) and "out of memory" in str(exc).lower()


app = FastAPI(title="speech-chatterbox", lifespan=lifespan)


@app.post("/unload")
def unload() -> dict[str, bool]:
    return {"unloaded": unload_idle(now=math.inf)}


class Speech(BaseModel):
    input: str
    model: str = "chatterbox-turbo"
    voice: str = "default"  # accepted for OpenAI compatibility; a `reference` clip sets the voice
    response_format: str = "wav"
    seed: int | None = None
    exaggeration: float | None = Field(None, ge=0.25, le=2.0)
    # 0 crashes chatterbox-tts 0.1.7: "Sizes of tensors must match" in t3.inference
    cfg_weight: float | None = Field(None, gt=0.0, le=1.0)
    temperature: float | None = Field(None, ge=0.05, le=2.0)


@app.get("/health")
def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "engine": "chatterbox-turbo",
        "device": models.get("device"),
        "tags": TAGS,
        "clips": True,
        "models": ["chatterbox-turbo", FULL],
        "loaded": sorted(models.keys() & {"tts", "full"}),
    }


def turbo_model() -> Any:
    """Turbo, loaded by the first take and again after an idle unload (under tts_lock)."""
    if "tts" not in models:
        from chatterbox.tts_turbo import ChatterboxTurboTTS

        models["tts"] = ChatterboxTurboTTS.from_pretrained(device=models["device"])
    return models["tts"]


def full_model() -> Any:
    """The full ChatterboxTTS, loaded the first time a request asks for it (under tts_lock)."""
    if "full" not in models:
        from chatterbox.tts import ChatterboxTTS

        models["full"] = ChatterboxTTS.from_pretrained(device=models["device"])
    return models["full"]


def conditioned(tts: Any, clip: bytes | None, model: str = "tts") -> None:
    """Point the model at the clip's voice, conditioning on it the first time; None is its own."""
    key = (model, hashlib.sha256(clip).hexdigest() if clip else "")
    voices.setdefault((model, ""), tts.conds)
    if key not in voices:
        assert clip is not None
        with tempfile.NamedTemporaryFile(suffix=".wav") as f:
            f.write(clip)
            f.flush()
            try:
                tts.prepare_conditionals(f.name)
            except (AssertionError, RuntimeError, ValueError) as exc:
                if out_of_memory(exc):
                    raise
                raise HTTPException(400, f"the reference clip cannot be used: {exc}") from exc
        voices[key] = tts.conds
    tts.conds = voices[key]


@app.post("/v1/audio/speech")
async def speech(request: Request) -> Response:
    clip = None
    if request.headers.get("content-type", "").startswith("multipart/form-data"):
        form = await request.form()
        reference = form.get("reference")
        if reference is not None and not isinstance(reference, str):
            clip = await reference.read() or None
        fields: dict[str, Any] = {k: v for k, v in form.items() if isinstance(v, str)}
    else:
        try:
            fields = await request.json()
        except ValueError as exc:
            raise HTTPException(400, "the body is neither JSON nor a multipart form") from exc
    try:
        req = Speech.model_validate(fields)
    except ValidationError as exc:
        raise HTTPException(422, str(exc)) from exc
    if req.response_format != "wav":
        raise HTTPException(400, "only response_format wav is supported")
    if not req.input.strip():
        raise HTTPException(400, "input is empty")
    return await run_in_threadpool(speak, req, clip)


def speak(req: Speech, clip: bytes | None) -> Response:
    full = req.model == FULL
    settings = ("exaggeration", "cfg_weight", "temperature") if full else ("temperature",)
    kwargs = {k: v for k in settings if (v := getattr(req, k)) is not None}
    global last_used
    try:
        with tts_lock:
            last_used = time.monotonic()
            tts = full_model() if full else turbo_model()
            conditioned(tts, clip, "full" if full else "tts")
            if req.seed is not None:
                import torch

                torch.manual_seed(req.seed)
            samples = np.asarray(tts.generate(req.input, **kwargs)).reshape(-1)
            last_used = time.monotonic()
    except RuntimeError as exc:
        if not out_of_memory(exc):
            raise
        free_gpu()
        raise HTTPException(503, f"out of GPU memory: {exc}") from exc
    pcm = (np.clip(samples, -1.0, 1.0) * 32767).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(tts.sr)
        w.writeframes(pcm.tobytes())
    return Response(buf.getvalue(), media_type="audio/wav")


def _stamps(words: list[tuple[str, float, float]]) -> list[dict[str, Any]]:
    return [{"word": w, "start_time": start, "end_time": end} for w, start, end in words]


@app.post("/v1/align")
def align(
    file: UploadFile, text: str = Form(""), language: str = Form("en"), forced: bool = Form(False)
) -> dict[str, Any]:
    if forced and (not text.strip() or language == "auto"):
        raise HTTPException(400, "forced alignment needs the text and its language")
    y = decode(file.file)
    if forced:
        with asr_lock:
            pieces = force_align(models["asr"], y, text, language)
        times = join_pieces(text.split(), [(w.strip(), a, b, p) for w, a, b, p in pieces])
        times = snap_onsets(times, y)
        stamps = [{**_stamps([(w, a, b)])[0], "probability": p} for w, a, b, p in times]
        return {"timestamps": stamps, "heard": None, "language": language}
    asked = None if language == "auto" else language  # None: Whisper detects it
    with asr_lock:
        segments, info = models["asr"].transcribe(y, word_timestamps=True, language=asked)
        heard = [(w.word.strip(), w.start, w.end) for s in segments for w in s.words or []]
    found = getattr(info, "language", None) or asked
    if not text.strip():  # transcription: only what was heard
        return {"timestamps": [], "heard": _stamps(heard), "language": found}
    times = snap_onsets(match_words(text, heard, info.duration), y)
    return {"timestamps": _stamps(times), "heard": _stamps(heard), "language": found}
