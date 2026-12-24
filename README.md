# Jessi AI Agent (`jessi_ai_agent`)

Jessi is a Windows desktop AI assistant with **voice, chat, live UI automation, safe file management, single-item Recycle Bin control, system-tray overlay, and Tailscale mobile access**.

> **Deep dive on WhatsApp Voice Call + `speak_to_call` (with full source code):** see [readme-voice.md](file:///C:/Users/gautam/OneDrive/Desktop/Jessi/readme-voice.md).

---

## Features

### 1. Chat, Voice & Multilingual AI
- **Neural TTS (`edge-tts`):** Female Indian voices for English (`en-IN-NeerjaNeural`), Hindi (`hi-IN-SwaraNeural`), and Gujarati (`gu-IN-DhwaniNeural`) with Unicode auto-detection and in-memory MP3 caching.
- **Speech-to-Text (`transcribe`):** Uses Gemini audio transcription first with automatic fallback to local `faster-whisper` (`small`, CPU `int8`).
- **Hands-free Voice Mode & Wake Word:** Optional wake-word listener (`ENABLE_WAKE_WORD=true`, `openwakeword`) and hands-free voice toggle in the web UI.
- **Multi-provider LLM brain:** Automatic fallback across configured providers (Gemini, Groq, Ollama) with vision sanitization for text-only models.
- **Persistent memory:** SQLite chat/work-step history (`jessi_memory.db`) plus session notes and semantic recall (`chroma_db`).

### 2. UI-First Windows Desktop Control
- Inspects and controls real Windows apps using **UI Automation (UIA)** first, with screenshot/vision fallback only when needed (`ui_screenshot_describe`).
- Supports deep **WebView2 / Electron / Browser** trees via `RootWebArea` traversal (`ui_get_tree`, `ui_find`, `ui_read_text`).
- Actions: `ui_open_app`, `ui_focus_window`, `ui_click`, `ui_type`, `ui_hotkey`, `ui_press`, `ui_scroll`, `ui_drag`, `ui_select_text`, `ui_wait`, `ui_wait_for`.
- `ui_get_tree` outputs `auto_id=` (distinct from numeric screenshot `element_id` marks) and provides clear hints when an invalid `element_id` is passed.
- Interactive **`ask_user`** tool: stops and asks for clarification (voice/UI options) when hitting ambiguous contacts, multiple profiles, popups, or missing controls, then resumes automatically.
- Pauses safely on manual mouse movement when enabled (`UI_PAUSE_ON_USER_MOUSE`).
- Multi-client chat sync and cross-device approvals over WebSocket (`/ws`).

### 3. WhatsApp Desktop Voice Call (`speak_to_call`)
- Opens **WhatsApp Desktop**, searches the exact 1:1 contact, and clicks the real **`Voice call`** button.
- Supports **English and Hinglish** voice-call intents (`call`, `calling`, `phone`, `ring`, `dial`, `bolna`, `bolo`, `batana`, `batao`, `sunao`, `awaaz`, `awaz`, `voice me/mein`, `your/tumari/tumhari/apni voice`).
- Always waits hands-free for pickup whenever `Voice call` was clicked in the current turn (`auto_wait`).
- Detects live answered state via **hybrid WinUI + WebView2** scanning:
  - Scans `RootWebArea` (up to depth 28) and same-PID WhatsApp popup windows.
  - Detects the live **`Voice call • In call`** / **`• In call`** badge from the top of `Chat list` (when WhatsApp's native WinUI call popup omits the timer from UIA) as well as live call timers (`0:01`, `0:02`).
  - Ignores microphone/camera/speaker warning banners so `"Your microphone is unavailable..."` does not falsely trigger `call_ended`.
- Pre-synthesizes TTS before waiting, pauses **`1.0s`** after answer for WebRTC audio stabilization, and checks call state before repeat #2 (`partial_hangup`).
- Routes audio into **VB-Audio Virtual Cable (`CABLE Input`, Windows WASAPI 48kHz)** when installed (with speaker fallback).
- **Live delivery verification:**
  - `_VirtualCaptureMeter` polls Windows Core Audio `IAudioMeterInformation` on **`CABLE Output`** during playback (`capture_meter_peak > 0.005` proves a call app actually captured the audio; `0.0` triggers an honest warning and error status).
  - `check_whatsapp_mic_muted()` checks `MicMuteButton` toggle state on the call popup.
- Resets `call_button_clicked` after unanswered/closed calls to block dead-call retries.
- **Current known setup note:** If `capture_peak=0.0`, WhatsApp Desktop is reading `Microphone (Realtek(R) Audio)` instead of `CABLE Output`. Full details and bisect test are in [readme-voice.md](file:///C:/Users/gautam/OneDrive/Desktop/Jessi/readme-voice.md).

### 4. Safe File Management (`fs_plan`) & Single-Item Recycle Bin Control
- **`fs_plan`** provides a live UI file manager view for browsing, creating, renaming, moving, copying, and deleting items inside **`FS_ALLOWED_ROOTS`** (default `D:\,E:\`; `C:\` protected).
- Default delete mode is **`recycle`** (`send2trash` to Recycle Bin).
- **No shell fallback on delete failure/denial:** If an `fs_plan` delete fails or is denied, any subsequent `run_shell` / `run_python` delete command in the same turn is automatically `BLOCKED`.
- **Single-item Recycle Bin tools (`Shell.Application` COM, `Namespace(10)`):**
  - `recycle_bin_list(query="", original_location="")` — read-only listing across all drives (`C:`, `D:`, `E:`) showing exact original name, original location, deleted time, and size.
  - `recycle_bin_delete_item(name, original_location="")` — rejects wildcards/paths, requires exact single match, always prompts critical **Approve/Deny** showing `other_items_untouched`, and removes only that item's `$R...` payload and paired `$I...` metadata file.

### 5. Ironclad Safety & Approval Gates
- **Permanently blocked (always denied, even with `FULL_PERMISSION=true`):**
  - Disk/partition format, wipe, or delete commands (`format`, `diskpart`, `Format-Volume`, `Clear-Disk`, `Initialize-Disk`, `Remove-Partition`, `Reset-PhysicalDisk`, `Remove-Disk`, `Remove-VirtualDisk`, `cipher /w`, `vssadmin delete`, destructive `fsutil`, `wmic` disk/partition `delete`).
  - Raw `$Recycle.Bin` access/deletion and `SHEmptyRecycleBin`.
- **Empty Recycle Bin hard-block:** Clicking `Empty Recycle Bin` or running `Clear-RecycleBin` is blocked unless the user explicitly asks to empty the whole Recycle Bin — and even then requires explicit Approve/Deny.
- **Always require Approve/Deny (regardless of `UI_REQUIRE_APPROVAL_FOR_RISKY` or `FULL_PERMISSION`):**
  - Every `fs_plan` delete, `recycle_bin_delete_item`, shell/python delete API (`del`, `rm`, `rmdir`, `Remove-Item`, `DeleteDirectory`, `DeleteFile`, `RemoveDirectory`, `shutil.rmtree`, `os.remove`, `Path.unlink`, etc.).
  - Every UI delete action (`ui_click` on `Delete` / `Empty Recycle Bin` / `Permanently delete` / `Erase` / `Wipe` / `Purge`, `ui_press("delete")`, `Shift+Delete`).
  - **Destructive confirmation popup lock (`pending_destructive_ui`):** After an approved UI delete action, clicking `Yes` / `OK` / `Continue` / `Enter` on a confirmation dialog **also** requires explicit Approve/Deny.
- **Messaging & risky UI guard:** Sending messages in WhatsApp/chat apps, payments, uninstalls, UAC, and password managers require approval; password fields (`IsPassword=True`) are refused.
- **Audit logging:** All actions, blocks, approvals, denials, and call telemetry are recorded in `jessi_audit.log` and `jessi_memory.db` (`work_steps`).

### 6. System-Tray Overlay (`overlay/`) & Quiet Defaults
- Runs quietly in the Windows taskbar **`^` system tray overflow arrow** by default (`OVERLAY_OPEN_ON_START=false`, `AUTO_OPEN_EXPLORER=false`, `AUTO_SIDE_DOCK=false`, `icon_hidden=True`).
- Open anytime via the **tray icon** (`Open Jessi`) or global hotkey **`Ctrl + Alt + J`**.
- Automatically surfaces for approval requests when `OVERLAY_AUTO_OPEN_ON_APPROVAL=true`.
- `reveal_in_explorer()` properly quotes `/select,"<path>"` so folders with spaces (e.g. `D:\gautam chavda`) open accurately instead of falling back to `Documents`.

### 7. Web UI & Remote Access (Tailscale)
- Built with React + Vite (`client/dist`), served directly by FastAPI on `http://127.0.0.1:8000`.
- Works seamlessly on phone/tablet over **Tailscale Serve HTTPS** (e.g. `https://<host>.tail*.ts.net`) when added to `ALLOWED_ORIGINS`; frontend automatically upgrades WebSocket to `wss://`.

---

## Setup & Run

### 1. Configure `.env`
Copy `.env.example` to `.env` and set your API keys:

```env
GEMINI_API_KEY=
GROQ_API_KEY=
ALLOWED_ORIGINS=http://localhost:8000,http://127.0.0.1:8000
ASSISTANT_NAME=Jessi
FULL_PERMISSION=true
FS_ALLOWED_ROOTS=D:\,E:\
LIVE_STEP_DELAY_MS=450
DELETE_MODE=recycle
UI_CONTROL=true
UI_MAX_STEPS=30
UI_ACTION_DELAY_MS=400
UI_REQUIRE_APPROVAL_FOR_RISKY=true
UI_PAUSE_ON_USER_MOUSE=false
OVERLAY=true
OVERLAY_DOCK_MODE=overlay
OVERLAY_HIDE_IN_FULLSCREEN=true
OVERLAY_AUTO_OPEN_ON_APPROVAL=true
OVERLAY_AUTOHIDE_ON_BLUR=false
OVERLAY_OPEN_ON_START=false
AUTO_OPEN_EXPLORER=false
AUTO_SIDE_DOCK=false
OVERLAY_HOTKEY=ctrl+alt+j
OVERLAY_PANEL_WIDTH=380
OVERLAY_PANEL_HEIGHT=520
```

### 2. Build Frontend (after UI changes)
```powershell
npm.cmd --prefix client run build
```

### 3. Start Server
```powershell
start_jessi.bat
```
Or directly:
```powershell
venv\Scripts\python.exe -m uvicorn server.main:app --host 127.0.0.1 --port 8000
```

Open **http://127.0.0.1:8000** (or your Tailscale HTTPS URL on mobile).

---

## HTTP & WebSocket Endpoints

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/health` | Server health check (`{"status": "ok"}`) |
| `GET` | `/audio/devices` | Lists output audio devices, selected call device, and `virtual_cable_ready` |
| `GET` | `/config` | Assistant name and permission mode |
| `GET` | `/version` | Current frontend build timestamp |
| `GET` | `/history` | Recent chat messages |
| `GET` | `/work-history` | Recent tool execution steps |
| `GET` | `/screenshot` | Latest captured screenshot |
| `POST` | `/open-folder` | Reveals a path in Windows File Explorer |
| `POST` | `/side-mode` | Opens/docks Jessi Side panel |
| `GET` | `/overlay/status` | Overlay enabled and connection state |
| `POST` | `/overlay/open` | Opens the overlay panel |
| `POST` | `/overlay/close` | Closes the overlay panel |
| `POST` | `/overlay/toggle` | Toggles the overlay panel |
| `POST` | `/transcribe` | Speech-to-text audio upload |
| `POST` | `/tts` | Text-to-speech MP3 generation |
| `WS` | `/ws` | Main chat, tool execution, live events, approvals, and `ask_user` |
| `WS` | `/overlay/ws` | Internal overlay bridge (localhost only) |

---

## Project Structure

```text
server/
  main.py          FastAPI server, WebSocket loop, safety gates, call & Recycle Bin handlers
  brain.py         LLM provider fallback, system prompt rules, vision sanitization
  tools.py         UI automation, fs_plan, Recycle Bin COM tools, safety classifiers
  voice.py         STT, neural TTS, VB-Cable routing, call detection, capture meter
  fs_ops.py        Safe path validation, FS_ALLOWED_ROOTS, Recycle Bin moves, audit log
  memory.py        SQLite history/work_steps & ChromaDB recall
  ui_control.py    DPI-aware screen capture, marks, mouse/keyboard control
overlay/
  app.py           pystray system-tray icon, pywebview overlay & launcher
  config.py        Overlay environment config & persisted window state
  win32_helpers.py Win32 styles, hotkeys, monitor selection, autostart
client/            React + Vite web UI (served from client/dist)
tests/
  test_jessi.py    Unit & WebSocket integration tests
readme-voice.md    Dedicated WhatsApp voice-call logic & full verbatim voice source code
```

---

## Running Tests

```powershell
venv\Scripts\python.exe -m unittest tests.test_jessi -v
```
Current suite covers **31 tests** (safety/disk blocks, delete & Recycle Bin protection, single-item Recycle Bin deletion, UI automation, DPI coordinate mapping, `ask_user`, Hinglish/English voice-call detection, `• In call` badge, mic warning false-positive guard, overlay config, and WebSocket flows).
