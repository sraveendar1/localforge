import base64
import sys
import types

from localforge import transcribe


def b64(n=2000):
    return base64.b64encode(b"x" * n).decode()


def test_a_tiny_recording_is_reported_as_silence():
    text, why = transcribe.transcribe(b64(10), "audio/webm")
    assert text is None and "didn't hear" in why


def test_without_any_transcriber_it_says_what_to_set_up(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setitem(sys.modules, "faster_whisper", None)
    text, why = transcribe.transcribe(b64(), "audio/webm")
    assert text is None and "OpenAI key" in why


def test_an_openai_key_transcribes_with_whisper(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setitem(sys.modules, "faster_whisper", None)
    seen = {}

    def fake(model, file):
        seen["model"] = model
        return types.SimpleNamespace(text=" hello there ")

    monkeypatch.setattr("litellm.transcription", fake)
    text, why = transcribe.transcribe(b64(), "audio/mp4;codecs=x")
    assert (text, why) == ("hello there", None) and seen["model"] == "whisper-1"


def test_local_whisper_is_preferred_and_the_temp_file_is_removed(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    paths = []

    class Model:
        def __init__(self, *a, **k): pass
        def transcribe(self, path):
            paths.append(path)
            return [types.SimpleNamespace(text=" open the "), types.SimpleNamespace(text="file")], None

    monkeypatch.setitem(sys.modules, "faster_whisper", types.SimpleNamespace(WhisperModel=Model))
    monkeypatch.setattr("litellm.transcription", lambda **k: 1 / 0)
    assert transcribe.transcribe(b64(), "audio/webm") == ("open the file", None)
    import os
    assert not os.path.exists(paths[0])


def test_the_server_answers_a_transcribe_request(monkeypatch):
    from localforge import serve
    monkeypatch.setattr(transcribe, "transcribe", lambda data, mime: ("hi", None))
    events = []
    server = serve.StdioServer.__new__(serve.StdioServer)
    server.emit = lambda t, **k: events.append((t, k))
    server._transcribe_audio(3, "AAAA", "audio/webm")
    assert events == [("voice_transcript", {"id": 3, "ok": True, "text": "hi", "message": ""})]
