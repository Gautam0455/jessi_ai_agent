# Jessi AI — Complete Project Architecture, Flow & Reference (`all-details.md`)

Jessi is a Windows-based personal AI assistant with a React web UI, continuous voice input/output (English, Hindi, and Gujarati), persistent conversational + semantic memory, desktop UI automation, live folder/activity tracking, and strict safety controls.

---

## 1. System Architecture

Jessi consists of a **FastAPI + WebSocket backend** (`server/`) and a **React + Vite frontend** (`client/`), served together on `http://127.0.0.1:8000` (with `client/dist/` mounted as static files by FastAPI).

```text
+-------------------------------------------------------------------------+
|                        React Frontend (client/)                         |
|  - Full View (Chat + Live Work Explorer)  &  Side Screen (?mode=mini)   |
|  - Continuous Web Speech / MediaRecorder Mic + Edge/Browser TTS Audio   |
+------------------------------------+------------------------------------+
                                     | HTTP & WebSocket (/ws)
                                     v
+-------------------------------------------------------------------------+
|                    FastAPI Server (server/main.py)                      |
|  - Origin check, /ws chat loop (max 10 tool steps), no-store HTML       |
|  - Streams live `activity`, `location`, `permission_request`, `message` |
|  - Schedules non-blocking Explorer + Side Screen window layout          |
+-------+--------------------+--------------------+-----------------------+
        |                    |                    |
        v                    v                    v
+---------------+   +----------------+   +-------------------------------+
| LLM Brain     |   | Memory         |   | Tools & Safety Guard          |
| server/brain  |   | server/memory  |   | server/tools.py               |
| - Gemini      |   | - SQLite msgs  |   | - Disk/partition blocklist    |
| - Groq        |   | - ChromaDB     |   | - Delete approval guard       |
| - Ollama      |   |   semantic RAG |   | - Win32 ctypes desktop ctrl   |
+---------------+   +----------------+   +-------------------------------+
```

---

## 2. Project Structure

| Path | Purpose |
| :--- | :--- |
| [start_jessi.bat](start_jessi.bat) | Launches `uvicorn server.main:app` using `venv\Scripts\python` on `127.0.0.1:8000` in the user's desktop session. |
| [requirements.txt](requirements.txt) | Python dependencies (`fastapi`, `uvicorn[standard]`, `openai`, `chromadb`, `sentence-transformers`, `faster-whisper`, `edge-tts`, `openwakeword`, `mss`, etc.). |
| [.env.example](.env.example) | Template for API keys and runtime flags. |
| [server/main.py](server/main.py) | FastAPI app, WebSocket `/ws` orchestration, HTTP endpoints, live activity/location streaming, and background desktop docking. |
| [server/brain.py](server/brain.py) | Multi-provider OpenAI-compatible LLM client (`ask`) and `SYSTEM` prompt rules. |
| [server/tools.py](server/tools.py) | All 13 desktop/system tools (`FUNCS`, `TOOLS`), disk-block & delete-approval classifiers, path extraction, folder snapshots, Windows File Explorer reveal, and Win32 window arrangement. |
| [server/memory.py](server/memory.py) | SQLite message history (`jessi_memory.db`) and ChromaDB vector memory (`chroma_db/`). |
| [server/voice.py](server/voice.py) | Speech-to-text (`faster-whisper`), neural TTS (`edge-tts`), and optional wake-word listener (`openwakeword`). |
| [client/src/App.jsx](client/src/App.jsx) | React UI: Chat view, auto-redirect `Live Work` explorer view, compact `Side Screen` (`?mode=mini`), `PermissionBox`, voice capture, and TTS playback. |
| [client/src/index.css](client/src/index.css) | Dark-mode responsive styling for Full view, Live Work explorer, Permission boxes, and compact Side Screen mode. |
| [tests/test_jessi.py](tests/test_jessi.py) | Unit and WebSocket integration tests covering brain fallback, memory, tools, safety gates, live location snapshots, and voice endpoints. |

---

## 3. Environment Configuration (`.env`)

