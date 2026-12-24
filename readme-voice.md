# Jessi Voice Call Message Logic (`speak_to_call`)

This document describes **only** how Jessi places a WhatsApp Desktop voice call, detects when the caller actually answers, and speaks a message directly into the call microphone using neural TTS + VB-Audio Virtual Cable.

---

## 1. End-to-End Flow

```mermaid
flowchart TD
    A["User command (English / Hinglish / Hindi / Gujarati)"] --> B["LLM opens WhatsApp Desktop & searches exact 1:1 contact"]
    B --> C["LLM clicks real 'Voice call' button (ui_click)"]
    C --> D["Server sets call_button_clicked = True"]
    D --> E["LLM calls speak_to_call(text, repeat=2)"]
    E --> F{"call_button_clicked?"}
    F -- "No (and call_intent=True)" --> G["BLOCKED: no active call"]
    F -- "Yes" --> H["Pre-synthesize neural TTS MP3 via edge-tts"]
    H --> I["wait_for_call_answer() polls WhatsApp UIA"]
    I -- "ended / closed / timeout" --> J["Skip speech, reset call_button_clicked=False, report honestly"]
    I -- "in_call badge OR timer ticked" --> K["Wait 1.0s for WebRTC audio to stabilize"]
    K --> L["Check MicMuteButton (ToggleState)"]
    L --> M["Play PCM (48kHz s16 stereo) to CABLE Input (WASAPI)"]
    M --> N["Simultaneously poll CABLE Output peak meter (Core Audio)"]
    N --> O{"capture_meter_peak >= 0.005 AND not muted?"}
    O -- "No" --> P["ERROR / WARNING: caller did NOT hear audio"]
    O -- "Yes" --> Q["Re-check call state before repeat #2, finish & report exact metrics"]
```

> **Note:** Jessi is explicitly designed for **live Voice Calls** (`speak_to_call`), **not** recorded WhatsApp Voice Notes.

---

## 2. Files Involved

