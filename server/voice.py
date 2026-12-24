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


class _VirtualCaptureMeter:
    """Poll Windows Core Audio peak meter on the virtual capture endpoint (e.g. 'CABLE Output').

    Windows reports peak > 0 ONLY while a call app (like WhatsApp) is actively reading audio
    from that microphone, so 0.0 proves the call app is NOT listening to CABLE Output.
    """

    def __init__(self, hint: str = "cable output") -> None:
        self._hint = str(hint or "cable output").strip().lower()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.peak: float | None = None
        self.matched_device: str = ""

    def start(self) -> None:
        if os.name != "nt":
            return
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> float | None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
        return None if self.peak is None else round(float(self.peak), 4)

    def _run(self) -> None:
        try:
            import comtypes
            from comtypes import CLSCTX_ALL, COMMETHOD, GUID, HRESULT, IUnknown
            from ctypes import POINTER, byref, c_float, c_int, c_uint, c_void_p, c_wchar_p
            from ctypes.wintypes import DWORD

            class PROPERTYKEY(comtypes.Structure):
                _fields_ = [("fmtid", GUID), ("pid", DWORD)]

            class PROPVARIANT(comtypes.Structure):
                _fields_ = [
                    ("vt", comtypes.c_ushort),
                    ("r1", comtypes.c_ushort),
                    ("r2", comtypes.c_ushort),
                    ("r3", comtypes.c_ushort),
                    ("pwszVal", c_wchar_p),
                    ("pad", comtypes.c_uint64),
                ]

            class IPropertyStore(IUnknown):
                _iid_ = GUID("{886d8eeb-8cf2-4446-8d02-cdba1dbdcf99}")
                _methods_ = [
                    COMMETHOD([], HRESULT, "GetCount", (["out"], POINTER(DWORD), "cProps")),
                    COMMETHOD([], HRESULT, "GetAt", (["in"], DWORD, "iProp"), (["out"], POINTER(PROPERTYKEY), "pkey")),
                    COMMETHOD([], HRESULT, "GetValue", (["in"], POINTER(PROPERTYKEY), "key"), (["out"], POINTER(PROPVARIANT), "pv")),
                ]

            class IAudioMeterInformation(IUnknown):
                _iid_ = GUID("{C02216F6-8C67-4B5B-9D00-D008E73E0064}")
                _methods_ = [
                    COMMETHOD([], HRESULT, "GetPeakValue", (["out"], POINTER(c_float), "pfPeak")),
                ]

            class IMMDevice(IUnknown):
                _iid_ = GUID("{D666063F-1587-4E43-81F1-B948E807363F}")
                _methods_ = [
                    COMMETHOD([], HRESULT, "Activate", (["in"], POINTER(GUID), "iid"), (["in"], DWORD, "dwClsCtx"), (["in"], c_void_p, "p"), (["out"], POINTER(POINTER(IUnknown)), "pp")),
                    COMMETHOD([], HRESULT, "OpenPropertyStore", (["in"], DWORD, "stgmAccess"), (["out"], POINTER(POINTER(IPropertyStore)), "pp")),
                    COMMETHOD([], HRESULT, "GetId", (["out"], POINTER(c_wchar_p), "ppstrId")),
                    COMMETHOD([], HRESULT, "GetState", (["out"], POINTER(DWORD), "pdwState")),
                ]

            class IMMDeviceCollection(IUnknown):
                _iid_ = GUID("{0BD7A1BE-7A1A-44DB-8397-CC5392387B5E}")
                _methods_ = [
                    COMMETHOD([], HRESULT, "GetCount", (["out"], POINTER(c_uint), "pcDevices")),
                    COMMETHOD([], HRESULT, "Item", (["in"], c_uint, "nDevice"), (["out"], POINTER(POINTER(IMMDevice)), "ppDevice")),
                ]

            class IMMDeviceEnumerator(IUnknown):
                _iid_ = GUID("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
                _methods_ = [
                    COMMETHOD([], HRESULT, "EnumAudioEndpoints", (["in"], c_int, "dataFlow"), (["in"], DWORD, "dwStateMask"), (["out"], POINTER(POINTER(IMMDeviceCollection)), "ppDevices")),
                    COMMETHOD([], HRESULT, "GetDefaultAudioEndpoint", (["in"], c_int, "dataFlow"), (["in"], c_int, "role"), (["out"], POINTER(POINTER(IMMDevice)), "pp")),
                ]

            comtypes.CoInitialize()
            try:
                enum = comtypes.CoCreateInstance(
                    GUID("{BCDE0395-E52F-467C-8E3D-C4579291692E}"),
                    IMMDeviceEnumerator,
                    CLSCTX_ALL,
                )
                pkey_friendly = PROPERTYKEY(GUID("{a45c254e-df1c-4efd-8020-67d146a850e0}"), 14)
                col = enum.EnumAudioEndpoints(1, 1)  # eCapture, DEVICE_STATE_ACTIVE
                meter = None
                for i in range(col.GetCount()):
                    dev = col.Item(i)
                    ps = dev.OpenPropertyStore(0)
                    name = str(ps.GetValue(byref(pkey_friendly)).pwszVal or "")
                    if self._hint in name.lower():
                        meter = dev.Activate(
                            byref(IAudioMeterInformation._iid_), CLSCTX_ALL, None
                        ).QueryInterface(IAudioMeterInformation)
                        self.matched_device = name
                        break
                if meter is None:
                    return
                self.peak = 0.0
                while not self._stop.is_set():
                    try:
                        val = float(meter.GetPeakValue())
                        if val > self.peak:
                            self.peak = val
                    except Exception:
                        pass
                    self._stop.wait(0.04)
            finally:
                try:
                    comtypes.CoUninitialize()
                except Exception:
                    pass
        except Exception:
            return


def check_whatsapp_mic_muted() -> bool | None:
    """Return True if WhatsApp's native Voice call popup MicMuteButton is toggled ON (muted), else False/None."""
    if os.name != "nt":
        return None
    try:
        import uiautomation as auto
        import win32gui

        call_hwnds: list[int] = []

        def _cb(hwnd, _):
            try:
                if win32gui.IsWindowVisible(hwnd):
                    t = (win32gui.GetWindowText(hwnd) or "").strip().lower()
                    if any(k in t for k in ("voice call", "video call", "audio call")):
                        call_hwnds.append(hwnd)
            except Exception:
                pass
            return True

        win32gui.EnumWindows(_cb, None)
        if not call_hwnds:
            return None
        with auto.UIAutomationInitializerInThread(debug=False):
            for hwnd in call_hwnds:
                root = auto.ControlFromHandle(hwnd)
                if not root:
                    continue
                btn = root.CheckBoxControl(AutomationId="MicMuteButton")
                if not btn.Exists(0.1, 0.02):
                    btn = root.CheckBoxControl(Name="Mute microphone")
                if btn.Exists(0.1, 0.02):
                    try:
                        tp = btn.GetTogglePattern()
                        if tp is not None:
                            return int(tp.ToggleState) == 1
                    except Exception:
                        pass
    except Exception:
        return None
    return None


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

    is_virtual = bool(device and device.get("is_virtual"))
    cap_meter = _VirtualCaptureMeter("cable output") if is_virtual else None
    pa = pyaudio.PyAudio()
    stream = None
    capture_peak = None
    try:
        if cap_meter is not None:
            cap_meter.start()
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
        if cap_meter is not None:
            capture_peak = cap_meter.stop()
        if stream is not None:
            try:
                stream.stop_stream()
                stream.close()
            except Exception:
                pass
        pa.terminate()

    out_info = {
        "device": dev_name,
        "host_api": str((device or {}).get("host_api") or ""),
        "mode": "virtual_cable" if is_virtual else "speakers",
        "duration_s": duration_s,
        "peak": peak,
        "rms": rms,
    }
    if capture_peak is not None:
        out_info["capture_meter_peak"] = capture_peak
    return out_info


def _wait_interruptible(seconds: float, stop_event=None) -> None:
    if seconds <= 0:
        return
    if stop_event is not None:
        if stop_event.wait(timeout=seconds):
            raise InterruptedError("Stopped by user.")
    else:
        time.sleep(seconds)


_CALL_TIMER_RE = re.compile(r"^\s*(\d{1,2}:\d{2}(?::\d{2})?)\s*$")
_IN_CALL_BADGE_RE = re.compile(
    r"(?:\b(?:voice|video|audio)\s+call\s*[•·\-]\s*in\s+call\b|^\s*[•·\-]\s*in\s+call\s*$)",
    re.IGNORECASE,
)
_CALL_WARNING_IGNORE_RE = re.compile(
    r"\b(?:microphone|mic|camera|speaker|speakers|audio\s+device|troubleshoot|permission|settings|headset)\b",
    re.IGNORECASE,
)
_CALL_ENDED_RE = re.compile(
    r"(?:\b(?:no\s+answer|not\s+answered|call\s+ended|call\s+declined|declined|couldn'?t\s+connect|"
    r"call\s+failed|line\s+busy|user\s+busy|is\s+busy|call\s+disconnected|disconnected)\b"
    r"|^\s*(?:ended|busy|unavailable)\s*$)",
    re.IGNORECASE,
)
_CALL_RINGING_RE = re.compile(
    r"\b(?:calling|ringing|connecting|dialing|dialling|reconnecting)\b",
    re.IGNORECASE,
)
_CALL_CONTROL_RE = re.compile(
    r"^(?:end call|end voice call|end video call|leave call|hang up|mute|unmute|mute microphone|unmute microphone|speaker|audio|add participant|add people|add to call|share screen|turn on camera|turn off camera|start video|stop video|video)$",
    re.IGNORECASE,
)


def classify_whatsapp_call_texts(texts: list[str], title: str = "") -> dict:
    """Classify a single WhatsApp window's UIA texts into call state without confusing chat timestamps or warnings."""
    cleaned = [str(t or "").strip() for t in texts if str(t or "").strip()]
    low_title = str(title or "").lower()

    # Live "Voice call • In call" badge (exposed in WhatsApp Desktop's Chat list when native call popup omits timer text).
    for t in cleaned:
        if _IN_CALL_BADGE_RE.search(t):
            return {"state": "in_call", "timer": "", "detail": t[:80], "has_call_ui": True}

    has_call_control = any(_CALL_CONTROL_RE.match(t) for t in cleaned)
    has_ringing = any(_CALL_RINGING_RE.search(t) for t in cleaned) or any(
        k in low_title for k in ("calling", "ringing", "connecting")
    )
    # Ignore device/microphone warnings (e.g. "Your microphone is unavailable. Click to troubleshoot") — NOT call_ended!
    ended_matches = [
        t for t in cleaned if not _CALL_WARNING_IGNORE_RE.search(t) and _CALL_ENDED_RE.search(t)
    ]
    timers = [m.group(1) for t in cleaned for m in [_CALL_TIMER_RE.match(t)] if m]
    is_dedicated_call_win = any(k in low_title for k in ("voice call", "video call", "audio call", "whatsapp call"))
    in_call_context = is_dedicated_call_win or has_call_control or has_ringing

    if ended_matches and (
        in_call_context
        or any(
            k in e.lower()
            for e in ended_matches
            for k in ("no answer", "call ended", "declined", "couldn't connect", "call failed")
        )
    ):
        return {"state": "ended", "timer": "", "detail": ended_matches[0], "has_call_ui": True}
    if in_call_context and timers and not has_ringing:
        return {"state": "timer_visible", "timer": timers[0], "detail": f"timer={timers[0]}", "has_call_ui": True}
    if has_ringing:
        return {"state": "ringing", "timer": "", "detail": "ringing", "has_call_ui": True}
    if has_call_control or is_dedicated_call_win:
        return {"state": "calling", "timer": "", "detail": "call_ui_open", "has_call_ui": True}
    return {"state": "none", "timer": "", "detail": "", "has_call_ui": False}


def _walk_call_texts(
    root_ctrl,
    *,
    skip_lists: bool,
    max_depth: int = 28,
    max_visited: int = 1600,
    max_texts: int = 350,
    timeout_s: float = 0.8,
) -> list[str]:
    """Fast BFS text collector tuned for deep WebView2 / WinUI WhatsApp call trees.

    When skip_lists=True (main WhatsApp window), skips deep chat history items to prevent
    false matches on old timestamps, while still surfacing live 'Voice call • In call' badges.
    """
    texts: list[str] = []
    seen_texts: set[str] = set()
    queue = [(root_ctrl, 0)]
    visited = 0
    deadline = time.monotonic() + max(0.1, float(timeout_s))
    while queue and visited < max_visited and len(texts) < max_texts and time.monotonic() < deadline:
        ctrl, depth = queue.pop(0)
        visited += 1
        try:
            nm = (ctrl.Name or "").strip()
            if nm and len(nm) <= 80 and nm not in seen_texts:
                seen_texts.add(nm)
                texts.append(nm)
        except Exception:
            pass
        if depth >= max_depth:
            continue
        try:
            ctype = ctrl.ControlTypeName or ""
            # On the main WhatsApp window, peek ONLY the top of Chat list for live '• In call' badges.
            if skip_lists and ctype in ("ListControl", "DataGridControl") and depth >= 2:
                try:
                    for row in (ctrl.GetChildren() or [])[:12]:
                        rnm = (row.Name or "").strip()
                        if rnm and _IN_CALL_BADGE_RE.search(rnm) and rnm not in seen_texts:
                            seen_texts.add(rnm)
                            texts.append(rnm)
                except Exception:
                    pass
                continue
            for child in ctrl.GetChildren():
                queue.append((child, depth + 1))
        except Exception:
            continue
    return texts


def detect_whatsapp_call_state() -> dict:
    """Inspect visible WhatsApp windows (including WebView2 RootWebArea) and return voice-call state."""
    try:
        import uiautomation as auto
        import win32gui
        import win32process
    except Exception as exc:
        return {"state": "unavailable", "timer": "", "detail": str(exc), "has_call_ui": False}

    visible_windows: list[tuple[int, str, int, int]] = []
    whatsapp_pids: set[int] = set()

    def _enum_cb(hwnd, _):
        try:
            if not win32gui.IsWindowVisible(hwnd):
                return True
            title = (win32gui.GetWindowText(hwnd) or "").strip()
            if not title:
                return True
            rect = win32gui.GetWindowRect(hwnd)
            area = max(0, rect[2] - rect[0]) * max(0, rect[3] - rect[1])
            try:
                _tid, pid = win32process.GetWindowThreadProcessId(hwnd)
            except Exception:
                pid = 0
            low = title.lower()
            if "whatsapp" in low and pid:
                whatsapp_pids.add(int(pid))
            visible_windows.append((hwnd, title, area, int(pid)))
        except Exception:
            pass
        return True

    try:
        win32gui.EnumWindows(_enum_cb, None)
    except Exception as exc:
        return {"state": "unavailable", "timer": "", "detail": str(exc), "has_call_ui": False}

    candidates: list[tuple[int, int, str, int]] = []
    for hwnd, title, area, pid in visible_windows:
        low = title.lower()
        title_is_call = any(k in low for k in ("voice call", "video call", "audio call"))
        title_is_wa = "whatsapp" in low
        same_wa_pid = pid in whatsapp_pids if pid else False
        if title_is_call or title_is_wa or same_wa_pid:
            # Prefer dedicated call popup windows (either titled "Voice call" or a non-"WhatsApp" popup sharing WhatsApp's PID).
            is_dedicated = 0 if (title_is_call or (same_wa_pid and not title_is_wa)) else 1
            candidates.append((is_dedicated, area, title, hwnd))

    # Check dedicated / smaller call popup windows FIRST.
    candidates.sort(key=lambda item: (item[0], item[1]))
    best = {"state": "none", "timer": "", "detail": "", "has_call_ui": False, "window": ""}
    priority = {"in_call": 6, "timer_visible": 5, "ended": 4, "ringing": 3, "calling": 2, "none": 0}
    walked_web_area = False

    with auto.UIAutomationInitializerInThread(debug=False):
        for is_ded, _area, title, hwnd in candidates:
            try:
                root = auto.ControlFromHandle(hwnd)
                if not root:
                    continue
                skip_lists = bool(is_ded)
                # WhatsApp Desktop (WebView2) places all controls inside RootWebArea (depth 14-31 from HWND).
                texts: list[str] = []
                try:
                    web_root = root.DocumentControl(AutomationId="RootWebArea")
                    if web_root.Exists(0.08, 0.02):
                        if is_ded and walked_web_area:
                            continue
                        walked_web_area = True
                        texts = _walk_call_texts(
                            web_root,
                            skip_lists=skip_lists,
                            max_depth=28,
                            max_visited=1600,
                            max_texts=350,
                            timeout_s=0.8,
                        )
                except Exception:
                    pass
                # Also walk from HWND root if RootWebArea was absent or yielded nothing (native WinUI call UI).
                if not texts:
                    texts = _walk_call_texts(
                        root,
                        skip_lists=skip_lists,
                        max_depth=24,
                        max_visited=1200,
                        max_texts=300,
                        timeout_s=0.8,
                    )
                st = classify_whatsapp_call_texts(texts, title=title)
                st["window"] = title
                if priority.get(st["state"], 0) > priority.get(best["state"], 0):
                    best = st
                if best["state"] in ("in_call", "timer_visible"):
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

        if state == "in_call":
            return {
                "answered": True,
                "reason": "in_call_badge",
                "timer": st.get("timer") or "in_call",
                "window": st.get("window", ""),
            }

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
        waited_s = None
        if wait_for_answer:
            t_wait = time.monotonic()
            answer_info = await asyncio.to_thread(
                wait_for_call_answer,
                answer_timeout_s,
                0.4,
                stop_event,
            )
            waited_s = round(time.monotonic() - t_wait, 2)
            if not answer_info.get("answered"):
                return {
                    "skipped": True,
                    "answered": False,
                    "reason": answer_info.get("reason", "not_answered"),
                    "detail": answer_info.get("detail", ""),
                    "waited_s": waited_s,
                }
            # Allow WhatsApp WebRTC audio channel to stabilize & caller to bring phone to ear
            await asyncio.to_thread(_wait_interruptible, 1.0, stop_event)
        elif delay_s > 0:
            await asyncio.to_thread(_wait_interruptible, delay_s, stop_event)

        mic_muted = await asyncio.to_thread(check_whatsapp_mic_muted)
        target_dev = await asyncio.to_thread(find_call_output_device, device_hint)
        last_info = {"device": "Default Speakers", "mode": "speakers", "duration_s": 0.0}
        played_repeats = 0
        partial_hangup = False
        best_capture_peak = None
        for i in range(repeats):
            if stop_event is not None and stop_event.is_set():
                raise InterruptedError("Stopped by user.")
            if i > 0 and wait_for_answer:
                cur_state = await asyncio.to_thread(detect_whatsapp_call_state)
                if cur_state.get("state") == "ended":
                    partial_hangup = True
                    break
            last_info = await asyncio.to_thread(play_audio_to_device, tmp_path, target_dev, stop_event)
            if last_info.get("capture_meter_peak") is not None:
                cp = float(last_info["capture_meter_peak"])
                best_capture_peak = cp if best_capture_peak is None else max(best_capture_peak, cp)
            played_repeats += 1
            if i + 1 < repeats:
                await asyncio.to_thread(_wait_interruptible, 1.0, stop_event)
        last_info["repeat"] = repeats
        last_info["played_repeats"] = played_repeats
        if best_capture_peak is not None:
            last_info["capture_meter_peak"] = round(best_capture_peak, 4)
        if mic_muted is not None:
            last_info["mic_muted"] = mic_muted
        if waited_s is not None:
            last_info["waited_s"] = waited_s
        if partial_hangup:
            last_info["partial_hangup"] = True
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
