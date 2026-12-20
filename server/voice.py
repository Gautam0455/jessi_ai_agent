import base64
import json
import logging
import mimetypes
import os
import re
import tempfile
import threading
import time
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


_TTS_CACHE: dict[tuple[str, str], bytes] = {}
_TTS_CACHE_MAX = 32


async def speak(text, lang="en", out="reply.mp3"):
    resolved_lang = _detect_lang(text, lang)
    voice = VOICES.get(resolved_lang, VOICES["en"])
    cache_key = (str(text).strip(), resolved_lang)
    cached = _TTS_CACHE.get(cache_key)
    if cached:
        with open(out, "wb") as f:
            f.write(cached)
        return out
    await edge_tts.Communicate(text, voice).save(out)
    try:
        with open(out, "rb") as f:
            data = f.read()
        if data:
            if len(_TTS_CACHE) >= _TTS_CACHE_MAX:
                _TTS_CACHE.pop(next(iter(_TTS_CACHE)), None)
            _TTS_CACHE[cache_key] = data
    except OSError:
        pass
    return out


_VIRTUAL_CABLE_HINTS = (
    "cable input",
    "vb-audio",
    "virtual cable",
    "voicemeeter input",
    "voicemeeter aux input",
    "blackhole",
)

_HOST_API_PRIORITY = {
    "windows wasapi": 0,
    "windows directsound": 1,
    "mme": 2,
    "windows wdm-ks": 4,
}


def _virtual_device_rank(dev: dict) -> tuple[int, int, int]:
    """Rank virtual output devices so standard 'CABLE Input' over WASAPI (48kHz) wins."""
    low = str(dev.get("name") or "").lower()
    api = str(dev.get("host_api") or "").lower()
    if "cable input" in low and "16ch" not in low:
        name_rank = 0
    elif "voicemeeter" in low and "input" in low:
        name_rank = 1
    elif "blackhole" in low:
        name_rank = 1
    elif "cable in 16ch" in low:
        name_rank = 2
    elif "vb-audio point" in low:
        name_rank = 4
    else:
        name_rank = 3
    api_rank = _HOST_API_PRIORITY.get(api, 3)
    return (name_rank, api_rank, int(dev.get("index") or 0))


def list_output_devices() -> list[dict]:
    """Return available Windows/system audio output devices via PyAudio."""
    try:
        import pyaudio
    except Exception:
        return []
    pa = pyaudio.PyAudio()
    devices: list[dict] = []
    try:
        for i in range(pa.get_device_count()):
            try:
                info = pa.get_device_info_by_index(i)
            except Exception:
                continue
            max_out = int(info.get("maxOutputChannels") or 0)
            if max_out <= 0:
                continue
            name = str(info.get("name") or "").strip()
            low = name.lower()
            is_virtual = any(h in low for h in _VIRTUAL_CABLE_HINTS)
            try:
                host_api = str(pa.get_host_api_info_by_index(info.get("hostApi", 0)).get("name") or "").strip()
            except Exception:
                host_api = ""
            devices.append(
                {
                    "index": i,
                    "name": name,
                    "channels": min(2, max_out),
                    "sample_rate": int(info.get("defaultSampleRate") or 44100),
                    "is_virtual": is_virtual,
                    "host_api": host_api,
                }
            )
    finally:
        pa.terminate()
    return devices


def find_call_output_device(preferred: str = "") -> dict | None:
    """Pick preferred or virtual-cable audio output device for direct call mic routing."""
    hint = (preferred or os.getenv("CALL_AUDIO_OUTPUT_DEVICE", "")).strip().lower()
    devices = list_output_devices()
    if hint:
        matched = [dev for dev in devices if hint in dev["name"].lower()]
        if matched:
            return min(matched, key=_virtual_device_rank)
    virtual = [dev for dev in devices if dev.get("is_virtual")]
    if virtual:
        return min(virtual, key=_virtual_device_rank)
    return None