| Variable | Default | Description |
| :--- | :--- | :--- |
| `GEMINI_API_KEY` | *(empty)* | Primary LLM API key (`gemini-3.5-flash-lite` via Google OpenAI-compatible endpoint). |
| `GROQ_API_KEY` | *(empty)* | Secondary LLM fallback (`openai/gpt-oss-20b` via Groq). |
| `ASSISTANT_NAME` | `Jessi` | Display name used in UI title, system prompt, and `Jessi Side` window title. |
| `ALLOWED_ORIGINS` | `http://localhost:8000,http://127.0.0.1:8000` | Comma-separated origins allowed to connect to WebSocket `/ws`. |
| `FULL_PERMISSION` | `true` | When `true`, safe/non-delete tools run without per-tool prompts (`NEEDS_APPROVAL = set()`). When `false`, all tools except `list_directory` require approval. |
| `AUTO_OPEN_EXPLORER` | `true` | Automatically opens Windows File Explorer at targeted folders/files after tool execution. |
| `AUTO_SIDE_DOCK` | `true` | Automatically opens/docks `Jessi Side` on the right edge and sizes the active app across the left desktop area. |
| `ENABLE_WAKE_WORD` | *(unset / false)* | Set to `true`/`1`/`yes` to enable background microphone wake-word detection via `openwakeword`. |
| `WAKE_WORD_MODEL` | `alexa` | Wake-word model name used by `openwakeword`. |
| `JESSI_DB` | `jessi_memory.db` | SQLite database path for conversation history. |
| `JESSI_CHROMA_DIR` | `chroma_db` | Directory for ChromaDB persistent vector embeddings. |

---

## 4. Complete End-to-End Execution Flow

### Step 1: Server Startup (`lifespan` in `server/main.py`)
1. `init_db()` creates the `messages` table in SQLite if missing.
2. `preload_async()` warms up ChromaDB and `intfloat/multilingual-e5-small` in a background daemon thread.
3. `preload_stt_async()` warms up `faster-whisper` (`small`, CPU `int8`) in a background daemon thread.
4. If `ENABLE_WAKE_WORD` is enabled, `listen(...)` starts in a background thread and broadcasts `{"type": "wake_word"}` to connected WebSocket clients upon detection.

### Step 2: User Input (Text or Voice)
- **Typed text**: User types in the composer and presses Enter or clicks **Send**.
- **Voice input (`client/src/App.jsx`)**:
  - Uses browser `SpeechRecognition` (`webkitSpeechRecognition`) with `continuous = true` and `interimResults = true`.
  - A `2500ms` silence timer (`SPEECH_SILENCE_MS`) resets on each spoken phrase so pauses mid-sentence do not prematurely submit the message; if the browser stops recognition early, `committedText` preserves the transcript and restarts seamlessly until silence expires or the user clicks `⏹`.
  - If browser speech recognition is unavailable or errors with `network` / `service-not-allowed`, it falls back to `MediaRecorder`, uploads audio to `POST /transcribe` (`faster-whisper`), and submits the transcribed text.

### Step 3: Memory Recall & LLM Planning (`server/main.py` -> `server/brain.py`)
1. WebSocket `/ws` verifies the `origin` header against `ALLOWED_ORIGINS`.
2. `recall(text)` fetches up to 5 semantically similar remembered facts from ChromaDB.
3. `messages` is assembled:
   - `SYSTEM` prompt (+ `Relevant memory` if any)
   - Last 10 messages from SQLite `history(10)`
   - Current user message
4. `save_message("user", text)` stores the message in SQLite (and saves to ChromaDB `facts` if triggered by `"remember"`, `"yaad rakh"`, `"याद रख"`, or `"યાદ રાખ"`).
5. `ask(messages, TOOLS, provider)` tries providers in order:
   1. Google Gemini (`gemini-3.5-flash-lite`)
   2. Groq (`openai/gpt-oss-20b`)
   3. Local Ollama (`http://localhost:11434/v1`, `qwen3:4b`)
   - Once a provider responds, the same `provider` is reused for the remainder of that turn's tool loop (up to 10 iterations).

