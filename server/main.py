import asyncio
import json
import logging
import os
import tempfile
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, File, HTTPException, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.background import BackgroundTask

from server.brain import ASSISTANT_NAME, SYSTEM, ask
from server.memory import history, init_db, preload_async, recall, save_message
from server.tools import FULL_PERMISSION, NEEDS_APPROVAL, TOOLS, run_tool
from server.voice import listen, preload_stt_async, speak, transcribe

load_dotenv()
logger = logging.getLogger("jessi")


def _load_allowed_origins():
    raw = os.getenv("ALLOWED_ORIGINS", "http://localhost:8000,http://127.0.0.1:8000")
    return {origin.strip().rstrip("/") for origin in raw.split(",") if origin.strip()}


ALLOWED_ORIGINS = _load_allowed_origins()
_clients: set[WebSocket] = set()
_wake_stop = threading.Event()


def _broadcast_wake_word(loop: asyncio.AbstractEventLoop):
    for ws in list(_clients):
        asyncio.run_coroutine_threadsafe(ws.send_json({"type": "wake_word"}), loop)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    preload_async()
    preload_stt_async()
    wake_thread = None
    if os.getenv("ENABLE_WAKE_WORD", "").lower() in {"1", "true", "yes"}:
        loop = asyncio.get_running_loop()
        _wake_stop.clear()

        def _runner():
            try:
                listen(lambda: _broadcast_wake_word(loop), stop_event=_wake_stop)
            except Exception as exc:
                logger.warning("Wake word listener stopped: %s", exc)

        wake_thread = threading.Thread(target=_runner, daemon=True)
        wake_thread.start()
    yield
    _wake_stop.set()
    if wake_thread and wake_thread.is_alive():
        wake_thread.join(timeout=1)


app = FastAPI(lifespan=lifespan)


class TTSRequest(BaseModel):
    text: str
    lang: str = "en"


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/config")
def config():
    return {"name": ASSISTANT_NAME, "full_permission": FULL_PERMISSION}


@app.get("/history")
def get_history(limit: int = 20):
    return {"messages": history(limit)}


@app.get("/screenshot")
def get_screenshot():
    path = Path("screenshot.png")
    if not path.is_file():
        raise HTTPException(status_code=404, detail="No screenshot captured yet.")
    return FileResponse(path, media_type="image/png", headers={"Cache-Control": "no-store"})


@app.post("/transcribe")
async def transcribe_audio(file: UploadFile = File(...)):
    suffix = Path(file.filename or "audio.webm").suffix or ".webm"
    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
        tmp.write(await file.read())
        tmp_path = tmp.name
    try:
        text, lang = await asyncio.to_thread(transcribe, tmp_path)
        return {"text": text, "language": lang}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Transcription failed: {exc}") from exc
    finally:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)


@app.post("/tts")
async def text_to_speech(req: TTSRequest):
    if not req.text.strip():
        raise HTTPException(status_code=400, detail="Text is required.")
    with tempfile.NamedTemporaryFile(delete=False, suffix=".mp3") as tmp:
        tmp_path = tmp.name
    try:
        await speak(req.text, req.lang, out=tmp_path)
    except Exception as exc:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise HTTPException(status_code=503, detail=f"TTS unavailable: {exc}") from exc
    return FileResponse(
        tmp_path,
        media_type="audio/mpeg",
        background=BackgroundTask(lambda: os.path.exists(tmp_path) and os.unlink(tmp_path)),
    )


@app.websocket("/ws")
async def chat(ws: WebSocket):
    origin = (ws.headers.get("origin") or "").rstrip("/")
    if origin not in ALLOWED_ORIGINS:
        await ws.close(code=1008)
        return
    await ws.accept()
    _clients.add(ws)
    try:
        while True:
            payload = json.loads(await ws.receive_text())
            text = (payload.get("text") or "").strip()
            if not text:
                continue

            try:
                relevant = await asyncio.to_thread(recall, text)
            except Exception as exc:
                logger.warning("Memory recall failed: %s", exc)
                relevant = ""

            system = SYSTEM + ("\n\nRelevant memory:\n" + relevant if relevant else "")
            messages = [
                {"role": "system", "content": system},
                *history(10),
                {"role": "user", "content": text},
            ]
            try:
                await asyncio.to_thread(save_message, "user", text)
            except Exception as exc:
                logger.warning("Memory save failed: %s", exc)

            provider, reply = None, "Stopped: too many tool steps."
            try:
                for _ in range(10):  # protects your free quota while allowing multi-step tasks
                    msg, provider = await asyncio.to_thread(ask, messages, TOOLS, provider)
                    if not msg.tool_calls:
                        reply = msg.content or ""
                        break
                    messages.append(msg.model_dump(exclude_none=True))
                    for call in msg.tool_calls:
                        name = call.function.name
                        try:
                            args = json.loads(call.function.arguments or "{}")
                            approved = True
                            if name in NEEDS_APPROVAL:
                                await ws.send_json(
                                    {"type": "permission_request", "tool": name, "input": args}
                                )
                                decision = json.loads(await ws.receive_text())
                                approved = decision.get("approved") is True
                            result = (
                                await asyncio.to_thread(run_tool, name, args)
                                if approved
                                else "User denied this action."
                            )
                            logger.info("Tool %s -> %s", name, str(result)[:200])
                            if approved and name == "take_screenshot" and "Saved screenshot.png" in str(result):
                                await ws.send_json(
                                    {"type": "screenshot", "url": f"/screenshot?t={int(time.time() * 1000)}"}
                                )
                        except WebSocketDisconnect:
                            raise
                        except Exception as e:
                            result = f"Tool error: {e}"
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": call.id,
                                "content": str(result)[:4000],
                            }
                        )
            except RuntimeError as e:
                reply = str(e)
            except WebSocketDisconnect:
                raise
            except Exception as e:
                logger.exception("Chat turn failed")
                reply = f"Error: {e}"

            save_message("assistant", reply)
            await ws.send_json({"type": "message", "text": reply})
    except WebSocketDisconnect:
        pass
    finally:
        _clients.discard(ws)


# Keep this last, after all API routes
if Path("client/dist").is_dir():
    app.mount("/", StaticFiles(directory="client/dist", html=True), name="static")