def _decode_audio_pcm(mp3_path: str, rate: int = 44100, channels: int = 2) -> bytes:
    """Decode MP3/audio file into raw signed 16-bit PCM bytes using PyAV (no external ffmpeg needed)."""
    import av

    layout = "stereo" if channels >= 2 else "mono"
    chunks: list[bytes] = []
    with av.open(mp3_path) as container:
        resampler = av.AudioResampler(format="s16", layout=layout, rate=rate)
        for frame in container.decode(audio=0):
            for out_frame in resampler.resample(frame):
                chunks.append(out_frame.to_ndarray().tobytes())
        for out_frame in resampler.resample(None):
            chunks.append(out_frame.to_ndarray().tobytes())
    return b"".join(chunks)


def play_audio_to_device(
    mp3_path: str,
    device: dict | None = None,
    stop_event=None,
) -> dict:
    """Play an MP3 file to a specific PyAudio output device (or system default speakers)."""
    import pyaudio

    rate = int((device or {}).get("sample_rate") or 44100)
    channels = int((device or {}).get("channels") or 2)
    channels = 2 if channels >= 2 else 1
    dev_index = device["index"] if device is not None else None
    dev_name = str((device or {}).get("name") or "Default Speakers")

    pcm = _decode_audio_pcm(mp3_path, rate=rate, channels=channels)
    frame_bytes = channels * 2  # int16
    total_frames = len(pcm) // frame_bytes if frame_bytes else 0
    duration_s = round(total_frames / float(rate), 2) if rate else 0.0
    if not pcm or total_frames == 0:
        raise RuntimeError("Decoded TTS audio is empty.")
    try:
        import numpy as np

        arr = np.frombuffer(pcm, dtype=np.int16)
        peak = int(np.max(np.abs(arr))) if arr.size else 0
        rms = round(float(np.sqrt(np.mean(arr.astype(np.float64) ** 2))), 1) if arr.size else 0.0
    except Exception:
        peak = -1
        rms = -1.0
    if peak == 0:
        raise RuntimeError("Decoded TTS audio is completely silent (peak=0).")

    pa = pyaudio.PyAudio()
    stream = None
    try:
        open_kwargs = {
            "format": pyaudio.paInt16,
            "channels": channels,
            "rate": rate,
            "output": True,
        }
        if dev_index is not None:
            open_kwargs["output_device_index"] = dev_index
        stream = pa.open(**open_kwargs)

        chunk_bytes = 4096 * frame_bytes
        for offset in range(0, len(pcm), chunk_bytes):
            if stop_event is not None and stop_event.is_set():
                raise InterruptedError("Stopped by user.")
            stream.write(pcm[offset : offset + chunk_bytes])
        _wait_interruptible(0.25, stop_event)
    finally:
        if stream is not None:
            try:
                stream.stop_stream()
                stream.close()
            except Exception:
                pass
        pa.terminate()

    return {
        "device": dev_name,
        "host_api": str((device or {}).get("host_api") or ""),
        "mode": "virtual_cable" if (device and device.get("is_virtual")) else "speakers",
        "duration_s": duration_s,
        "peak": peak,
        "rms": rms,
    }


def _wait_interruptible(seconds: float, stop_event=None) -> None:
    if seconds <= 0:
        return
    if stop_event is not None:
        if stop_event.wait(timeout=seconds):
            raise InterruptedError("Stopped by user.")
    else:
        time.sleep(seconds)


_CALL_TIMER_RE = re.compile(r"^\s*(\d{1,2}:\d{2}(?::\d{2})?)\s*$")
_CALL_ENDED_RE = re.compile(
    r"\b(?:no answer|call ended|ended|declined|call declined|busy|unavailable|couldn'?t connect|call failed|disconnected)\b",
    re.IGNORECASE,
)
_CALL_RINGING_RE = re.compile(
    r"\b(?:calling|ringing|connecting|dialing|dialling|reconnecting)\b",
    re.IGNORECASE,
)
_CALL_CONTROL_RE = re.compile(
    r"^(?:end call|leave call|hang up|mute|unmute|mute microphone|unmute microphone|speaker|audio|add participant|add people|add to call|share screen|turn on camera|turn off camera|video)$",
    re.IGNORECASE,
)