| File | Responsibility |
| --- | --- |
| [server/voice.py](file:///C:/Users/gautam/OneDrive/Desktop/Jessi/server/voice.py) | Neural TTS (`speak`), audio device discovery (`find_call_output_device`), MP3→PCM decode (`_decode_audio_pcm`), playback (`play_audio_to_device`), WhatsApp call-state detection (`detect_whatsapp_call_state`, `classify_whatsapp_call_texts`, `wait_for_call_answer`), Core Audio capture meter (`_VirtualCaptureMeter`), mic-mute check (`check_whatsapp_mic_muted`), orchestrator (`speak_to_call_async`). |
| [server/main.py](file:///C:/Users/gautam/OneDrive/Desktop/Jessi/server/main.py) | Tracks `call_intent`, `call_button_clicked`, `call_confirmed_by_user`; gates `speak_to_call`; always forces `wait_for_answer=True` when `call_button_clicked` and not manually confirmed; resets flags after unanswered/closed calls; logs metrics and exposes `GET /audio/devices`. |
| [server/tools.py](file:///C:/Users/gautam/OneDrive/Desktop/Jessi/server/tools.py) | Defines the `speak_to_call` LLM tool schema; improves `ui_get_tree` (`auto_id=`) and `element_id` error hints so string AutomationIds like `_r_s_` are not mistakenly passed as numeric screenshot marks. |
| [server/brain.py](file:///C:/Users/gautam/OneDrive/Desktop/Jessi/server/brain.py) | System prompt `OUTGOING CALL + SPEAK` rules (WhatsApp Desktop only, verify contact, click real `Voice call`, speak in third person on Gautam's behalf, never retry on closed calls, never claim delivery without proof). |

---

## 3. Audio Routing Pipeline

```text
edge-tts (Neerja / Swara / Dhwani)
   └─► Temp MP3 file (cached in memory up to 32 entries)
        └─► PyAV AudioResampler (s16, stereo, device sample rate — 48000 Hz)
             └─► PyAudio output stream
                  └─► CABLE Input (VB-Audio Virtual Cable) [Windows WASAPI, 48kHz, 2ch]
                       └─► VB-Audio Virtual Cable internal loopback
                            └─► CABLE Output (VB-Audio Virtual Cable) [WhatsApp Microphone]
                                 └─► Remote caller hears Jessi's voice
```

### Voices (`VOICES` in `server/voice.py`)
- English (`en`): `en-IN-NeerjaNeural`
- Hindi (`hi`, Devanagari auto-detected): `hi-IN-SwaraNeural`
- Gujarati (`gu`, Gujarati script auto-detected): `gu-IN-DhwaniNeural`

### Virtual Device Ranking (`_virtual_device_rank` + `find_call_output_device`)
Matches output devices against hints: `cable input`, `vb-audio`, `virtual cable`, `voicemeeter input`, `voicemeeter aux input`, `blackhole`.

Priority order:
1. Device name: standard `CABLE Input` (excluding `16ch`) > `Voicemeeter Input` / `BlackHole` > `CABLE In 16ch` > `VB-Audio Point`.
2. Host API: `Windows WASAPI` (0) > `Windows DirectSound` (1) > `MME` (2) > `Windows WDM-KS` (4).
3. Optional override via env var `CALL_AUDIO_OUTPUT_DEVICE`.
4. Fallback: if no virtual cable is found, plays through system default speakers (`mode=speakers_fallback`).

### Silence / Integrity Check
Before playback, `play_audio_to_device()` computes PCM `peak` and `rms` with NumPy. If the decoded audio is empty or `peak == 0`, playback raises an error instead of sending silence.

---

## 4. Call Intent, Guardrails & Hands-Free Wait

In [server/main.py](file:///C:/Users/gautam/OneDrive/Desktop/Jessi/server/main.py):

- **`call_intent` regex** (catches English + Hinglish voice-call commands):
  ```python
  r"\b(?:call|calling|phone|ring|dial|bolna|bolo|batana|batao|sunao|awaaz|awaz)\b"
  r"|\b(?:your|tumari|tumhari|apni)\s+voice\b|\bvoice\s+(?:me|mein)\b"
  ```
- **No call button clicked → blocked:**
  If `call_intent` is `True` and `call_button_clicked` is `False`, `speak_to_call` returns `BLOCKED` immediately without playing audio.
- **Clicking `Voice call` sets `call_button_clicked = True`:**
  Triggered only when `ui_click` succeeds on a target matching `\b(?:voice|audio)\s+call\b|\bstart\s+call\b|\bcall\s+button\b`.
- **Always wait for answer (`auto_wait`):**
  ```python
  auto_wait = bool(call_button_clicked and not call_confirmed_by_user)
  ```
  Whenever Jessi clicked `Voice call` in the current turn (regardless of language), `speak_to_call_async` is called with `wait_for_answer=True` and `answer_timeout_s=45.0`.
- **No retry on dead calls:**
  If `speak_to_call_async` returns `skipped=True` (`call_ended`, `call_window_closed`, or `timeout`), `call_button_clicked` and `call_confirmed_by_user` are reset to `False` so any retry `speak_to_call` on the closed call is immediately `BLOCKED`.
- **Honest reporting:**
  - `answered=<timer|in_call>` when answer was detected.
  - `answer_verified=no` when answer detection did not run.
  - `partial_hangup` if the call ended before repeat #2.
  - `mic_muted=True` triggers an explicit `WARNING` and error status.
  - `capture_meter_peak < 0.005` on `virtual_cable` triggers an explicit `WARNING` and error status (`speak_to_call_no_capture`).

---

## 5. WhatsApp Desktop Call State Detection

WhatsApp Desktop uses a **hybrid WinUI + WebView2** architecture:
- Main window (`WhatsApp`): WebView2 (`RootWebArea` at depth 8; actual controls at depth **14–31**).
- Dedicated call popup (`Voice call`): native WinUI window (`WinUIDesktopWin32WindowClass`) whose `TextBlock` often omits the timer text from UIA `Name`.

### How `detect_whatsapp_call_state()` handles both
1. Enumerates visible windows matching title keywords (`whatsapp`, `voice call`, `video call`, `audio call`) **or** sharing the same PID as `WhatsApp.Root.exe`.
2. Checks dedicated/smaller popup windows first.
3. Jumps directly into `DocumentControl(AutomationId="RootWebArea")` (up to `max_depth=28`, `max_visited=1600`, `max_texts=350`, `timeout_s=0.8s`), skipping duplicate `RootWebArea` scans across host/child HWNDs. Falls back to HWND BFS (`max_depth=24`) for native WinUI windows.
4. On the main `WhatsApp` window (`skip_lists=True`), skips deep chat history rows to avoid matching old timestamps, **except** it peeks the top 12 rows of `Chat list` (`DataGridControl`) strictly for live **`Voice call • In call`** / **`• In call`** badges (`_IN_CALL_BADGE_RE`).

### State Priority
`in_call` (6) > `timer_visible` (5) > `ended` (4) > `ringing` (3) > `calling` (2) > `none` (0)

### False-Positive Protection (`_CALL_WARNING_IGNORE_RE` & `_CALL_ENDED_RE`)
- Warning banners mentioning `microphone`, `mic`, `camera`, `speaker`, `speakers`, `audio device`, `troubleshoot`, `permission`, `settings`, or `headset` (for example: `"Your microphone is unavailable. Click to troubleshoot"`) are **ignored** and never trigger `call_ended`.
- Only real termination phrases (`no answer`, `not answered`, `call ended`, `call declined`, `declined`, `couldn't connect`, `call failed`, `line busy`, `user busy`, `is busy`, `call disconnected`, `disconnected`, or standalone `ended`/`busy`/`unavailable`) trigger `ended`.

### Answer Trigger (`wait_for_call_answer`)
Polls every `0.4s` (up to `45.0s`):
- `state == "in_call"` → answered immediately (`reason="in_call_badge"`).
- `state == "timer_visible"` → answered once timer ticks (`reason="timer_ticked"`) or holds active on `0:`/`00:` for `>= 1.6s` (`reason="timer_active"`).
- `state == "ended"` → abort (`reason="call_ended"`).
- Call UI seen then disappears for 4 consecutive polls → abort (`reason="call_window_closed"`).
- After pickup, waits **`1.0s`** for WhatsApp WebRTC audio to stabilize before speaking.
- Before repeat #2 (and #3), re-checks `detect_whatsapp_call_state()`; if `ended`, stops early and sets `partial_hangup=True`.

---

## 6. Live Delivery Verification

### `_VirtualCaptureMeter` (`server/voice.py`)
During virtual-cable playback, a background thread polls Windows Core Audio `IAudioMeterInformation.GetPeakValue()` on the **`CABLE Output`** capture endpoint every `40ms`:
- **`capture_meter_peak > 0.0` (e.g. `~0.35–0.37`):** Confirms a call app (WhatsApp) is **actively reading audio** from `CABLE Output`.
- **`capture_meter_peak == 0.0`:** Proves **no app** is reading `CABLE Output` — caller did **not** hear the message. Server marks the step as `error`, logs `speak_to_call_no_capture`, and instructs the LLM **not** to claim delivery.

### `check_whatsapp_mic_muted()` (`server/voice.py`)
Inspects `CheckBoxControl(AutomationId="MicMuteButton")` (or `Name="Mute microphone"`) inside the native `Voice call` popup using `TogglePattern.ToggleState`:
- `True` (`ToggleState == 1`) → warns honestly that WhatsApp mic is muted.
- `False` (`ToggleState == 0`) → unmuted.
- `None` → popup/pattern unavailable.

### Diagnostic Endpoint
- `GET http://127.0.0.1:8000/audio/devices` returns all detected output devices, the selected `call_output_device`, and `virtual_cable_ready` (`true`/`false`).

---

## 7. Logs & Telemetry Fields

Each `speak_to_call` attempt logs to `jessi_memory.db` (`work_steps`) and `jessi_audit.log`:

| Field | Meaning |
| --- | --- |
| `mode` | `virtual_cable` (VB-Cable direct routing) or `speakers_fallback` |
| `peak` / `rms` | PCM signal level decoded from TTS MP3 (healthy speech ~`peak=12000–13500`, `rms=1700–2100`) |
| `capture_peak` | Windows Core Audio peak read on `CABLE Output` during playback (`> 0.05` = active listener, `0.0` = no app capturing!) |
| `wait` | Seconds spent waiting for pickup (`in_call` or timer) |
| `mic_muted` | WhatsApp `MicMuteButton` toggle state (`True`/`False`) |
| `answered` | `in_call`, live timer (`0:02`), or `answer_verified=no` |

---

## 8. Setup & Troubleshooting Checklist

1. **VB-Audio Virtual Cable installed** (driver status `OK`, `48000 Hz`, unmuted):
   - `CABLE Input (VB-Audio Virtual Cable)` (Render/OUT) — volume ~90–100%, unmuted.
   - `CABLE Output (VB-Audio Virtual Cable)` (Capture/IN) — volume 100%, unmuted.
2. **WhatsApp Desktop microphone permission** in Windows Settings → Privacy & security → Microphone → **Allow**.
3. **WhatsApp Desktop audio settings** → Settings → Video & voice → Microphone = **`CABLE Output (VB-Audio Virtual Cable)`**.
4. **In-call microphone dropdown:** Inside the live `Voice call` popup (bottom-left `[🎤 v]` arrow), confirm **`CABLE Output (VB-Audio Virtual Cable)`** is selected (not `Microphone (Realtek(R) Audio)`).
5. **If `capture_peak=0.0`:** No app is reading `CABLE Output` — re-select `CABLE Output` inside WhatsApp's in-call `[🎤 v]` dropdown (and optionally test setting Windows `Default Communications` input device if WhatsApp falls back to it).
6. **If `"Your microphone is unavailable"` appears:** Check that no other app holds `CABLE Output` in Exclusive Mode, and verify Windows Sound Settings shows `CABLE Output` active.

---

## 9. Tool Parameters (`speak_to_call`)

| Parameter | Type | Required | Description |
| --- | --- | --- | --- |
| `text` | `string` | Yes | Exact spoken message (English, Hindi, or Gujarati). |
| `lang` | `en` \| `hi` \| `gu` | No | Optional language hint (auto-detected from Unicode script if omitted). |
| `repeat` | `integer` (`1–3`) | No | How many times to speak the message (default `1`; prompt uses `2`). |
| `wait_before_s` | `number` (`0–30`) | No | Optional delay before speaking when `wait_for_answer` is not active. |

---

## 10. Related Unit Tests (`tests/test_jessi.py`)

- `test_speak_to_call_routing_and_endpoint` — device selection, `/audio/devices`, WebSocket tool execution.
- `test_speak_to_call_blocked_without_call_and_confirmation` — blocks `speak_to_call` when no `Voice call` was clicked.
- `test_hands_free_call_answer_detection_and_flow` — timer classification, ringing vs answered, hands-free flow.
- `test_webview2_deep_call_detection_and_no_retry_after_unanswered` — deep WebView2 `RootWebArea` walk (> depth 8), skips old chat rows, blocks retry after closed/unanswered call.
- `test_hinglish_voice_call_always_waits_for_answer` — Hinglish command (`"tumari voice me bolna"`) blocks without call click and forces `wait_for_answer=True` after clicking `Voice call`.
- `test_in_call_badge_and_mic_warning_not_ended` — detects `Voice call • In call` badge and ignores `"Your microphone is unavailable..."` warning banner.

---

## 11. Complete Voice-Related Source Code (Verbatim)

### 11.1 `server/voice.py` (Full File)

```python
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
```

### 11.2 `server/main.py` — Audio Endpoint & `speak_to_call` Handler

```python
@app.get("/audio/devices")
def audio_devices():
    devices = list_output_devices()
    call_dev = find_call_output_device()
    return {
        "devices": devices,
        "call_output_device": call_dev,
        "virtual_cable_ready": bool(call_dev and call_dev.get("is_virtual")),
    }
```

```python
call_intent = bool(
    re.search(
        r"\b(?:call|calling|phone|ring|dial|bolna|bolo|batana|batao|sunao|awaaz|awaz)\b"
        r"|\b(?:your|tumari|tumhari|apni)\s+voice\b|\bvoice\s+(?:me|mein)\b",
        text.lower(),
    )
)
call_button_clicked = False
call_confirmed_by_user = False
```

```python
elif name == "speak_to_call":
    call_text = str(args.get("text") or "").strip()
    call_lang = str(args.get("lang") or "en").strip() or "en"
    try:
        call_repeat = max(1, min(3, int(args.get("repeat") or 1)))
    except (TypeError, ValueError):
        call_repeat = 1
    try:
        call_wait_s = max(0.0, min(30.0, float(args.get("wait_before_s") or 0.0)))
    except (TypeError, ValueError):
        call_wait_s = 0.0
    if not call_text:
        result = "Error: 'text' is required for speak_to_call."
        c_status = "error"
    elif call_intent and not call_button_clicked:
        turn_had_error = True
        result = (
            "BLOCKED: No 'Voice call' button was clicked in this turn, so no call is active. "
            "Do NOT claim the call was placed or that the message was spoken. "
            "First open the exact 1:1 contact chat and click the real 'Voice call' button "
            "(use ui_find/ui_get_tree with name='Voice call' — never blind coordinates), "
            "or call ask_user if you cannot find it."
        )
        c_status = "blocked"
        fs_ops.audit_log(
            text,
            "speak_to_call_blocked",
            "no_call_button_clicked",
            f"len={len(call_text)}",
        )
    else:
        # ALWAYS wait for the live call timer whenever Voice call was clicked in this turn,
        # regardless of whether the user's English/Hinglish prompt contained the word "call".
        auto_wait = bool(call_button_clicked and not call_confirmed_by_user)
        if auto_wait:
            await broadcaster.send_json(
                {
                    "type": "activity",
                    "id": activity_id,
                    "status": "running",
                    "tool": name,
                    "detail": "Waiting for caller to pick up (hands-free)...",
                }
            )
        speak_kwargs = {
            "lang": call_lang,
            "repeat": call_repeat,
            "wait_before_s": call_wait_s,
            "stop_event": stop_event,
        }
        if auto_wait:
            speak_kwargs["wait_for_answer"] = True
            speak_kwargs["answer_timeout_s"] = 45.0
        info = await speak_to_call_async(call_text, **speak_kwargs)
        if info.get("skipped"):
            turn_had_error = True
            call_button_clicked = False
            call_confirmed_by_user = False
            reason = str(info.get("reason") or "not_answered")
            detail_txt = str(info.get("detail") or "")
            result = (
                f"Call was NOT answered before speaking ({reason}: {detail_txt}). "
                "Message was NOT spoken. Do NOT claim the message was delivered, "
                "and do NOT call speak_to_call again unless you place a new call first."
            )
            c_status = "error"
            fs_ops.audit_log(
                text,
                "speak_to_call_not_answered",
                reason,
                detail_txt[:120],
            )
        else:
            peak_note = (
                f", peak={info['peak']}, rms={info['rms']}"
                if info.get("peak", -1) >= 0
                else ""
            )
            api_note = f", {info['host_api']}" if info.get("host_api") else ""
            ans_note = (
                f", answered={info.get('answer_timer') or 'yes'}"
                if info.get("answered")
                else ", answer_verified=no"
            )
            partial_note = (
                f" (caller hung up after repeat {info['played_repeats']}/{info['repeat']})"
                if info.get("partial_hangup")
                else ""
            )
            cap_peak = info.get("capture_meter_peak")
            mic_muted = info.get("mic_muted")
            cap_note = f", capture_peak={cap_peak}" if cap_peak is not None else ""
            wait_note = f", wait={info['waited_s']}s" if info.get("waited_s") is not None else ""
            mute_note = f", mic_muted={mic_muted}" if mic_muted is not None else ""
            no_listener = bool(
                info.get("mode") == "virtual_cable"
                and cap_peak is not None
                and float(cap_peak) < 0.005
            )
            if no_listener:
                turn_had_error = True
                c_status = "error"
                result = (
                    f"WARNING: Audio played into '{info['device']}' "
                    f"({info['duration_s']}s x{info.get('played_repeats', info['repeat'])}{api_note}{peak_note}{cap_note}{wait_note}{mute_note}{ans_note}), "
                    "BUT NO call app was reading audio from 'CABLE Output' (capture_peak=0)! "
                    "Caller did NOT hear the message — DO NOT claim it was delivered. "
                    "Check the microphone dropdown inside the WhatsApp Voice call popup and select 'CABLE Output (VB-Audio Virtual Cable)'."
                )
            elif mic_muted is True:
                turn_had_error = True
                c_status = "error"
                result = (
                    f"WARNING: Audio played into '{info['device']}' "
                    f"({info['duration_s']}s x{info.get('played_repeats', info['repeat'])}{api_note}{peak_note}{cap_note}{wait_note}{mute_note}{ans_note}), "
                    "BUT WhatsApp's microphone appears MUTED during the call! "
                    "Caller likely did NOT hear the message — DO NOT claim it was delivered."
                )
            elif info.get("mode") == "virtual_cable":
                result = (
                    f"Spoke message into call audio device '{info['device']}' "
                    f"({info['duration_s']}s x{info.get('played_repeats', info['repeat'])}, mode=virtual_cable{api_note}{peak_note}{cap_note}{wait_note}{mute_note}{ans_note}){partial_note}. "
                    "Ensure the call app Microphone is set to the matching virtual input (e.g. 'CABLE Output')."
                )
                c_status = "done"
            else:
                result = (
                    f"No virtual audio cable (VB-Cable) detected — played message aloud through "
                    f"'{info['device']}' ({info['duration_s']}s x{info.get('played_repeats', info['repeat'])}, mode=speakers_fallback{peak_note}{ans_note}){partial_note}. "
                    "Caller may hear it faintly through laptop mic; install VB-Cable for direct clean mic routing."
                )
                c_status = "done"
            fs_ops.audit_log(
                text,
                "speak_to_call" if c_status == "done" else "speak_to_call_no_capture",
                f"{info.get('mode')}:{info.get('device')}{api_note}",
                f"len={len(call_text)}{peak_note}{cap_note}{wait_note}{mute_note}{ans_note}",
            )
    await broadcaster.send_json(
        {
            "type": "step",
            "tool": name,
            "status": c_status,
            "result": str(result),
        }
    )
    if work_step_row_id:
        try:
            await asyncio.to_thread(update_work_step, work_step_row_id, c_status, str(result))
        except Exception:
            pass
    await broadcaster.send_json(
        {
            "type": "activity",
            "id": activity_id,
            "status": c_status,
            "tool": name,
            "detail": (
                "Spoke into call"
                if c_status == "done"
                else ("Blocked: no active confirmed call" if c_status == "blocked" else "Call speech failed")
            ),
            "output": str(result)[:240],
        }
    )
```

```python
if name == "ui_click" and approved and not step_failed:
    tgt_arg = args.get("target")
    tgt_name = (
        f"{tgt_arg.get('name') or ''} {tgt_arg.get('automation_id') or ''}"
        if isinstance(tgt_arg, dict)
        else str(tgt_arg or "")
    )
    clicked_lbl = f"{target_label} {tgt_name} {args.get('name') or ''} {args.get('text') or ''}".lower()
    if re.search(r"\b(?:voice|audio)\s+call\b|\bstart\s+call\b|\bcall\s+button\b", clicked_lbl):
        call_button_clicked = True
```

### 11.3 `server/tools.py` — `speak_to_call` Tool Schema

```python
{
    "type": "function",
    "function": {
        "name": "speak_to_call",
        "description": (
            "Generate neural TTS voice output and play it into an active call. "
            "Automatically routes directly into a virtual audio cable (prefers VB-Cable 'CABLE Input' over WASAPI) "
            "if installed, otherwise falls back to laptop speakers. After clicking the real 'Voice call' button, "
            "call this directly — the server automatically pre-synthesizes TTS, waits hands-free until the call is "
            "answered (live call timer), and speaks immediately with no user click required. "
            "Never send a text message or WhatsApp Voice Message when asked to call and speak."
        ),
        "parameters": {
            "type": "object",
            "required": ["text"],
            "properties": {
                "text": {
                    "type": "string",
                    "description": "Exact spoken message to deliver into the call (English, Hindi, or Gujarati).",
                },
                "lang": {
                    "type": "string",
                    "enum": ["en", "hi", "gu"],
                    "description": "Optional language hint (auto-detected from script if omitted).",
                },
                "repeat": {
                    "type": "integer",
                    "description": "How many times to speak the message (1 to 3, default 1).",
                },
                "wait_before_s": {
                    "type": "number",
                    "description": "Optional seconds to wait before speaking (0 to 30, default 0).",
                },
            },
        },
    },
}
```

### 11.4 `server/brain.py` — `OUTGOING CALL + SPEAK` System Prompt Rule

```text
OUTGOING CALL + SPEAK (`speak_to_call`) RULE:
- When Gautam asks to **call someone and tell/say/give an answer** (e.g. `"WhatsApp call Raju Modi 3 and tell him Gautam is in a meeting"`):
  1. Use **WhatsApp Desktop** (NOT WhatsApp Web in Chrome, because WhatsApp Desktop supports real voice calls!). Focus it if open, or launch with `ui_open_app("WhatsApp")`.
  2. Search the exact contact name, then observe the updated results (`ui_get_tree` / `ui_find` / `ui_screenshot_describe`). If multiple matches or groups appear, call `ask_user(question, options=[...])`.
  3. Open the exact 1:1 contact, verify the chat header name matches, and click the real **Voice call** button using `ui_click(name="Voice call")` / `ui_find` / numeric `element_id` from `ui_get_tree` (NEVER pass string IDs like `_r_s_` as `element_id`, and NEVER fire blind `(x, y)` clicks in the Calls sidebar). If no Voice call button is visible, call `ask_user` — NEVER silently send a text message or call `speak_to_call` instead!
  4. **HANDS-FREE (NO USER CLICK NEEDED):** Immediately after clicking the real **Voice call** button, call **`speak_to_call(text="<exact spoken message>", repeat=2)`** directly — do **NOT** call `ask_user` asking Gautam to tap "Speak now"! Speak on Gautam's behalf in third person (e.g. if he says "tell him I am busy", pass `"Hello Raju, Gautam is busy right now."`). The server automatically pre-generates your voice, detects when the caller picks up (live WhatsApp call timer), waits 1s for audio to stabilize, and speaks immediately into the call.
  5. If `speak_to_call` returns `Call was NOT answered` / `BLOCKED`, or does NOT include `answered=...`, NEVER claim the call was answered or the message was heard! Report honestly what happened (and do NOT retry `speak_to_call` on the closed call). NEVER record/send a WhatsApp Voice Message instead of speaking into the live call!
  6. In your final reply, report honestly whether `speak_to_call` used `virtual_cable` (direct mic routing) or `speakers` fallback.
```

---

## 12. Step 1: Bisect Test (Direct Test Without Jessi)

Ek real WhatsApp call apne dusre phone par lagao aur **call utha lo**. Phir Jessi ke bina seedha project root se yeh chalao:

```powershell
venv\Scripts\python.exe -c "import asyncio; from server.voice import speak_to_call_async; print(asyncio.run(speak_to_call_async('Hello, this is a test message.', repeat=2, wait_for_answer=False, wait_before_s=2)))"
```

Ya Python snippet ke roop me:

```python
import asyncio
from server.voice import speak_to_call_async

print(asyncio.run(speak_to_call_async(
    "Hello, this is a test message.",
    repeat=2,
    wait_for_answer=False,
    wait_before_s=2,
)))
```

### Output kaise padhein
- **`capture_meter_peak > 0.05` (e.g. `0.35`) aur dusre phone par aawaz sunai de:** VB-Cable + WhatsApp mic **100% OK** hai; issue sirf Jessi ke call-answer detection / timing me tha.
- **`capture_meter_peak == 0.0` (ya dusre phone par silence):** WhatsApp `CABLE Output (VB-Audio Virtual Cable)` ko read **nahi** kar raha — live `Voice call` popup ke bottom-left **`[🎤 v]`** mic dropdown me `CABLE Output (VB-Audio Virtual Cable)` dubara select karo aur re-test karo.
- **`mic_muted: True`:** WhatsApp call popup par mic muted hai — unmute karke re-test karo.