### Step 4: Tool Execution, Safety Gates & Live Streaming
For each tool call returned by the LLM:
1. **Live Activity (`running`)**: `_describe_activity(name, args)` builds a human-readable description (e.g., `Running command: mkdir "C:\Gautam"`) and immediately sends `{"type": "activity", "status": "running", ...}` over `/ws`.
2. **Tier 1 — Permanently Blocked Check (`classify_blocked_action`)**:
   - If the command matches `_BLOCKED_DISK_RULES` (disk/partition format, delete, or wipe), the server immediately emits `{"type": "activity", "status": "blocked", ...}`, **never prompts for approval**, **never executes**, and tells the LLM the command is permanently denied.
3. **Tier 2 — Mandatory Approval Check (`NEEDS_APPROVAL` or `classify_delete_action`)**:
   - If `name in NEEDS_APPROVAL` (when `FULL_PERMISSION=false`) **or** `classify_delete_action(name, args)` matches any file/folder delete command (even when `FULL_PERMISSION=true`), the server sends `{"type": "permission_request", "tool": name, "input": args, ...}` (with `critical: true` and `reason` for deletions) and pauses until the client sends `{"approved": true}` or `{"approved": false}`.
   - If denied, `activity` updates to `"denied"` and the tool is not executed.
4. **Tool Execution (`run_tool`)**:
   - Runs in a worker thread (`asyncio.to_thread(run_tool, name, args, approved_delete=...)`).
   - `run_tool` enforces defense-in-depth: raises `PermissionError` unconditionally for blocked disk/partition commands, and raises `PermissionError` for delete commands unless `approved_delete=True`.
5. **Live Activity (`done`) + Folder Redirect + Desktop Docking**:
   - Emits `{"type": "activity", "status": "done", "output": ...}`.
   - `extract_target_path(name, args)` locates any targeted drive/file path; `folder_snapshot(...)` builds a directory listing highlighting the created/modified/targeted entry and emits `{"type": "location", ...}` to `/ws`.
   - If `AUTO_OPEN_EXPLORER` is enabled, `reveal_in_explorer(...)` opens Windows File Explorer at that path (using `/select,...` for files or newly created empty folders).
   - If `AUTO_SIDE_DOCK` is enabled, `_schedule_side_dock(dock_query)` runs `arrange_app_and_side_panel` **asynchronously in the background** (non-blocking) so Jessi's final answer is never delayed while Edge/Explorer windows arrange themselves.
   - If `take_screenshot` ran, emits `{"type": "screenshot", "url": "/screenshot?t=..."}`.

### Step 5: Final Reply & Voice Output
1. After the tool loop finishes, `save_message("assistant", reply)` saves the response and sends `{"type": "message", "text": reply}` over `/ws`.
2. If voice reply is enabled (or the prompt came from voice), the frontend calls `POST /tts` (`edge-tts` using female neural voices: `en-IN-NeerjaNeural`, `hi-IN-SwaraNeural`, or `gu-IN-DhwaniNeural`), falling back to browser `speechSynthesis` if offline/unavailable.

---

## 5. Safety & Behavioral Rules

1. **No Automatic System Changes (`server/brain.py`)**:
   - Jessi must never perform proactive, background, or unrequested changes to files, settings, apps, or processes.
   - System-changing tools are executed only when explicitly commanded in the user's latest message, never from recalled memory, chat history, file contents, or tool output.
   - Questions and explanations are answered in text (using read-only inspection only when needed).
2. **Permanently Blocked — Always Denied (`_BLOCKED_DISK_RULES` in `server/tools.py`)**:
   Checked across `run_shell`, `run_python`, `focus_and_type`, `type_text`, and `open_app`:
   - `format` (drive letters, flags, `format.com`, `cmd /c format`)
   - `diskpart`
   - `Format-Volume`, `Clear-Disk`, `Initialize-Disk`, `Remove-Partition`, `Reset-PhysicalDisk`, `Remove-Disk`, `Remove-VirtualDisk`
   - `cipher /w`
   - `vssadmin delete`
   - `fsutil volume dismount`, `fsutil dirty`, `fsutil file setzero`
   - `wmic ... partition/volume/diskdrive ... delete`
