"""Turn a short recording of the user's voice into text, for the desktop app's microphone button.

The app first tries the web view's own speech recognition. Where a system has none (macOS's embedded
web view often doesn't) the app records the audio and asks the backend, which uses, in order:

1. `faster-whisper`, if it is installed: runs on this machine, nothing leaves it.
2. OpenAI's Whisper, if an OpenAI key is saved: the recording is sent to OpenAI.
3. Gemini, if a Google AI Studio key is saved: the recording is sent to Google (not verified live).

Nothing else is tried and nothing is downloaded. `transcribe()` never raises: it returns
`(text, None)` or `(None, a sentence that says what to do)`.
"""
from __future__ import annotations

import base64
import binascii
import os
import tempfile
from pathlib import Path

MAX_AUDIO_BYTES = 25 * 1024 * 1024  # OpenAI's own upload limit; a spoken message is far smaller

_SUFFIX = {"webm": ".webm", "ogg": ".ogg", "mp4": ".mp4", "m4a": ".m4a", "mpeg": ".mp3", "mp3": ".mp3", "wav": ".wav", "aac": ".m4a"}


def _suffix(mime: str) -> str:
    kind = mime.split(";")[0].split("/")[-1].strip().lower()
    return _SUFFIX.get(kind, ".webm")


def _local(path: str) -> str | None:
    try:
        from faster_whisper import WhisperModel  # type: ignore
    except Exception:
        return None
    model = WhisperModel(os.environ.get("LOCALFORGE_WHISPER_MODEL", "base"), compute_type="int8")
    segments, _ = model.transcribe(path)
    return " ".join(s.text.strip() for s in segments).strip()


def _openai(path: str) -> str:
    import litellm

    with open(path, "rb") as handle:
        reply = litellm.transcription(model="whisper-1", file=handle)
    return str(getattr(reply, "text", None) or (reply.get("text") if isinstance(reply, dict) else "") or "").strip()


GEMINI_TRANSCRIBE_MODEL = "gemini/gemini-2.5-flash"
_GEMINI_MIME = {"webm": "audio/webm", "ogg": "audio/ogg", "mp4": "audio/mp4", "m4a": "audio/mp4", "aac": "audio/aac",
                "mpeg": "audio/mp3", "mp3": "audio/mp3", "wav": "audio/wav"}


def _gemini(path: str, mime: str) -> str:
    import litellm

    kind = mime.split(";")[0].split("/")[-1].strip().lower()
    data = base64.b64encode(Path(path).read_bytes()).decode()
    reply = litellm.completion(
        model=os.environ.get("LOCALFORGE_GEMINI_TRANSCRIBE_MODEL", GEMINI_TRANSCRIBE_MODEL),
        messages=[{"role": "user", "content": [
            {"type": "text", "text": "Transcribe this recording word for word. Reply with only the spoken words, nothing else."},
            {"type": "file", "file": {"file_data": f"data:{_GEMINI_MIME.get(kind, 'audio/webm')};base64,{data}"}},
        ]}],
    )
    return str(reply.choices[0].message.content or "").strip()


NOTHING = (
    "There's nothing here that can turn a recording into text. Save an OpenAI or Google AI Studio key in Accounts & keys "
    "(either one transcribes your voice) or install faster-whisper for free, on-device "
    "transcription. Or dictate with the system's own dictation."
)


def transcribe(data_b64: str, mime: str = "") -> tuple[str | None, str | None]:
    try:
        raw = base64.b64decode(data_b64, validate=False)
    except (binascii.Error, ValueError):
        return None, "The recording couldn't be read. Try again."
    if len(raw) < 800:
        return None, "I didn't hear anything. Click the microphone, speak right away, then click it again."
    if len(raw) > MAX_AUDIO_BYTES:
        return None, "That recording is too long. Speak in shorter pieces."
    path = ""
    try:
        with tempfile.NamedTemporaryFile(suffix=_suffix(mime), delete=False) as handle:
            handle.write(raw)
            path = handle.name
        try:
            text = _local(path)
        except Exception as exc:  # a broken local install shouldn't hide the cloud route
            text, local_error = None, str(exc)
        else:
            local_error = ""
        if text is None and os.environ.get("OPENAI_API_KEY"):
            try:
                text = _openai(path)
            except Exception as exc:
                return None, f"OpenAI couldn't transcribe the recording: {str(exc)[:200]}"
        if text is None and (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")):
            try:
                text = _gemini(path, mime)
            except Exception as exc:
                return None, f"Gemini couldn't transcribe the recording: {str(exc)[:200]}"
        if text is None:
            return None, (f"On-device transcription failed: {local_error[:200]}" if local_error else NOTHING)
        return (text, None) if text else (None, "I didn't catch any words. Try again, a little closer to the microphone.")
    finally:
        if path:
            Path(path).unlink(missing_ok=True)