def classify_whatsapp_call_texts(texts: list[str], title: str = "") -> dict:
    """Classify a single WhatsApp window's UIA texts into call state without confusing chat timestamps."""
    cleaned = [str(t or "").strip() for t in texts if str(t or "").strip()]
    low_title = str(title or "").lower()
    has_call_control = any(_CALL_CONTROL_RE.match(t) for t in cleaned)
    has_ringing = any(_CALL_RINGING_RE.search(t) for t in cleaned) or any(
        k in low_title for k in ("calling", "ringing", "connecting")
    )
    ended_matches = [t for t in cleaned if _CALL_ENDED_RE.search(t)]
    timers = [m.group(1) for t in cleaned for m in [_CALL_TIMER_RE.match(t)] if m]
    is_dedicated_call_win = any(k in low_title for k in ("voice call", "video call", "whatsapp call"))
    in_call_context = is_dedicated_call_win or has_call_control or has_ringing

    if ended_matches and (in_call_context or any("no answer" in e.lower() or "call ended" in e.lower() or "declined" in e.lower() for e in ended_matches)):
        return {"state": "ended", "timer": "", "detail": ended_matches[0], "has_call_ui": True}
    if in_call_context and timers and not has_ringing:
        return {"state": "timer_visible", "timer": timers[0], "detail": f"timer={timers[0]}", "has_call_ui": True}
    if has_ringing:
        return {"state": "ringing", "timer": "", "detail": "ringing", "has_call_ui": True}
    if has_call_control or is_dedicated_call_win:
        return {"state": "calling", "timer": "", "detail": "call_ui_open", "has_call_ui": True}
    return {"state": "none", "timer": "", "detail": "", "has_call_ui": False}


def detect_whatsapp_call_state() -> dict:
    """Inspect visible WhatsApp windows via fast UIA BFS and return current voice-call state."""
    try:
        import uiautomation as auto
        import win32gui
    except Exception as exc:
        return {"state": "unavailable", "timer": "", "detail": str(exc), "has_call_ui": False}

    candidates: list[tuple[int, int, str]] = []

    def _enum_cb(hwnd, _):
        try:
            if not win32gui.IsWindowVisible(hwnd):
                return True
            title = (win32gui.GetWindowText(hwnd) or "").strip()
            if not title:
                return True
            low = title.lower()
            if any(k in low for k in ("whatsapp", "voice call", "video call")):
                rect = win32gui.GetWindowRect(hwnd)
                area = max(0, rect[2] - rect[0]) * max(0, rect[3] - rect[1])
                is_dedicated = 0 if any(k in low for k in ("voice call", "video call")) else 1
                candidates.append((is_dedicated, area, title, hwnd))
        except Exception:
            pass
        return True

    try:
        win32gui.EnumWindows(_enum_cb, None)
    except Exception as exc:
        return {"state": "unavailable", "timer": "", "detail": str(exc), "has_call_ui": False}

    # Check dedicated / smaller call popup windows FIRST.
    candidates.sort(key=lambda item: (item[0], item[1]))
    best = {"state": "none", "timer": "", "detail": "", "has_call_ui": False, "window": ""}
    priority = {"timer_visible": 5, "ended": 4, "ringing": 3, "calling": 2, "none": 0}

    with auto.UIAutomationInitializerInThread(debug=False):
        for _is_ded, _area, title, hwnd in candidates:
            try:
                root = auto.ControlFromHandle(hwnd)
                if not root:
                    continue
                texts: list[str] = []
                queue = [(root, 0)]
                visited = 0
                while queue and visited < 260 and len(texts) < 200:
                    ctrl, depth = queue.pop(0)
                    visited += 1
                    try:
                        nm = (ctrl.Name or "").strip()
                        if nm and len(nm) <= 80:
                            texts.append(nm)
                    except Exception:
                        pass
                    if depth >= 8:
                        continue
                    try:
                        ctype = ctrl.ControlTypeName or ""
                        # Skip deep chat history lists on the main window
                        if _is_ded and ctype in ("ListControl", "DataGridControl") and depth >= 3:
                            continue
                        for child in ctrl.GetChildren():
                            queue.append((child, depth + 1))
                    except Exception:
                        continue
                st = classify_whatsapp_call_texts(texts, title=title)
                st["window"] = title
                if priority.get(st["state"], 0) > priority.get(best["state"], 0):
                    best = st
                if best["state"] == "timer_visible":
                    break
            except Exception:
                continue
    return best


