"""The install step's model fetch: Whisper's medium model into models/, checked against its
SHA-256, so alignment never reaches a model host from the sandbox. Skips a model already there."""

from pathlib import Path

import whisper
from audio import WHISPER_MODEL

root = Path(__file__).parent / "models"
whisper._download(whisper._MODELS[WHISPER_MODEL], str(root), False)
print(f"Whisper {WHISPER_MODEL} in {root}")
