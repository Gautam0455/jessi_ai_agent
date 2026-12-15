import base64
import json
import logging
import mimetypes
import os
import re
import threading
import urllib.request
import edge_tts

# Female neural voices for English, Hindi, and Gujarati
VOICES = {
    "en": "en-IN-NeerjaNeural",
    "hi": "hi-IN-SwaraNeural",
    "gu": "gu-IN-DhwaniNeural",
}

logger = logging.getLogger("jessi")
_stt = None
_stt_lock = threading.Lock()
_stt_preloading = False


def _get_stt():
    """Lazily initialize faster-whisper model on first transcription request."""
    global _stt
    if _stt is None:
        with _stt_lock:
            if _stt is None:
                from faster_whisper import WhisperModel

                model_name = os.getenv("STT_MODEL", "small").strip() or "small"
                threads = min(8, os.cpu_count() or 4)
                _stt = WhisperModel(
                    model_name,
                    device="cpu",
                    compute_type="int8",
                    cpu_threads=threads,
                )
    return _stt


def preload_stt_async():
    """Warm up faster-whisper in the background so the first mic tap is fast."""
    global _stt_preloading
    if _stt is not None or _stt_preloading:
        return
    _stt_preloading = True

    def _loader():
        try:
            _get_stt()
        except Exception as exc:
            logger.warning("Background STT preload failed: %s", exc)

    threading.Thread(target=_loader, daemon=True).start()


def _detect_lang(text: str, lang: str = "en") -> str:
    if re.search(r"[\u0900-\u097F]", text):
        return "hi"
    if re.search(r"[\u0A80-\u0AFF]", text):
        return "gu"
    return lang if lang in VOICES else "en"


def _transcribe_with_gemini(path: str) -> tuple[str, str] | None:
    api_key = (os.getenv("GEMINI_API_KEY") or "").strip()
    if not api_key:
        return None
    mime, _ = mimetypes.guess_type(path)
    if not mime or not mime.startswith("audio/"):
        ext = os.path.splitext(path)[1].lower()
        mime = {".wav": "audio/wav", ".mp3": "audio/mpeg", ".ogg": "audio/ogg", ".m4a": "audio/mp4"}.get(
            ext, "audio/webm"
        )
    with open(path, "rb") as f:
        raw = f.read()
    if len(raw) < 128:
        return "", "en"
    prompt = (
        "Transcribe the human speech in this audio verbatim. "
        "Use natural Romanized Hinglish/English (or native Hindi/Gujarati script if clearly spoken). "
        "Output ONLY the spoken words with no commentary, no quotes, and no HTML. "
        "If the audio is silence or noise with no recognizable speech, output exactly [NO_SPEECH]."
    )
    model = os.getenv("STT_GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
    payload = json.dumps(
        {
            "contents": [
                {
                    "parts": [
                        {"text": prompt},
                        {"inline_data": {"mime_type": mime, "data": base64.b64encode(raw).decode()}},
                    ]
                }
            ],
            "generationConfig": {"temperature": 0},
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}",
        data=payload,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    parts = (
        (data.get("candidates") or [{}])[0]
        .get("content", {})
        .get("parts", [])
    )
    txt = " ".join(str(p.get("text") or "") for p in parts if isinstance(p, dict)).strip()
    if not txt or "[NO_SPEECH]" in txt:
        return "", "en"
    txt = re.sub(r"<[^>]+>", "", txt).strip()
    return txt, _detect_lang(txt, "en")


def transcribe(path):
    if not os.path.exists(path) or os.path.getsize(path) < 128:
        return "", "en"
    try:
        gem = _transcribe_with_gemini(path)
        if gem is not None:
            return gem
    except Exception as exc:
        logger.warning("Gemini STT fallback to local Whisper: %s", exc)

    model = _get_stt()
    segments, info = model.transcribe(
        path,
        beam_size=1,
        best_of=1,
        vad_filter=False,
        condition_on_previous_text=False,
    )
    text = " ".join(s.text for s in segments).strip()
    lang = getattr(info, "language", None) or "en"
    return text, lang


async def speak(text, lang="en", out="reply.mp3"):
    resolved_lang = _detect_lang(text, lang)
    voice = VOICES.get(resolved_lang, VOICES["en"])
    await edge_tts.Communicate(text, voice).save(out)
    return out


def listen(on_detected, stop_event=None):
    """Listen on the laptop microphone for the configured wake word."""
    import numpy as np
    import openwakeword
    import pyaudio
    from openwakeword.model import Model

    wake_model = os.getenv("WAKE_WORD_MODEL", "alexa")
    openwakeword.utils.download_models()  # first run only
    model = Model(wakeword_models=[wake_model], inference_framework="onnx")
    pa = pyaudio.PyAudio()
    stream = pa.open(
        rate=16000,
        channels=1,
        format=pyaudio.paInt16,
        input=True,
        frames_per_buffer=1280,
    )
    try:
        while stop_event is None or not stop_event.is_set():
            audio = np.frombuffer(stream.read(1280, exception_on_overflow=False), dtype=np.int16)
            scores = model.predict(audio)
            if any(score > 0.5 for score in scores.values()):
                on_detected()
                model.reset()
    finally:
        stream.stop_stream()
        stream.close()
        pa.terminate()