def wait_for_call_answer(
    timeout_s: float = 45.0,
    poll_s: float = 0.4,
    stop_event=None,
) -> dict:
    """Wait hands-free until WhatsApp call timer ticks (answered), or ended/timed out."""
    deadline = time.monotonic() + max(1.0, float(timeout_s or 45.0))
    saw_call_ui = False
    missing_after_seen = 0
    first_timer = ""
    first_timer_at = 0.0

    while time.monotonic() < deadline:
        if stop_event is not None and stop_event.is_set():
            raise InterruptedError("Stopped by user.")

        st = detect_whatsapp_call_state()
        state = st.get("state") or "none"
        if state == "unavailable":
            return {"answered": False, "reason": "uia_unavailable", "detail": st.get("detail", "")}

        if st.get("has_call_ui"):
            saw_call_ui = True
            missing_after_seen = 0

        if state == "ended":
            return {"answered": False, "reason": "call_ended", "detail": st.get("detail", "")}

        if state == "timer_visible":
            timer_val = str(st.get("timer") or "")
            if not first_timer:
                first_timer = timer_val
                first_timer_at = time.monotonic()
            elif timer_val != first_timer:
                return {
                    "answered": True,
                    "reason": "timer_ticked",
                    "timer": timer_val,
                    "window": st.get("window", ""),
                }
            elif time.monotonic() - first_timer_at >= 1.6 and timer_val.startswith(("0:", "00:")):
                return {
                    "answered": True,
                    "reason": "timer_active",
                    "timer": timer_val,
                    "window": st.get("window", ""),
                }
        else:
            first_timer = ""
            if saw_call_ui and state == "none":
                missing_after_seen += 1
                if missing_after_seen >= 4:
                    return {
                        "answered": False,
                        "reason": "call_window_closed",
                        "detail": "Call window closed before answer.",
                    }

        _wait_interruptible(poll_s, stop_event)

    return {
        "answered": False,
        "reason": "timeout",
        "detail": f"No active call timer detected within {int(timeout_s)}s (saw_call_ui={saw_call_ui}).",
    }


async def speak_to_call_async(
    text: str,
    lang: str = "en",
    repeat: int = 1,
    wait_before_s: float = 0.0,
    device_hint: str = "",
    wait_for_answer: bool = False,
    answer_timeout_s: float = 45.0,
    stop_event=None,
) -> dict:
    """Synthesize TTS and output it into an active call (virtual cable if available, else speakers)."""
    import asyncio

    clean = str(text or "").strip()
    if not clean:
        raise ValueError("Text to speak is empty.")
    repeats = max(1, min(3, int(repeat or 1)))
    delay_s = max(0.0, min(30.0, float(wait_before_s or 0.0)))

    with tempfile.NamedTemporaryFile(delete=False, suffix=".mp3") as tmp:
        tmp_path = tmp.name
    try:
        # Pre-synthesize BEFORE waiting so speech starts instantly when answered!
        await speak(clean, lang=lang, out=tmp_path)
        answer_info = None
        if wait_for_answer:
            answer_info = await asyncio.to_thread(
                wait_for_call_answer,
                answer_timeout_s,
                0.4,
                stop_event,
            )
            if not answer_info.get("answered"):
                return {
                    "skipped": True,
                    "answered": False,
                    "reason": answer_info.get("reason", "not_answered"),
                    "detail": answer_info.get("detail", ""),
                }
            # Brief pause after answer so caller brings phone to ear
            await asyncio.to_thread(_wait_interruptible, 0.6, stop_event)
        elif delay_s > 0:
            await asyncio.to_thread(_wait_interruptible, delay_s, stop_event)

        target_dev = await asyncio.to_thread(find_call_output_device, device_hint)
        last_info = {"device": "Default Speakers", "mode": "speakers", "duration_s": 0.0}
        for i in range(repeats):
            if stop_event is not None and stop_event.is_set():
                raise InterruptedError("Stopped by user.")
            last_info = await asyncio.to_thread(play_audio_to_device, tmp_path, target_dev, stop_event)
            if i + 1 < repeats:
                await asyncio.to_thread(_wait_interruptible, 1.0, stop_event)
        last_info["repeat"] = repeats
        if answer_info is not None:
            last_info["answered"] = True
            last_info["answer_reason"] = answer_info.get("reason", "")
            last_info["answer_timer"] = answer_info.get("timer", "")
        return last_info
    finally:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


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
