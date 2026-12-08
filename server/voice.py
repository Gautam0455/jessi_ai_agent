import logging
import os
import re
import threading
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

                _stt = WhisperModel("small", device="cpu", compute_type="int8")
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


def transcribe(path):
    segments, info = _get_stt().transcribe(path)
    return " ".join(s.text for s in segments).strip(), info.language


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