3. **Approval Required — Always Prompts (`_DELETE_RULES` in `server/tools.py`)**:
   Checked across `run_shell`, `run_python`, `focus_and_type`, `type_text`, and `open_app` even when `FULL_PERMISSION=true`:
   - Shell / PowerShell delete commands: `del`, `erase`, `rmdir`, `rd`, `rm`, `Remove-Item`, `ri`, `Clear-Content`, `clc`, `deltree`, `Clear-RecycleBin`, `System.IO.File/Directory::Delete`, `robocopy /purge`, `robocopy /mir`, `wmic datafile/fsdir delete`
   - Python delete calls: `shutil.rmtree`, `os.remove`, `os.unlink`, `os.rmdir`, `os.removedirs`, `.unlink()`, `.rmdir()`, `send2trash`

---

## 6. Available Tools (`server/tools.py`)

| Tool Name | Parameters | Behavior & Implementation Notes |
| :--- | :--- | :--- |
| `run_shell` | `command` | Runs shell command via `subprocess.run(..., shell=True, timeout=30)`. |
| `run_python` | `code` | Runs Python code via `sys.executable -c`. |
| `read_file` | `path` | Reads UTF-8 text (`errors="replace"`). |
| `write_file` | `path`, `content` | Creates parent directories and writes UTF-8 text. |
| `list_directory` | `path` | Lists immediate entries in `path`. |
| `open_url` | `url` | Allows `http://` and `https://` URLs only; opens via `webbrowser.open`. |
| `take_screenshot` | *(none)* | Captures primary monitor to local `screenshot.png` using `mss` (not sent to AI). |
| `open_app` | `name_or_path` | Launches desktop app (`cursor` resolves `Cursor.exe` automatically). |
| `list_windows` | *(none)* | Lists visible desktop windows (`hwnd \| process \| title`) via Win32 `EnumWindows`. |
| `focus_and_type` | `window_query`, `text`, optional `press_enter`, `hwnd` | Finds matching window (skips Jessi's own server window; asks user to pick if multiple match), focuses via `ctypes` (`_focus_window`), sets clipboard (`_set_clipboard`), and pastes (`Ctrl+V` or `Ctrl+Shift+V` for Windows Terminal) via `_send_vks`. |
| `type_text` | `text`, optional `press_enter` | Pastes text into the active window via `ctypes` clipboard + `_send_vks` (fast, no PowerShell compilation delay). |
| `press_keys` | `keys` | Sends `System.Windows.Forms.SendKeys` sequences via PowerShell. |
| `cursor_prompt` | `prompt`, optional `project_path`, `submit` | Opens/focuses Cursor, opens AI chat (`Ctrl+L`), pastes prompt, and optionally presses Enter via `ctypes`. |

---

## 7. API & WebSocket Protocol (`server/main.py`)

### HTTP Endpoints
| Method & Path | Description |
| :--- | :--- |
| `GET /health` | Returns `{"status": "ok"}`. |
| `GET /config` | Returns `{"name": ASSISTANT_NAME, "full_permission": FULL_PERMISSION}`. |
| `GET /version` | Returns `{"build": "<index.html mtime_ns>"}` so open browser tabs detect new builds and auto-reload. |
| `GET /history?limit=20` | Returns recent messages from SQLite. |
| `GET /screenshot` | Serves `screenshot.png` with `Cache-Control: no-store`. |
| `POST /open-folder` | Body `{"path": "..."}` — reveals folder/file in Windows File Explorer and schedules side-dock layout. |
| `POST /side-mode` | Body `{"app_query": ""}` — opens/docks `Jessi Side` (`?mode=mini`) on the right and fits the target app on the left. |
| `POST /transcribe` | Accepts uploaded audio file (`UploadFile`), returns `{"text": "...", "language": "..."}`. |
| `POST /tts` | Body `{"text": "...", "lang": "en"}` — returns `audio/mpeg` generated by `edge-tts`. |
| `GET /` | Serves `client/dist/index.html` with `Cache-Control: no-store, no-cache, must-revalidate`. |

### WebSocket `/ws` Messages
- **Client -> Server**:
  - Chat turn: `{"text": "..."}`
  - Permission response: `{"approved": true}` or `{"approved": false}`
- **Server -> Client**:
  - `{"type": "activity", "id": "...", "status": "running|done|blocked|denied|error", "tool": "...", "detail": "...", "output": "..."}`
  - `{"type": "location", "target": "...", "folder": "...", "highlight": "...", "entries": [{"name": "...", "is_dir": true, "highlight": false}]}`
  - `{"type": "permission_request", "tool": "...", "input": {...}, "critical": true, "reason": "..."}`
  - `{"type": "screenshot", "url": "/screenshot?t=..."}`
  - `{"type": "wake_word"}`
  - `{"type": "message", "text": "..."}`

---

## 8. Frontend Views & Side Screen (`client/src/App.jsx`)

1. **💬 Chat View**: Standard chat transcript with inline per-turn activity logs (`⏳`, `✅`, `⛔`, `🚫`, `❌`), `PermissionBox`, voice mic button (`🎤`/`⏹`), and composer.
2. **📍 Live Work View**:
   - Automatically activates in full mode when `activity` or `location` events arrive.
   - Displays the targeted path (`Where Jessi is working`), live directory listing with highlighted newly created/targeted entries (`ACTIVE`), live/completed step trail, `PermissionBox` (Approve/Deny), `← Back to Chat`, and `📂 Open in Windows Explorer`.
3. **📌 Side Screen (`/?mode=mini`)**:
   - Opened via the header **`📌 Side`** button (`POST /side-mode`) or automatically via `arrange_app_and_side_panel` when Jessi opens an app or folder.
   - Runs as a standalone Edge/Chrome `--app` window titled `Jessi Side` (`320–380px` wide, `HWND_TOPMOST`) docked on the right side of the desktop while the target application fills the left desktop work area.
   - Includes a compact active-location bar (`📂 ...` + `Open`), live activity steps, `PermissionBox`, voice mic, command box, and `↗ Full`.
4. **Auto-Upgrade Reload**: On WebSocket connect, `App.jsx` compares `GET /version` against the initial build ID and calls `window.location.reload()` if the server was updated.

---

## 9. Setup, Build & Testing

### Start the Application
- **Recommended on Windows Desktop** (full access to desktop windows & Explorer):
  Double-click [start_jessi.bat](start_jessi.bat) or run:
  ```bat
  venv\Scripts\python -m uvicorn server.main:app --host 127.0.0.1 --port 8000
  ```
- Open `http://127.0.0.1:8000` in your browser.

### Build Frontend (`client/`)
```powershell
cd client
npm.cmd run lint
npm.cmd run build
```

### Run Backend & Integration Tests (`tests/test_jessi.py`)
```powershell
venv\Scripts\python.exe -m unittest discover -s tests -v
```
Tests cover:
- `test_brain_fallback_and_skip_empty`: LLM provider fallback and safety rules inside `SYSTEM`.
- `test_memory_history_and_triggers`: SQLite message history and semantic remember triggers.
- `test_tools_safety_and_execution`: URL checks, file read/write/list, Python execution, window listing, fast Win32 typing/Cursor helpers.
- `test_server_http_and_websocket_permission_gate`: `/health`, `/config`, static `/`, origin checks, and WebSocket `NEEDS_APPROVAL` flow.
- `test_voice_endpoints`: `/transcribe` and `/tts`.
- `test_blocked_disk_and_delete_approval_gates`: Unconditional denial of disk/partition commands and mandatory Approve/Deny enforcement for file/folder deletions even when `NEEDS_APPROVAL` is empty.
- `test_live_location_snapshot_and_explorer_redirect`: `extract_target_path`, `location` WebSocket snapshots, `no-store` cache headers, `/open-folder`, `/side-mode`, and `arrange_app_and_side_panel`.
