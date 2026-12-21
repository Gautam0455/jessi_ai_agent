import asyncio
import inspect
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from weakref import WeakKeyDictionary

from dotenv import load_dotenv
from fastapi import FastAPI, File, HTTPException, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.background import BackgroundTask

from server import fs_ops, ui_control
from server.brain import (
    ASSISTANT_NAME,
    SYSTEM,
    ask,
    format_provider_error,
    provider_supports_vision,
    run_agent_loop,
)
from server.memory import (
    clean_history,
    get_session_notes,
    get_work_steps,
    history,
    init_db,
    preload_async,
    recall,
    save_message,
    save_work_step,
    update_work_step,
)
from server.tools import (
    FULL_PERMISSION,
    NEEDS_APPROVAL,
    TOOLS,
    UI_ACTION_TOOLS,
    UI_TOOLS,
    _resolve_existing_target,
    _resolve_step_path,
    arrange_app_and_side_panel,
    build_live_listing,
    classify_blocked_action,
    classify_delete_action,
    classify_risky_ui_action,
    describe_fs_step_approval,
    execute_fs_step,
    extract_target_path,
    folder_snapshot,
    parse_tool_args,
    reset_describe_cache,
    resolve_ui_click_target,
    reveal_in_explorer,
    run_tool,
    ui_require_approval_for_risky,
)
from server.voice import (
    find_call_output_device,
    listen,
    list_output_devices,
    preload_stt_async,
    speak,
    speak_to_call_async,
    transcribe,
)
from server.trading import journal as trading_journal
from server.trading import live as trading_live
from server.trading import news as trading_news
from server.trading import report as trading_report
from server.trading import risk as trading_risk
from server.trading import scanner as trading_scanner
from server.trading.backtest import STRATEGIES as BACKTEST_STRATEGIES, run_backtest as run_strategy_backtest
from server.trading.broker.angel_one import AngelOneBroker
from server.trading.broker.vps_bridge import get_live_broker
from server.trading.broker.paper import PaperBroker
from server.trading.chart import safe_chart_path
from server.trading.data import fetch_ohlcv
from server.trading.kb import ingest_knowledge, kb_status
from server.trading.trading_brain import (
    TRADING_STEP_LIMIT,
    TRADING_SYSTEM,
    TRADING_TOOLS,
    TRADING_TOOLS_NEEDING_APPROVAL,
    audit_trading_event,
    build_validated_live_order_card,
    clean_trading_history,
    execute_approved_live_order,
    get_trading_audit,
    get_trading_status,
    init_trading_db,
    recall_trading_notes,
    reset_kill_switch,
    run_symbol_analysis,
    run_trading_tool,
    save_trading_message,
    save_trading_work_step,
    set_trading_mode,
    trading_history,
    trigger_kill_switch,
    update_trading_work_step,
)

load_dotenv()
logger = logging.getLogger("uvicorn.error")


def _load_allowed_origins():
    raw = os.getenv("ALLOWED_ORIGINS", "http://localhost:8000,http://127.0.0.1:8000")
    return {origin.strip().rstrip("/") for origin in raw.split(",") if origin.strip()}


ALLOWED_ORIGINS = _load_allowed_origins()
AUTO_OPEN_EXPLORER = os.getenv("AUTO_OPEN_EXPLORER", "true").lower() in ("1", "true", "yes")
AUTO_SIDE_DOCK = os.getenv("AUTO_SIDE_DOCK", "true").lower() in ("1", "true", "yes")
_clients: set[WebSocket] = set()
_trading_clients: set[WebSocket] = set()
_live_clients: set[WebSocket] = set()
_launcher_clients: set[WebSocket] = set()
_overlay_clients: set[WebSocket] = set()
_dock_tasks: set[asyncio.Task] = set()
_wake_stop = threading.Event()
_overlay_proc: subprocess.Popen | None = None
_chat_locks: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = WeakKeyDictionary()
_trading_locks: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = WeakKeyDictionary()
_active_stop_events: set[threading.Event] = set()
_active_approval_futures: set[asyncio.Future[bool]] = set()
_active_trading_approval_futures: set[asyncio.Future[bool]] = set()
_active_question_futures: set[asyncio.Future[str | None]] = set()


def _get_chat_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _chat_locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _chat_locks[loop] = lock
    return lock


async def _broadcast_chat(
    payload: dict,
    exclude: WebSocket | None = None,
    ensure_ws: WebSocket | None = None,
) -> None:
    targets = list(_clients)
    if ensure_ws is not None and ensure_ws not in _clients:
        targets.append(ensure_ws)
    for client_ws in targets:
        if exclude is not None and client_ws is exclude:
            continue
        try:
            await client_ws.send_json(payload)
        except Exception:
            _clients.discard(client_ws)


async def _resolve_active_approvals(
    approved: bool,
    exclude: WebSocket | None = None,
) -> None:
    resolved_any = False
    for fut in list(_active_approval_futures):
        if not fut.done():
            fut.set_result(approved)
            resolved_any = True
    if resolved_any and len(_clients) > 1:
        await _broadcast_chat({"type": "permission_resolved"}, exclude=exclude)


async def _resolve_active_questions(
    answer: str | None,
    exclude: WebSocket | None = None,
) -> bool:
    resolved_any = False
    for fut in list(_active_question_futures):
        if not fut.done():
            fut.set_result(answer)
            resolved_any = True
    if resolved_any:
        await _broadcast_chat({"type": "user_question_resolved"}, exclude=exclude)
    return resolved_any


class _ChatBroadcaster:
    def __init__(self, primary: WebSocket):
        self._primary = primary

    async def send_json(self, payload: dict) -> None:
        await _broadcast_chat(payload, ensure_ws=self._primary)

    async def receive_text(self) -> str:
        return await self._primary.receive_text()


def overlay_enabled() -> bool:
    return os.getenv("OVERLAY", "true").lower() in ("1", "true", "yes")


async def _notify_overlay(payload: dict) -> bool:
    sent = False
    for ows in list(_overlay_clients):
        try:
            await ows.send_json(payload)
            sent = True
        except Exception:
            _overlay_clients.discard(ows)
    return sent


async def _broadcast_overlay_status(status: str) -> None:
    for lws in list(_launcher_clients):
        try:
            await lws.send_json({"type": "overlay_status", "status": status})
        except Exception:
            _launcher_clients.discard(lws)
    await _notify_overlay({"cmd": "status", "status": status})


def _schedule_side_dock(app_query: str) -> None:
    if not AUTO_SIDE_DOCK:
        return

    async def _runner():
        try:
            if overlay_enabled() and _overlay_clients:
                await _notify_overlay({"cmd": "open", "activate": False, "app_query": app_query})
                return
            await asyncio.to_thread(
                arrange_app_and_side_panel,
                app_query,
                "http://127.0.0.1:8000/?mode=mini",
                f"{ASSISTANT_NAME} Side",
            )
        except Exception as exc:
            logger.debug("Background side-dock skipped: %s", exc)

    task = asyncio.create_task(_runner())
    _dock_tasks.add(task)
    task.add_done_callback(_dock_tasks.discard)


def _describe_ui_click(a: dict) -> str:
    eid = a.get("element_id")
    win = str(a.get("window") or a.get("window_query") or "").strip()
    tgt = a.get("target")
    if tgt not in (None, ""):
        label = str(tgt.get("name") or tgt.get("automation_id") or tgt) if isinstance(tgt, dict) else str(tgt)
        return f"Clicking '{label.strip()}'" + (f" in {win}" if win else "")
    if str(a.get("name") or "").strip():
        target = str(a["name"]).strip()
        return f"Clicking '{target}'" + (f" in {win}" if win else "")
    if str(a.get("text") or "").strip():
        target = str(a["text"]).strip()
        return f"Clicking '{target}'" + (f" in {win}" if win else "")
    if eid not in (None, ""):
        cap = ui_control.get_last_capture()
        marks = cap.marks if cap else []
        try:
            eid_int = int(str(eid).strip())
            matched = next((m for m in marks if m.get("id") == eid_int), None)
        except ValueError:
            matched = None
        if matched:
            raw_name = str(matched.get("name") or "").strip()
            ctype = str(matched.get("control_type") or "Element").strip() or "Element"
            label = raw_name if raw_name and raw_name.lower() != "none" else f"{ctype} #{eid}"
            w_name = win or str(matched.get("window") or "").strip()
            return f"Clicking '{label}'" + (f" in {w_name}" if w_name else "")
        return f"Clicking element #{eid}" + (f" in {win}" if win else "")
    if a.get("x") not in (None, "") and a.get("y") not in (None, ""):
        w_name = win or ui_control.get_active_window().get("title", "")
        return f"Clicking at ({a.get('x')}, {a.get('y')})" + (f" in {w_name}" if w_name else "")
    return "Clicking element" + (f" in {win}" if win else "")


def _describe_activity(name: str, args: dict) -> str:
    """Return a concise human-readable summary showing where/what Jessi is doing."""
    templates = {
        "run_shell": lambda a: f"Running command: {a.get('command', '')}",
        "run_python": lambda _a: "Running Python script",
        "read_file": lambda a: f"Reading file: {a.get('path', '')}",
        "write_file": lambda a: f"Writing file: {a.get('path', '')}",
        "list_directory": lambda a: f"Checking folder: {a.get('path', '')}",
        "open_url": lambda a: f"Opening link: {a.get('url', '')}",
        "take_screenshot": lambda _a: "Taking desktop screenshot",
        "open_app": lambda a: f"Launching app: {a.get('name_or_path', '')}",
        "ask_user": lambda a: f"Asking you: {a.get('question', '')}",
        "speak_to_call": lambda a: f"Speaking into call: {str(a.get('text', ''))[:80]}",
        "ui_list_windows": lambda _a: "Listing open windows",
        "ui_get_tree": lambda a: f"Inspecting controls in '{a.get('window') or 'active window'}'",
        "ui_find": lambda a: f"Finding '{a.get('name') or a.get('automation_id') or a.get('control_type') or 'control'}'",
        "ui_read_text": lambda a: f"Reading text from '{a.get('element') or a.get('window') or 'active window'}'",
        "ui_screenshot_describe": lambda a: f"Vision fallback on '{a.get('window') or 'screen'}'",
        "ui_open_app": lambda a: f"Opening '{a.get('name', '')}' via Start menu",
        "ui_focus_window": lambda a: f"Focusing '{a.get('title_part', '')}'",
        "ui_press": lambda a: f"Pressing key '{a.get('key', '')}'",
        "ui_select_text": lambda a: "Selecting text",
        "ui_wait_for": lambda a: f"Waiting for '{a.get('condition', '')}'",
        "list_windows": lambda _a: "Checking open desktop windows",
        "focus_and_type": lambda a: f"Working in '{a.get('window_query', '')}' window",
        "type_text": lambda _a: "Typing into active window",
        "press_keys": lambda a: f"Sending keys: {a.get('keys', '')}",
        "cursor_prompt": lambda a: (
            f"Opening Cursor AI ({a['project_path']})"
            if a.get("project_path")
            else "Opening Cursor AI"
        ),
        "fs_plan": lambda a: f"File manager plan ({len(a.get('steps') or [])} steps)",
        "ui_screenshot": lambda a: (
            f"Inspecting '{a['window_query']}' on screen"
            if a.get("window_query")
            else "Inspecting desktop screen"
        ),
        "ui_click": _describe_ui_click,
        "ui_type": lambda a: f"Typing text ({len(str(a.get('text') or ''))} chars)",
        "ui_hotkey": lambda a: (
            "Pressing shortcut "
            + (
                "+".join(str(k) for k in a["keys"])
                if isinstance(a.get("keys"), list)
                else str(a.get("keys") or "")
            )
        ),
        "ui_scroll": lambda a: f"Scrolling {a.get('direction', 'down')}",
        "ui_drag": lambda _a: "Dragging on screen",
        "ui_focus": lambda a: f"Focusing '{a.get('window_query', '')}'",
        "ui_wait": lambda a: f"Waiting {a.get('ms', 500)}ms",
    }
    formatter = templates.get(name)
    text = formatter(args) if formatter else name.replace("_", " ")
    return text[:180] + ("..." if len(text) > 180 else "")


async def _wait_for_approval(
    ws: WebSocket,
    req: dict,
    timeout_s: float = 60.0,
    approval_waiter=None,
) -> bool:
    if approval_waiter is not None:
        return await approval_waiter(req, timeout_s)
    await ws.send_json(req)
    try:
        raw = await asyncio.wait_for(ws.receive_text(), timeout=timeout_s)
        decision = json.loads(raw)
        return decision.get("approved") is True
    except asyncio.TimeoutError:
        return False


async def _run_fs_plan_live(
    ws: WebSocket,
    steps: list[dict],
    user_command: str,
    activity_id: str,
    detail: str,
    revealed_paths: set[str],
    approval_waiter=None,
    completed_deletes: set[str] | None = None,
) -> str:
    if not isinstance(steps, list) or not steps:
        return "fs_plan requires a non-empty list of steps."

    try:
        delay_s = max(0, int(os.getenv("LIVE_STEP_DELAY_MS", "450"))) / 1000.0
    except ValueError:
        delay_s = 0.45

    plan_id = f"plan-{int(time.time() * 1000)}"
    total = len(steps)
    for idx, step in enumerate(steps):
        action = str(step.get("action") or "").strip().lower()
        path_str = str(step.get("path") or "").strip()
        await ws.send_json(
            {
                "type": "live_step",
                "plan_id": plan_id,
                "step_index": idx,
                "total_steps": total,
                "action": action,
                "path": path_str,
                "status": "pending",
                "message": f"{action.replace('_', ' ').title()}: {path_str}",
            }
        )

    resolved_map: dict[str, Path] = {}
    summaries: list[str] = []
    last_parent_dir: Path | None = None
    had_denial = False
    had_error = False

    for idx, step in enumerate(steps):
        action = str(step.get("action") or "").strip().lower()
        path_str = str(step.get("path") or "").strip()
        step_msg = f"{action.replace('_', ' ').title()}: {path_str}"
        await ws.send_json(
            {
                "type": "live_step",
                "plan_id": plan_id,
                "step_index": idx,
                "total_steps": total,
                "action": action,
                "path": path_str,
                "status": "running",
                "message": step_msg,
            }
        )

        try:
            needs_approval, critical, reason = describe_fs_step_approval(step)
            if not needs_approval and "fs_plan" in NEEDS_APPROVAL and action in ("create_folder", "copy"):
                needs_approval = True
                reason = f"{action.replace('_', ' ').title()} '{path_str}'?"

            if needs_approval:
                target = _resolve_step_path(path_str, resolved_map)
                matched, err, _ = await asyncio.to_thread(_resolve_existing_target, target, resolved_map)
                if err:
                    parent = await asyncio.to_thread(fs_ops.resolve_browse_path, target.parent)
                    await ws.send_json(await asyncio.to_thread(build_live_listing, parent))
                    await ws.send_json(
                        {
                            "type": "live_step",
                            "plan_id": plan_id,
                            "step_index": idx,
                            "total_steps": total,
                            "action": action,
                            "path": path_str,
                            "status": "error",
                            "message": err,
                        }
                    )
                    summaries.append(err)
                    break

                try:
                    st = matched.stat()
                    item_size = 0 if matched.is_dir() else int(st.st_size)
                except OSError:
                    item_size = 0

                mode = str(step.get("mode") or os.getenv("DELETE_MODE", "recycle")).strip().lower()
                preview_input = {
                    "action": action,
                    "path": str(matched),
                    "name": matched.name,
                    "is_dir": matched.is_dir(),
                    "size": item_size,
                }
                if action == "delete":
                    preview_input["mode"] = mode
                if step.get("new_path"):
                    preview_input["new_path"] = str(step.get("new_path"))

                await ws.send_json(
                    {
                        "type": "live_step",
                        "plan_id": plan_id,
                        "step_index": idx,
                        "total_steps": total,
                        "action": action,
                        "path": str(matched),
                        "status": "waiting_approval",
                        "message": reason,
                    }
                )
                approved = await _wait_for_approval(
                    ws,
                    {
                        "type": "permission_request",
                        "tool": "fs_plan",
                        "critical": critical,
                        "reason": reason,
                        "input": preview_input,
                    },
                    timeout_s=60.0,
                    approval_waiter=approval_waiter,
                )
                if not approved:
                    had_denial = True
                    deny_msg = f"User denied {action} on {matched}."
                    await asyncio.to_thread(fs_ops.audit_log, user_command, action, str(matched), "denied")
                    await ws.send_json(
                        {
                            "type": "live_step",
                            "plan_id": plan_id,
                            "step_index": idx,
                            "total_steps": total,
                            "action": action,
                            "path": str(matched),
                            "status": "denied",
                            "message": deny_msg,
                        }
                    )
                    summaries.append(deny_msg)
                    break

            res = await asyncio.to_thread(execute_fs_step, step, resolved_map, user_command)
        except Exception as exc:
            err_msg = str(exc)
            had_error = True
            await asyncio.to_thread(fs_ops.audit_log, user_command, action, path_str, f"error:{err_msg}")
            await ws.send_json(
                {
                    "type": "live_step",
                    "plan_id": plan_id,
                    "step_index": idx,
                    "total_steps": total,
                    "action": action,
                    "path": path_str,
                    "status": "error",
                    "message": err_msg,
                }
            )
            summaries.append(f"Error: {err_msg}")
            break
        for ev in res["events"]:
            if ev.get("type") == "live_deleted" and completed_deletes is not None:
                deleted_p = str(ev.get("path") or "").strip()
                if deleted_p:
                    completed_deletes.add(os.path.normcase(os.path.normpath(deleted_p)))
            await ws.send_json(ev)
        if res.get("parent_dir"):
            last_parent_dir = res["parent_dir"]
            snap = await asyncio.to_thread(folder_snapshot, res.get("resolved_path") or last_parent_dir, "fs_plan")
            if snap:
                await ws.send_json({"type": "location", **snap})

        await ws.send_json(
            {
                "type": "live_step",
                "plan_id": plan_id,
                "step_index": idx,
                "total_steps": total,
                "action": action,
                "path": path_str,
                "status": res["status"],
                "message": res["message"],
            }
        )
        summaries.append(res["message"])
        if res["status"] != "done":
            had_error = True
            break
        if delay_s > 0 and idx < total - 1:
            await asyncio.sleep(delay_s)

    summary_text = "\n".join(summaries)
    await ws.send_json(
        {
            "type": "activity",
            "id": activity_id,
            "status": "denied" if had_denial else ("error" if had_error else "done"),
            "tool": "fs_plan",
            "detail": detail,
            "output": summary_text[:240],
        }
    )
    if not had_denial and AUTO_OPEN_EXPLORER and last_parent_dir:
        norm_key = str(last_parent_dir).lower()
        if norm_key not in revealed_paths:
            revealed_paths.add(norm_key)
            opened = await asyncio.to_thread(reveal_in_explorer, last_parent_dir, "fs_plan")
            if opened:
                _schedule_side_dock("explorer")
    return summary_text


def _broadcast_wake_word(loop: asyncio.AbstractEventLoop):
    for ws in list(_clients):
        asyncio.run_coroutine_threadsafe(ws.send_json({"type": "wake_word"}), loop)
    if _overlay_clients:
        asyncio.run_coroutine_threadsafe(_notify_overlay({"cmd": "wake_word"}), loop)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global _overlay_proc
    init_db()
    init_trading_db()
    trading_risk.init_risk_state()
    trading_news.init_news_db()
    trading_report.init_reports_db()
    preload_async()
    preload_stt_async()
    wake_thread = None
    in_test_early = (
        os.getenv("JESSI_TESTING") == "1"
        or Path(sys.argv[0]).stem.lower() in ("pytest", "unittest")
        or any(arg in ("unittest", "pytest") for arg in sys.argv[1:3])
    )
    if not in_test_early:
        loop_for_scan = asyncio.get_running_loop()

        def _push_scan_card(card: dict) -> None:
            asyncio.run_coroutine_threadsafe(
                _broadcast_live({"type": "report_card", **card}),
                loop_for_scan,
            )

        try:
            trading_scanner.start_scanner(on_report=_push_scan_card)
        except Exception as exc:
            logger.warning("Trading scanner start skipped: %s", exc)

        # First Trading module work on startup: fetch latest big market news in background.
        threading.Thread(target=trading_news.refresh_daily_news, daemon=True).start()

        def _push_tick(tick: dict) -> None:
            asyncio.run_coroutine_threadsafe(_broadcast_live(tick), loop_for_scan)

        def _push_alert(alert: dict) -> None:
            asyncio.run_coroutine_threadsafe(_broadcast_live(alert), loop_for_scan)

        def _push_live_status(st: dict) -> None:
            asyncio.run_coroutine_threadsafe(_broadcast_live({"type": "status", **st}), loop_for_scan)

        def _on_stale_feed() -> None:
            # Automatically reset Auto mode on stale feed!
            cur = get_trading_status()
            if cur.get("mode") == "auto":
                set_trading_mode("paper", confirmed=True)
            asyncio.run_coroutine_threadsafe(
                _broadcast_live({"type": "status", **get_trading_status(), **trading_live.live_feed.get_status()}),
                loop_for_scan,
            )

        trading_live.live_feed.set_callbacks(
            on_tick=_push_tick,
            on_alert=_push_alert,
            on_status=_push_live_status,
            on_stale=_on_stale_feed,
        )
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

    in_test = "unittest" in sys.modules or "pytest" in sys.modules
    spawn_overlay = os.getenv("OVERLAY_SPAWN_FROM_SERVER", "true").lower() in ("1", "true", "yes")
    if overlay_enabled() and spawn_overlay and not in_test and os.name == "nt":
        try:
            exe = Path(sys.executable)
            pythonw = exe.with_name("pythonw.exe")
            overlay_exe = str(pythonw if pythonw.is_file() else exe)
            _overlay_proc = subprocess.Popen(
                [overlay_exe, "-m", "overlay"],
                cwd=str(Path(__file__).resolve().parent.parent),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception as exc:
            logger.warning("Overlay spawn skipped: %s", exc)

    yield
    trading_live.live_feed.stop()
    trading_scanner.stop_scanner()
    _wake_stop.set()
    if wake_thread and wake_thread.is_alive():
        wake_thread.join(timeout=1)
    if _overlay_proc and _overlay_proc.poll() is None:
        try:
            _overlay_proc.terminate()
        except Exception:
            pass
        _overlay_proc = None


app = FastAPI(lifespan=lifespan)


class TTSRequest(BaseModel):
    text: str
    lang: str = "en"


class OpenFolderRequest(BaseModel):
    path: str


class SideModeRequest(BaseModel):
    app_query: str = ""
    activate: bool = True


@app.middleware("http")
async def _no_cache_index(request, call_next):
    response = await call_next(request)
    if request.url.path in ("/", "/index.html"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    return response


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/audio/devices")
def audio_devices():
    devices = list_output_devices()
    call_dev = find_call_output_device()
    return {
        "devices": devices,
        "call_output_device": call_dev,
        "virtual_cable_ready": bool(call_dev and call_dev.get("is_virtual")),
    }


@app.get("/v1/models")
def models():
    return {"object": "list", "data": []}


@app.get("/config")
def config():
    return {"name": ASSISTANT_NAME, "full_permission": FULL_PERMISSION}


@app.get("/version")
def version():
    index_path = Path("client/dist/index.html")
    build = str(index_path.stat().st_mtime_ns) if index_path.is_file() else "dev"
    return {"build": build}


@app.get("/history")
def get_history(limit: int = 20):
    return {"messages": history(limit)}


@app.get("/work-history")
def work_history(limit: int = 200):
    try:
        items = get_work_steps(limit)
    except Exception:
        items = []
    return {"steps": items}


@app.get("/screenshot")
def get_screenshot():
    path = Path("screenshot.png")
    if not path.is_file():
        raise HTTPException(status_code=404, detail="No screenshot captured yet.")
    return FileResponse(path, media_type="image/png", headers={"Cache-Control": "no-store"})


@app.post("/open-folder")
async def open_folder(req: OpenFolderRequest):
    raw = req.path.strip()
    if not raw:
        raise HTTPException(status_code=400, detail="Path is required.")
    opened = await asyncio.to_thread(reveal_in_explorer, Path(raw))
    if not opened:
        raise HTTPException(status_code=404, detail="Folder or file does not exist.")
    if AUTO_SIDE_DOCK:
        _schedule_side_dock("explorer")
    return {"opened": True, "path": raw}


@app.post("/side-mode")
async def side_mode(req: SideModeRequest | None = None):
    app_query = req.app_query if req else ""
    if overlay_enabled() and _overlay_clients:
        await _notify_overlay({"cmd": "open", "activate": True, "app_query": app_query})
        return {"ok": True, "overlay": True, "side_hwnd": None, "app_hwnd": None}
    result = await asyncio.to_thread(
        arrange_app_and_side_panel,
        app_query,
        "http://127.0.0.1:8000/?mode=mini",
        f"{ASSISTANT_NAME} Side",
    )
    return {
        "ok": result.get("side_hwnd") is not None,
        "side_hwnd": result.get("side_hwnd"),
        "app_hwnd": result.get("app_hwnd"),
    }


@app.get("/overlay/status")
def overlay_status():
    return {"enabled": overlay_enabled(), "connected": len(_overlay_clients) > 0}


@app.post("/overlay/open")
async def overlay_open(req: SideModeRequest | None = None):
    app_query = req.app_query if req else ""
    activate = req.activate if req else True
    if overlay_enabled() and _overlay_clients:
        await _notify_overlay({"cmd": "open", "activate": activate, "app_query": app_query})
        return {"ok": True, "overlay": True, "connected": True}
    if not overlay_enabled():
        res = await asyncio.to_thread(
            arrange_app_and_side_panel,
            app_query,
            "http://127.0.0.1:8000/?mode=mini",
            f"{ASSISTANT_NAME} Side",
        )
        return {"ok": res.get("side_hwnd") is not None, "overlay": False, "connected": False}
    return {"ok": False, "overlay": True, "connected": False}


@app.post("/overlay/close")
async def overlay_close():
    notified = await _notify_overlay({"cmd": "close"})
    return {"ok": notified, "connected": len(_overlay_clients) > 0}


@app.post("/overlay/toggle")
async def overlay_toggle():
    if overlay_enabled() and _overlay_clients:
        await _notify_overlay({"cmd": "toggle"})
        return {"ok": True, "overlay": True, "connected": True}
    if not overlay_enabled():
        res = await asyncio.to_thread(
            arrange_app_and_side_panel,
            "",
            "http://127.0.0.1:8000/?mode=mini",
            f"{ASSISTANT_NAME} Side",
        )
        return {"ok": res.get("side_hwnd") is not None, "overlay": False, "connected": False}
    return {"ok": False, "overlay": True, "connected": False}


@app.websocket("/overlay/ws")
async def overlay_ws(ws: WebSocket):
    origin = (ws.headers.get("origin") or "").rstrip("/")
    client_host = (ws.client.host if ws.client else "") or ""
    if origin and origin not in ALLOWED_ORIGINS:
        await ws.close(code=1008)
        return
    if client_host not in ("127.0.0.1", "::1", "localhost", "testclient"):
        await ws.close(code=1008)
        return
    await ws.accept()
    _overlay_clients.add(ws)
    try:
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        _overlay_clients.discard(ws)


@app.post("/transcribe")
async def transcribe_audio(file: UploadFile = File(...)):
    suffix = Path(file.filename or "audio.webm").suffix or ".webm"
    raw = await file.read()
    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
        tmp.write(raw)
        tmp_path = tmp.name
    try:
        text, lang = await asyncio.to_thread(transcribe, tmp_path)
        logger.info("Transcribed %d audio bytes -> %d chars (%s)", len(raw), len(text or ""), lang)
        return {"text": text, "language": lang}
    except Exception as exc:
        logger.exception("Transcription failed")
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


_ACTION_COMMAND_RE = re.compile(
    r"\b(?:open|kholo|khol|launch|start|chalu|click|dabao|type|likho|press|focus|"
    r"scroll|drag|close|band|delete|remove|create|banao|move|rename|copy|run)\b",
    re.IGNORECASE,
)


def _looks_like_action_command(text: str) -> bool:
    t = (text or "").strip()
    if not t or t.endswith("?"):
        return False
    return bool(_ACTION_COMMAND_RE.search(t))


def _ui_max_steps() -> int:
    try:
        return max(10, int(os.getenv("UI_MAX_STEPS", "40")))
    except ValueError:
        return 40


def _clean_ui_output(raw: str) -> str:
    text = str(raw or "").strip()
    if "Traceback" in text:
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        text = lines[-1] if lines else "UI action failed."
    return text[:200]


def _ui_action_meta(name: str, args: dict) -> tuple[str, str, str, str]:
    """Return (action_kind, target_label, window_title, control_type) for light ui_action events."""
    kind = name.removeprefix("ui_")
    win_label = str(args.get("window") or args.get("window_query") or args.get("title_part") or "")
    if not win_label:
        cap = ui_control.get_last_capture()
        win_label = (cap.active_window.get("title", "") if cap else "") or ""

    if name == "ui_open_app":
        return "open_app", str(args.get("name") or "app"), win_label, "Window"
    if name == "ui_focus_window":
        return "focus", str(args.get("title_part") or "window"), win_label, "Window"
    if name == "ui_click":
        tgt = args.get("target")
        if tgt not in (None, ""):
            label = str(tgt.get("name") or tgt.get("automation_id") or tgt) if isinstance(tgt, dict) else str(tgt)
            return "click", label.strip(), win_label, ""
        if str(args.get("name") or "").strip():
            return "click", str(args.get("name")).strip(), win_label, ""
        _sx, _sy, label, el, _err = resolve_ui_click_target(args)
        ctype = str((el or {}).get("control_type") or "").strip()
        w_name = str((el or {}).get("window") or win_label or "").strip()
        if not label and args.get("x") not in (None, "") and args.get("y") not in (None, ""):
            label = f"({args.get('x')}, {args.get('y')})"
        return "click", (label or "element"), w_name, ctype
    if name == "ui_type":
        n = len(str(args.get("text") or ""))
        return "type", f"text ({n} chars)", win_label, "Edit"
    if name == "ui_hotkey":
        keys = args.get("keys")
        klabel = "+".join(str(k) for k in keys) if isinstance(keys, list) else str(keys or "")
        return "hotkey", klabel or "shortcut", win_label, ""
    if name == "ui_scroll":
        return "scroll", f"{args.get('direction', 'down')} x{args.get('amount', 3)}", win_label, ""
    if name == "ui_drag":
        return "drag", f"{args.get('from', '')} -> {args.get('to', '')}".strip(), win_label, ""
    if name == "ui_focus":
        return "focus", str(args.get("window_query") or "window"), win_label, "Window"
    if name == "ui_wait":
        return "wait", f"{args.get('ms', 500)}ms", win_label, ""
    return kind, str(args.get("window_query") or "screen"), win_label, ""


def _friendly_ui_message(
    name: str,
    target_label: str,
    win_label: str,
    status: str,
    error_msg: str = "",
) -> str:
    if status in ("denied", "blocked", "error"):
        return _clean_ui_output(error_msg or f"Action {status}.")
    win_prefix = f"{win_label} me " if win_label else ""
    if name == "ui_click":
        if target_label.startswith("("):
            return (
                f"{win_prefix}{target_label} par click kar rahi hoon..."
                if status == "running"
                else f"{win_prefix}{target_label} par click kiya"
            )
        return (
            f"{win_prefix}'{target_label}' par click kar rahi hoon..."
            if status == "running"
            else f"{win_prefix}'{target_label}' par click kiya"
        )
    if name == "ui_type":
        return (
            f"{win_prefix}text type kar rahi hoon..."
            if status == "running"
            else f"{win_prefix}text type kiya"
        )
    if name == "ui_hotkey":
        return (
            f"Shortcut {target_label} daba rahi hoon..."
            if status == "running"
            else f"Shortcut {target_label} dabaya"
        )
    if name == "ui_scroll":
        return (
            f"{win_prefix}scroll kar rahi hoon..."
            if status == "running"
            else f"{win_prefix}scroll kiya ({target_label})"
        )
    if name == "ui_drag":
        return "Screen par drag kar rahi hoon..." if status == "running" else "Drag complete kiya"
    if name == "ui_focus":
        return (
            f"'{target_label}' window focus kar rahi hoon..."
            if status == "running"
            else f"'{target_label}' window focus kiya"
        )
    if name == "ui_wait":
        return "Thoda wait kar rahi hoon..." if status == "running" else "Wait complete"
    if name == "ui_screenshot":
        return (
            f"{win_prefix}screen dekh rahi hoon..."
            if status == "running"
            else f"{win_prefix}screen check kiya"
        )
    return _clean_ui_output(error_msg or target_label)


@app.websocket("/ws")
async def chat(ws: WebSocket):
    origin = (ws.headers.get("origin") or "").rstrip("/")
    if origin not in ALLOWED_ORIGINS:
        await ws.close(code=1008)
        return
    await ws.accept()
    if ws.query_params.get("role") == "launcher":
        _launcher_clients.add(ws)
        try:
            await ws.send_json({"type": "overlay_status", "status": "idle"})
            while True:
                await ws.receive_text()
        except WebSocketDisconnect:
            pass
        finally:
            _launcher_clients.discard(ws)
        return
    _clients.add(ws)
    broadcaster = _ChatBroadcaster(ws)

    chat_queue: asyncio.Queue[str] = asyncio.Queue()
    stop_event = threading.Event()
    approval_future: asyncio.Future[bool] | None = None
    question_future: asyncio.Future[str | None] | None = None
    turn_active = False

    async def _request_approval(req: dict, timeout_s: float = 60.0) -> bool:
        nonlocal approval_future
        loop = asyncio.get_running_loop()
        approval_future = loop.create_future()
        _active_approval_futures.add(approval_future)
        await _broadcast_overlay_status("approval")
        await _notify_overlay({"cmd": "permission_request"})
        await broadcaster.send_json(req)
        try:
            return await asyncio.wait_for(approval_future, timeout=timeout_s)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            if len(_clients) > 1:
                await _broadcast_chat({"type": "permission_resolved"})
            return False
        finally:
            _active_approval_futures.discard(approval_future)
            approval_future = None
            await _broadcast_overlay_status("working")

    async def _ask_user_question(
        question: str,
        options: list[str],
        timeout_s: float = 180.0,
    ) -> str | None:
        nonlocal question_future
        loop = asyncio.get_running_loop()
        question_future = loop.create_future()
        _active_question_futures.add(question_future)
        await _broadcast_overlay_status("approval")
        await _notify_overlay({"cmd": "permission_request"})
        await broadcaster.send_json(
            {
                "type": "user_question",
                "question": question,
                "options": options,
            }
        )
        try:
            return await asyncio.wait_for(question_future, timeout=timeout_s)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            await _broadcast_chat({"type": "user_question_resolved"})
            return None
        finally:
            _active_question_futures.discard(question_future)
            question_future = None
            await _broadcast_overlay_status("working")

    async def _process_turn(text: str) -> None:
        async with _get_chat_lock():
            await _run_turn(text)

    async def _run_turn(text: str) -> None:
        nonlocal turn_active
        turn_active = True
        stop_event.clear()
        _active_stop_events.add(stop_event)
        ui_control.reset_cursor_tracking()
        reset_describe_cache()
        await _broadcast_overlay_status("working")

        try:
            relevant_raw = await asyncio.to_thread(recall, text)
        except Exception as exc:
            logger.warning("Memory recall failed: %s", exc)
            relevant_raw = ""
        relevant_lines = []
        seen_mem: set[str] = set()
        for line in str(relevant_raw or "").splitlines():
            s = line.strip()
            if s and s not in seen_mem:
                seen_mem.add(s)
                relevant_lines.append(s)
        relevant = "\n".join(relevant_lines)[:1500]

        notes_block = ""
        try:
            notes = await asyncio.to_thread(get_session_notes, 8)
            if notes:
                notes_block = "\n".join(f"- {n['key']}: {n['value']}" for n in notes)
        except Exception as exc:
            logger.warning("Session notes fetch failed: %s", exc)

        recent_turns = await asyncio.to_thread(clean_history, 12, 8000)
        system = (
            SYSTEM
            + ("\n\nRelevant memory:\n" + relevant if relevant else "")
            + ("\n\nSession notes:\n" + notes_block if notes_block else "")
        )
        messages = [
            {"role": "system", "content": system},
            *recent_turns,
            {"role": "user", "content": text},
        ]
        try:
            await asyncio.to_thread(save_message, "user", text)
        except Exception as exc:
            logger.warning("Memory save failed: %s", exc)

        provider, reply = None, "Stopped: too many tool steps."
        revealed_paths: set[str] = set()
        completed_deletes: set[str] = set()
        used_ui_tools = False
        ui_action_count = 0
        ui_step_seq = 0
        repeat_key = None
        repeat_count = 0
        stuck_click_count = 0
        last_frame_hash: str | None = None
        vision_limited_noted = False
        turn_had_error = False
        call_intent = bool(re.search(r"\b(?:call|calling|phone|ring|dial)\b", text.lower()))
        call_button_clicked = False
        call_confirmed_by_user = False
        max_ui_steps = _ui_max_steps()

        try:
            async def _execute_call(call, provider):
                nonlocal used_ui_tools, ui_action_count, ui_step_seq
                nonlocal repeat_key, repeat_count, stuck_click_count, last_frame_hash
                nonlocal vision_limited_noted, turn_had_error
                nonlocal call_button_clicked, call_confirmed_by_user

                name = call.function.name
                is_ui_tool = name in UI_TOOLS
                is_ui_action = name in UI_ACTION_TOOLS
                if is_ui_tool:
                    used_ui_tools = True
                    await _notify_overlay({"cmd": "ui_busy", "busy": True})

                activity_id = call.id or f"{name}-{int(time.time() * 1000)}"
                detail = name.replace("_", " ")
                loop_aborted = False
                forced_reply = None
                extra_msgs: list[dict] = []
                result: object = ""
                ui_step_id = None
                work_step_row_id = 0
                action_kind = target_label = win_label = control_type = ""

                try:
                    args = parse_tool_args(call.function.arguments)
                    detail = _describe_activity(name, args)

                    if is_ui_action and ui_action_count > 0 and ui_control.check_manual_mouse_move():
                        stop_event.set()
                        return (
                            "Paused by manual mouse movement.",
                            True,
                            "Paused: Aapne mouse hilaya, isliye maine UI control rok diya. Continue karna ho to bataiye.",
                            [],
                        )

                    try:
                        work_step_row_id = await asyncio.to_thread(
                            save_work_step, name, json.dumps(args), "running", ""
                        )
                    except Exception:
                        work_step_row_id = 0

                    await broadcaster.send_json(
                        {
                            "type": "step",
                            "tool": name,
                            "args": args,
                            "status": "running",
                        }
                    )
                    await broadcaster.send_json(
                        {
                            "type": "activity",
                            "id": activity_id,
                            "status": "running",
                            "tool": name,
                            "detail": detail,
                        }
                    )

                    if is_ui_action or name in ("ui_wait", "ui_wait_for"):
                        ui_step_seq += 1
                        ui_step_id = ui_step_seq
                        action_kind, target_label, win_label, control_type = _ui_action_meta(name, args)
                        await broadcaster.send_json(
                            {
                                "type": "ui_action",
                                "step": ui_step_id,
                                "action": action_kind,
                                "target": target_label,
                                "window": win_label,
                                "status": "running",
                                "message": _friendly_ui_message(
                                    name, target_label, win_label, "running"
                                ),
                            }
                        )

                    blocked_reason = classify_blocked_action(name, args)
                    if blocked_reason:
                        turn_had_error = True
                        await _broadcast_overlay_status("error")
                        result = (
                            f"Blocked (always denied): {blocked_reason}. "
                            "Disk/partition format, delete, and wipe commands are permanently restricted and never allowed."
                        )
                        logger.warning("Blocked tool %s -> %s", name, blocked_reason)
                        await broadcaster.send_json(
                            {"type": "step", "tool": name, "status": "error", "result": result}
                        )
                        if work_step_row_id:
                            try:
                                await asyncio.to_thread(update_work_step, work_step_row_id, "error", str(result))
                            except Exception:
                                pass
                        await broadcaster.send_json(
                            {
                                "type": "activity",
                                "id": activity_id,
                                "status": "blocked",
                                "tool": name,
                                "detail": detail,
                                "output": blocked_reason,
                            }
                        )
                        if ui_step_id is not None:
                            await broadcaster.send_json(
                                {
                                    "type": "ui_action",
                                    "step": ui_step_id,
                                    "action": action_kind,
                                    "target": target_label,
                                    "window": win_label,
                                    "status": "blocked",
                                    "message": blocked_reason,
                                }
                            )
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
                            auto_wait = bool(call_intent and call_button_clicked and not call_confirmed_by_user)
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
                                reason = str(info.get("reason") or "not_answered")
                                detail_txt = str(info.get("detail") or "")
                                result = (
                                    f"Call was NOT answered before speaking ({reason}: {detail_txt}). "
                                    "Message was NOT spoken. Do NOT claim the message was delivered."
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
                                    else ""
                                )
                                if info.get("mode") == "virtual_cable":
                                    result = (
                                        f"Spoke message into call audio device '{info['device']}' "
                                        f"({info['duration_s']}s x{info['repeat']}, mode=virtual_cable{api_note}{peak_note}{ans_note}). "
                                        "Ensure the call app Microphone is set to the matching virtual input (e.g. 'CABLE Output')."
                                    )
                                else:
                                    result = (
                                        f"No virtual audio cable (VB-Cable) detected — played message aloud through "
                                        f"'{info['device']}' ({info['duration_s']}s x{info['repeat']}, mode=speakers_fallback{peak_note}{ans_note}). "
                                        "Caller may hear it faintly through laptop mic; install VB-Cable for direct clean mic routing."
                                    )
                                c_status = "done"
                                fs_ops.audit_log(
                                    text,
                                    "speak_to_call",
                                    f"{info.get('mode')}:{info.get('device')}{api_note}",
                                    f"len={len(call_text)}{peak_note}{ans_note}",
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
                    elif name == "ask_user":
                        q_text = str(args.get("question") or "").strip() or "Sir, please tell me how to proceed."
                        raw_opts = args.get("options")
                        if isinstance(raw_opts, list):
                            q_opts = [str(o).strip() for o in raw_opts if str(o).strip()][:8]
                        elif isinstance(raw_opts, str) and raw_opts.strip():
                            q_opts = [o.strip() for o in raw_opts.split(",") if o.strip()][:8]
                        else:
                            q_opts = []
                        user_ans = await _ask_user_question(q_text, q_opts)
                        if stop_event.is_set():
                            result = "Stopped by user while waiting for answer."
                            loop_aborted = True
                            forced_reply = "Stopped by user."
                            q_status = "denied"
                        elif user_ans is None or not str(user_ans).strip():
                            result = "User did not answer in time. Stop and ask the user to retry when ready."
                            loop_aborted = True
                            forced_reply = f"I paused waiting for your answer to: {q_text}"
                            q_status = "error"
                        else:
                            clean_ans = str(user_ans).strip()
                            if call_button_clicked and not re.search(
                                r"\b(?:cancel|stop|no|wait|don't|dont|nahi|mat)\b",
                                clean_ans.lower(),
                            ):
                                call_confirmed_by_user = True
                            result = (
                                f"User answered: {clean_ans}. "
                                "Continue and complete the original task using this answer now."
                            )
                            q_status = "done"
                        await broadcaster.send_json(
                            {
                                "type": "step",
                                "tool": name,
                                "status": q_status,
                                "result": f"Answer: {user_ans}" if q_status == "done" else str(result),
                            }
                        )
                        if work_step_row_id:
                            try:
                                await asyncio.to_thread(update_work_step, work_step_row_id, q_status, str(result))
                            except Exception:
                                pass
                        await broadcaster.send_json(
                            {
                                "type": "activity",
                                "id": activity_id,
                                "status": q_status,
                                "tool": name,
                                "detail": "User replied" if q_status == "done" else "Question stopped",
                                "output": str(user_ans or result)[:240],
                            }
                        )
                    elif name == "fs_plan":
                        result = await _run_fs_plan_live(
                            broadcaster,
                            args.get("steps") or [],
                            text,
                            activity_id,
                            detail,
                            revealed_paths,
                            approval_waiter=_request_approval,
                            completed_deletes=completed_deletes,
                        )
                        fs_err = "User denied" in result or result.startswith("Error:")
                        fs_status = "error" if fs_err else "done"
                        await broadcaster.send_json(
                            {
                                "type": "step",
                                "tool": name,
                                "status": fs_status,
                                "result": result,
                            }
                        )
                        if work_step_row_id:
                            try:
                                await asyncio.to_thread(update_work_step, work_step_row_id, fs_status, str(result))
                            except Exception:
                                pass
                    else:
                        delete_reason = classify_delete_action(name, args)
                        already_deleted_path = None
                        if delete_reason and completed_deletes:
                            target_p = extract_target_path(name, args)
                            if target_p is not None:
                                norm_p = os.path.normcase(os.path.normpath(str(target_p)))
                                if norm_p in completed_deletes and not target_p.exists():
                                    already_deleted_path = str(target_p)
                            if already_deleted_path is None:
                                raw_cmd = " ".join(str(v) for v in (args or {}).values()).replace("/", "\\").lower()
                                for prev_p in completed_deletes:
                                    if prev_p and prev_p.lower() in raw_cmd and not Path(prev_p).exists():
                                        already_deleted_path = prev_p
                                        break

                        if already_deleted_path is not None:
                            result = (
                                f"Already deleted '{already_deleted_path}' via fs_plan earlier in this turn; "
                                "no duplicate delete command required."
                            )
                            await broadcaster.send_json(
                                {
                                    "type": "step",
                                    "tool": name,
                                    "status": "done",
                                    "result": result,
                                }
                            )
                            if work_step_row_id:
                                try:
                                    await asyncio.to_thread(update_work_step, work_step_row_id, "done", result)
                                except Exception:
                                    pass
                            await broadcaster.send_json(
                                {
                                    "type": "activity",
                                    "id": activity_id,
                                    "status": "done",
                                    "tool": name,
                                    "detail": detail,
                                    "output": result,
                                }
                            )
                            return str(result)[:4000], loop_aborted, forced_reply, extra_msgs

                        risky_reason = None
                        resolved_el = None
                        if is_ui_action and ui_require_approval_for_risky():
                            if (
                                name == "ui_click"
                                and not str(args.get("name") or "").strip()
                                and args.get("target") in (None, "")
                            ):
                                _, _, _, resolved_el, _ = await asyncio.to_thread(resolve_ui_click_target, args)
                            risky_reason = classify_risky_ui_action(
                                name, args, element_info=resolved_el
                            )

                        approved = True
                        if name in NEEDS_APPROVAL or delete_reason or risky_reason:
                            req = {"type": "permission_request", "tool": name, "input": args}
                            if delete_reason:
                                req["critical"] = True
                                req["reason"] = delete_reason
                            elif risky_reason:
                                req["critical"] = True
                                req["reason"] = risky_reason
                                req["input"] = {
                                    "action": action_kind or name.removeprefix("ui_"),
                                    "target": target_label or name,
                                    "control_type": (resolved_el or {}).get("control_type", control_type),
                                    "window": win_label,
                                }
                            approved = await _request_approval(req, timeout_s=60.0)

                        captures_ui = False
                        round_captured_ui = False
                        if approved:
                            captures_ui = (
                                name in ("ui_screenshot", "ui_wait", "ui_focus", "open_app")
                                or (
                                    name == "ui_click"
                                    and not str(args.get("name") or "").strip()
                                    and args.get("target") in (None, "")
                                )
                            )
                            prev_cap = ui_control.get_last_capture() if captures_ui else None
                            result = await asyncio.to_thread(
                                run_tool,
                                name,
                                args,
                                approved_delete=bool(approved and delete_reason),
                                approved_risky=bool(approved and risky_reason),
                                user_command=text,
                                stop_event=stop_event,
                            )
                            if is_ui_action:
                                ui_action_count += 1
                            cur_cap = ui_control.get_last_capture() if captures_ui else None
                            if captures_ui and cur_cap is not None and cur_cap is not prev_cap:
                                round_captured_ui = True
                        else:
                            if delete_reason:
                                result = f"User denied file/folder deletion ({delete_reason}). Do not retry or bypass."
                            elif risky_reason:
                                result = f"User denied risky UI action ({risky_reason}). Do not retry or bypass."
                            else:
                                result = "User denied this action."

                        logger.info("Tool %s -> %s", name, str(result)[:200])
                        res_str = str(result)
                        step_failed = (
                            not approved
                            or res_str.startswith(("Error:", "Tool error:", "FAILED", "No open window", "Timed out", "Target app"))
                            or "not found" in res_str.lower()
                            or "cannot access elevated" in res_str.lower()
                        )
                        step_status = "error" if step_failed else "done"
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
                        await broadcaster.send_json(
                            {
                                "type": "step",
                                "tool": name,
                                "status": step_status,
                                "result": res_str,
                            }
                        )
                        if work_step_row_id:
                            try:
                                await asyncio.to_thread(update_work_step, work_step_row_id, step_status, res_str)
                            except Exception:
                                pass
                        if is_ui_tool:
                            after_win = win_label
                            cur_cap_after = ui_control.get_last_capture()
                            if cur_cap_after and cur_cap_after.active_window.get("title"):
                                after_win = cur_cap_after.active_window["title"]
                            act_output = _friendly_ui_message(
                                name,
                                target_label or str(args.get("window_query") or "screen"),
                                win_label or after_win,
                                "done" if approved else "denied",
                                result,
                            )
                        else:
                            act_output = res_str.strip()[:240]
                        await broadcaster.send_json(
                            {
                                "type": "activity",
                                "id": activity_id,
                                "status": "done" if approved else "denied",
                                "tool": name,
                                "detail": detail,
                                "output": act_output,
                            }
                        )
                        if ui_step_id is not None:
                            await broadcaster.send_json(
                                {
                                    "type": "ui_action",
                                    "step": ui_step_id,
                                    "action": action_kind,
                                    "target": target_label,
                                    "window": win_label,
                                    "status": "done" if approved else "denied",
                                    "message": act_output,
                                }
                            )
                        if (
                            is_ui_tool
                            and approved
                            and round_captured_ui
                            and ui_control.debug_ui_preview_enabled()
                        ):
                            cap = ui_control.get_last_capture()
                            if cap is not None:
                                frame = cap.to_ui_frame()
                                frame["debug_preview"] = True
                                await broadcaster.send_json(frame)

                        if approved and is_ui_action:
                            cap = ui_control.get_last_capture()
                            cur_hash = cap.frame_hash if cap else None
                            action_sig = (name, json.dumps(args, sort_keys=True))
                            if action_sig == repeat_key and cur_hash and cur_hash == last_frame_hash:
                                repeat_count += 1
                            else:
                                repeat_key = action_sig
                                repeat_count = 1
                            if name == "ui_click" and cur_hash and cur_hash == last_frame_hash:
                                stuck_click_count += 1
                            else:
                                stuck_click_count = 0
                            last_frame_hash = cur_hash
                            if repeat_count >= 3:
                                forced_reply = (
                                    f"Stopped: '{name}' repeated 3 times with no screen change. "
                                    "Please check the target window or guide me."
                                )
                                loop_aborted = True
                            elif stuck_click_count >= 3:
                                win_now = str(
                                    (cap.active_window.get("title") if cap and cap.active_window else "")
                                    or "this window"
                                )
                                q_text = (
                                    f"Sir, I tried clicking on '{win_now}' multiple times but the screen "
                                    "isn't changing. Could you tell me which exact option or button to use?"
                                )
                                user_ans = await _ask_user_question(q_text, [])
                                stuck_click_count = 0
                                repeat_count = 0
                                if stop_event.is_set() or user_ans is None or not str(user_ans).strip():
                                    forced_reply = (
                                        "Stopped: clicked multiple times with no screen change. "
                                        "Please guide me and try again."
                                    )
                                    loop_aborted = True
                                else:
                                    extra_msgs.append(
                                        {
                                            "role": "user",
                                            "content": (
                                                f"USER GUIDANCE: {str(user_ans).strip()}. "
                                                "Follow this exact instruction to continue the original task."
                                            ),
                                        }
                                    )

                        if approved and not is_ui_tool:
                            dock_query: str | None = None
                            target_path = extract_target_path(name, args)
                            if target_path:
                                snap = await asyncio.to_thread(
                                    folder_snapshot, target_path, name
                                )
                                if snap:
                                    await broadcaster.send_json({"type": "location", **snap})
                                norm_key = str(target_path).lower()
                                if (
                                    AUTO_OPEN_EXPLORER
                                    and name
                                    in (
                                        "run_shell",
                                        "run_python",
                                        "write_file",
                                        "list_directory",
                                        "cursor_prompt",
                                    )
                                    and norm_key not in revealed_paths
                                ):
                                    revealed_paths.add(norm_key)
                                    opened = await asyncio.to_thread(
                                        reveal_in_explorer, target_path, name
                                    )
                                    if opened:
                                        dock_query = "explorer"
                            if dock_query is None:
                                if name == "open_app":
                                    dock_query = Path(
                                        str(args.get("name_or_path") or "")
                                    ).stem
                                elif name == "focus_and_type":
                                    dock_query = str(args.get("window_query") or "")
                                elif name == "cursor_prompt":
                                    dock_query = "cursor"
                                elif name == "open_url":
                                    dock_query = ""
                            if AUTO_SIDE_DOCK and dock_query is not None:
                                _schedule_side_dock(dock_query)
                        if approved and name == "take_screenshot" and "Saved screenshot.png" in res_str:
                            await broadcaster.send_json(
                                {"type": "screenshot", "url": f"/screenshot?t={int(time.time() * 1000)}"}
                            )

                        if round_captured_ui:
                            cap = ui_control.get_last_capture()
                            if cap is not None:
                                elem_text = ui_control.describe_elements_for_llm(cap)
                                if provider_supports_vision(provider) and cap.image_b64:
                                    extra_msgs.append(
                                        {
                                            "role": "user",
                                            "content": [
                                                {
                                                    "type": "text",
                                                    "text": f"Latest screen observation:\n{elem_text}",
                                                },
                                                {
                                                    "type": "image_url",
                                                    "image_url": {
                                                        "url": f"data:image/jpeg;base64,{cap.image_b64}"
                                                    },
                                                },
                                            ],
                                        }
                                    )
                                else:
                                    vision_limited_noted = True
                                    extra_msgs.append(
                                        {
                                            "role": "user",
                                            "content": (
                                                "Vision is limited (active provider is text-only). "
                                                f"Relying on UIA element list only:\n{elem_text}"
                                            ),
                                        }
                                    )
                except WebSocketDisconnect:
                    raise
                except InterruptedError:
                    result = "Stopped by user."
                    await broadcaster.send_json(
                        {"type": "step", "tool": name, "status": "error", "result": result}
                    )
                    if work_step_row_id:
                        try:
                            await asyncio.to_thread(update_work_step, work_step_row_id, "error", result)
                        except Exception:
                            pass
                    await broadcaster.send_json(
                        {
                            "type": "activity",
                            "id": activity_id,
                            "status": "denied",
                            "tool": name,
                            "detail": detail,
                            "output": "Stopped by user.",
                        }
                    )
                    if is_ui_action or name in ("ui_wait", "ui_wait_for"):
                        await broadcaster.send_json(
                            {
                                "type": "ui_action",
                                "step": ui_step_seq,
                                "action": action_kind or name.removeprefix("ui_"),
                                "target": target_label,
                                "window": win_label,
                                "status": "denied",
                                "message": "Stopped by user.",
                            }
                        )
                    forced_reply = "Stopped by user."
                    loop_aborted = True
                except Exception as e:
                    turn_had_error = True
                    await _broadcast_overlay_status("error")
                    clean_err = _clean_ui_output(str(e)) if is_ui_tool else str(e)
                    result = f"Tool error: {clean_err}"
                    await broadcaster.send_json(
                        {"type": "step", "tool": name, "status": "error", "result": result}
                    )
                    if work_step_row_id:
                        try:
                            await asyncio.to_thread(update_work_step, work_step_row_id, "error", result)
                        except Exception:
                            pass
                    await broadcaster.send_json(
                        {
                            "type": "activity",
                            "id": activity_id,
                            "status": "error",
                            "tool": name,
                            "detail": detail,
                            "output": clean_err[:240],
                        }
                    )
                    if is_ui_action or name in ("ui_wait", "ui_wait_for"):
                        await broadcaster.send_json(
                            {
                                "type": "ui_action",
                                "step": ui_step_seq,
                                "action": action_kind or name.removeprefix("ui_"),
                                "target": target_label,
                                "window": win_label,
                                "status": "error",
                                "message": clean_err[:200],
                            }
                        )
                return str(result)[:4000], loop_aborted, forced_reply, extra_msgs

            reply, _provider = await run_agent_loop(
                messages=messages,
                tools=TOOLS,
                user_text=text,
                execute_call=_execute_call,
                ask_fn=ask,
                step_limit=max_ui_steps,
                stop_event=stop_event,
                looks_like_action_fn=_looks_like_action_command,
                check_kill_hotkey_fn=ui_control.check_kill_hotkey,
            )
        except InterruptedError:
            reply = "Stopped by user."
        except RuntimeError as e:
            turn_had_error = True
            await _broadcast_overlay_status("error")
            reply = format_provider_error(e)
        except WebSocketDisconnect:
            raise
        except Exception as e:
            turn_had_error = True
            await _broadcast_overlay_status("error")
            logger.exception("Chat turn failed")
            reply = f"Error: {e}"
        finally:
            turn_active = False
            _active_stop_events.discard(stop_event)
            ui_control.hide_cursor_overlay()
            if used_ui_tools:
                await _notify_overlay({"cmd": "ui_busy", "busy": False})
            if used_ui_tools and not ui_control.debug_ui_preview_enabled():
                ui_control.cleanup_ui_screenshot()
            if not turn_had_error:
                await _broadcast_overlay_status("idle")

        if vision_limited_noted and "vision" not in reply.lower():
            reply = f"{reply}\n\n(Note: Active AI provider is text-only, so vision was limited to UIA elements.)"

        save_message("assistant", reply)
        await broadcaster.send_json({"type": "message", "text": reply})

    async def _worker_loop() -> None:
        while True:
            text = await chat_queue.get()
            try:
                await _process_turn(text)
            finally:
                chat_queue.task_done()

    worker_task = asyncio.create_task(_worker_loop())
    try:
        while True:
            payload = json.loads(await ws.receive_text())
            if payload.get("type") == "stop":
                stop_event.set()
                for active_stop in list(_active_stop_events):
                    active_stop.set()
                await _resolve_active_approvals(False, exclude=ws)
                await _resolve_active_questions(None, exclude=ws)
                continue
            if "approved" in payload and _active_approval_futures:
                await _resolve_active_approvals(payload.get("approved") is True, exclude=ws)
                continue
            if payload.get("type") == "user_answer" and _active_question_futures:
                ans = str(payload.get("answer") or "").strip()
                if ans:
                    await _resolve_active_questions(ans, exclude=ws)
                    await _broadcast_chat({"type": "user_answer_echo", "text": ans}, exclude=ws)
                continue
            text = (payload.get("text") or "").strip()
            if text:
                if _active_question_futures:
                    await _resolve_active_questions(text, exclude=ws)
                    await _broadcast_chat({"type": "user_answer_echo", "text": text}, exclude=ws)
                    continue
                await _broadcast_chat({"type": "user_message", "text": text}, exclude=ws)
                await chat_queue.put(text)
    except WebSocketDisconnect:
        pass
    finally:
        stop_event.set()
        if approval_future is not None and not approval_future.done():
            _active_approval_futures.discard(approval_future)
            approval_future.set_result(False)
        if question_future is not None and not question_future.done():
            _active_question_futures.discard(question_future)
            question_future.set_result(None)
        worker_task.cancel()
        try:
            await worker_task
        except asyncio.CancelledError:
            pass
        _clients.discard(ws)
        if turn_active and _clients:
            await _broadcast_chat({"type": "message", "text": "Stopped: sender disconnected."})


# ---------------------------------------------------------------------------
# Isolated Trading module routes (Step 1: separate WS, prompt, memory, state)
# ---------------------------------------------------------------------------


class TradingModeRequest(BaseModel):
    mode: str
    confirmed: bool = False


class TradingKillRequest(BaseModel):
    reason: str = "Manual kill switch"
    confirmed: bool = False


def _get_trading_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _trading_locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _trading_locks[loop] = lock
    return lock


async def _broadcast_trading(
    payload: dict,
    exclude: WebSocket | None = None,
    ensure_ws: WebSocket | None = None,
) -> None:
    targets = list(_trading_clients)
    if ensure_ws is not None and ensure_ws not in _trading_clients:
        targets.append(ensure_ws)
    for client_ws in targets:
        if exclude is not None and client_ws is exclude:
            continue
        try:
            await client_ws.send_json(payload)
        except Exception:
            _trading_clients.discard(client_ws)


async def _broadcast_live(payload: dict) -> None:
    for lws in list(_live_clients):
        try:
            await lws.send_json(payload)
        except Exception:
            _live_clients.discard(lws)


async def _resolve_trading_approvals(approved: bool, exclude: WebSocket | None = None) -> None:
    for fut in list(_active_trading_approval_futures):
        if not fut.done():
            fut.set_result(approved)
    await _broadcast_trading({"type": "approval_resolved", "approved": approved}, exclude=exclude)


@app.get("/trading/status")
def trading_status_api():
    return get_trading_status()


@app.get("/trading/history")
def trading_history_api(limit: int = 40):
    return {"messages": trading_history(limit)}


@app.get("/trading/audit")
def trading_audit_api(limit: int = 50):
    return {"events": get_trading_audit(limit)}


@app.get("/trading/kb/status")
def trading_kb_status_api():
    return kb_status()


@app.post("/trading/kb/ingest")
async def trading_kb_ingest_api():
    summary = await asyncio.to_thread(ingest_knowledge)
    return summary


@app.get("/chart/{name}")
def trading_chart_api(name: str):
    fpath = safe_chart_path(name)
    if fpath is None:
        raise HTTPException(status_code=404, detail="Chart not found.")
    return FileResponse(str(fpath), media_type="image/png", headers={"Cache-Control": "no-store"})


@app.get("/trading/analyze")
async def trading_analyze_api(symbol: str = "NIFTY", timeframe: str = "15m", chart: bool = True):
    res = await asyncio.to_thread(run_symbol_analysis, symbol, timeframe, chart)
    if "error" in res:
        raise HTTPException(status_code=404, detail=res["error"])
    return res


class PaperOrderRequest(BaseModel):
    symbol: str = "NIFTY"
    side: str = "BUY"
    qty: int = 1
    order_type: str = "MARKET"
    price: float | None = None
    stop_loss: float
    target: float | None = None
    strategy: str = "manual"
    reason: str = ""
    emotion_note: str = ""
    idempotency_key: str = ""


class PaperCloseRequest(BaseModel):
    trade_id: int
    exit_price: float | None = None
    emotion_note: str = ""


class TradingRiskUpdateRequest(BaseModel):
    limits: dict
    confirmed: bool = False


@app.get("/trading/risk")
def trading_risk_get_api():
    return trading_risk.get_risk_limits()


@app.post("/trading/risk/update")
async def trading_risk_update_api(req: TradingRiskUpdateRequest):
    ok, msg, updated = trading_risk.update_risk_limits(req.limits, confirmed=req.confirmed)
    audit_trading_event("risk_limits_update", req.limits, {"confirmed": req.confirmed}, msg)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    st_now = get_trading_status()
    await _broadcast_live({"type": "status", **st_now})
    await _broadcast_trading({"type": "status", **st_now})
    return {"ok": True, "message": msg, "risk_limits": updated}


@app.get("/trading/backtest")
async def trading_backtest_api(
    symbol: str = "NIFTY",
    strategy: str = "sma_crossover",
    timeframe: str = "1d",
):
    if strategy not in BACKTEST_STRATEGIES:
        raise HTTPException(status_code=400, detail=f"Strategy must be one of: {', '.join(BACKTEST_STRATEGIES)}")
    df = await asyncio.to_thread(fetch_ohlcv, symbol, timeframe, None, True)
    res = run_strategy_backtest(df, symbol.upper(), strategy=strategy, timeframe=timeframe)
    trading_risk.register_backtest_approval(strategy, symbol, res)
    return res


@app.get("/trading/journal")
def trading_journal_api(mode: str = "paper", limit: int = 50):
    try:
        trades = trading_journal.get_trades(mode=mode, limit=limit)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    funds = PaperBroker().funds() if mode == "paper" else None
    return {"mode": mode, "funds": funds, "trades": trades}


@app.get("/trading/journal/review")
def trading_journal_review_api(mode: str = "paper", days: int = 7):
    try:
        return trading_journal.weekly_review(mode=mode, days=days)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/trading/paper/order")
async def trading_paper_order_api(req: PaperOrderRequest):
    pb = PaperBroker()
    res = await asyncio.to_thread(
        pb.place_order,
        req.symbol,
        req.side,
        req.qty,
        req.order_type,
        req.price,
        req.stop_loss,
        req.target,
        req.strategy,
        req.reason,
        req.emotion_note,
        req.idempotency_key,
    )
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error") or "Paper order failed.")
    return res


@app.post("/trading/paper/close")
async def trading_paper_close_api(req: PaperCloseRequest):
    pb = PaperBroker()
    res = await asyncio.to_thread(pb.close_position, req.trade_id, req.exit_price, req.emotion_note)
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error") or "Paper close failed.")
    return res


@app.get("/trading/reports")
def trading_reports_api(limit: int = 20):
    return {
        "scanner": trading_scanner.scanner_status(),
        "reports": trading_report.get_reports(limit=limit),
    }


@app.get("/trading/news")
def trading_news_api(limit: int = 25, high_only: bool = False):
    return {
        "scanner": trading_scanner.scanner_status(),
        "news": trading_news.get_latest_news(limit=limit, high_only=high_only),
    }


@app.post("/trading/news/refresh")
async def trading_news_refresh_api():
    summary = await asyncio.to_thread(trading_news.refresh_daily_news)
    return {
        **summary,
        "news": trading_news.get_latest_news(limit=25),
    }


@app.post("/trading/scan")
async def trading_scan_api(timeframe: str = "1d", use_llm: bool = True):
    cards = await asyncio.to_thread(trading_scanner.scan_watchlist, timeframe, use_llm, None, None)
    for card in cards:
        await _broadcast_live({"type": "report_card", **card})
    return {"ok": True, "count": len(cards), "reports": cards}


@app.get("/trading/live/status")
def trading_live_status_api():
    return trading_live.live_feed.get_status()


@app.get("/trading/network/ip")
async def trading_network_ip_api():
    """Check current public IPv4 against optional ANGEL_WHITELISTED_IP (read-only)."""
    import urllib.request

    whitelisted = (os.getenv("ANGEL_WHITELISTED_IP") or "").strip()

    def _fetch_ip() -> str:
        with urllib.request.urlopen("https://api.ipify.org?format=text", timeout=4) as resp:
            return resp.read().decode("utf-8").strip()

    current_ip = ""
    err = ""
    try:
        current_ip = await asyncio.to_thread(_fetch_ip)
    except Exception as exc:
        err = str(exc)[:120]

    ip_match = bool(whitelisted and current_ip and current_ip == whitelisted)
    if not whitelisted:
        advice = "No static IP set. Use Option A (manual ticket in Angel One app) or whitelist a static IPv4 for Option B API orders."
    elif ip_match:
        advice = "IP matches whitelisted static IPv4 — Option B SmartAPI orders allowed."
    elif current_ip:
        advice = f"Wi-Fi/network changed ({current_ip} != {whitelisted}). Use Option A (manual in Angel One app) or switch to whitelisted network."
    else:
        advice = "Could not detect public IPv4. Option A still works for manual trades."
    return {
        "current_ip": current_ip,
        "whitelisted_ip": whitelisted,
        "ip_match": ip_match,
        "option_a_ready": True,
        "option_b_creds_ready": bool(
            all((os.getenv(k) or "").strip() for k in ("ANGEL_API_KEY", "ANGEL_CLIENT_CODE", "ANGEL_PIN", "ANGEL_TOTP_SECRET"))
        ),
        "advice": advice,
        "error": err,
    }


class ManualLiveLogRequest(BaseModel):
    symbol: str
    side: str = "BUY"
    entry: float
    stop_loss: float
    target: float | None = None
    qty: int = 1
    strategy: str = "manual_option_a"
    reason: str = ""
    emotion_note: str = ""


@app.post("/trading/manual/log")
def trading_manual_log_api(req: ManualLiveLogRequest):
    """Option A: log a trade placed manually in Angel One app/Chrome into live_trades journal."""
    if req.stop_loss <= 0 or req.entry <= 0 or req.qty <= 0:
        raise HTTPException(status_code=400, detail="entry, stop_loss, and qty must be positive.")
    side = req.side.strip().upper()
    if side not in ("BUY", "SELL"):
        raise HTTPException(status_code=400, detail="side must be BUY or SELL.")
    tid = trading_journal.log_trade(
        mode="live",
        symbol=req.symbol,
        side=side,
        entry=req.entry,
        stop=req.stop_loss,
        target=req.target,
        qty=req.qty,
        strategy=req.strategy,
        reason=req.reason,
        emotion_note=req.emotion_note,
    )
    audit_trading_event("option_a_manual_trade_logged", req.model_dump(), {"mode": "option_a"}, f"live_trade_id={tid}")
    return {"ok": True, "trade_id": tid, "mode": "live"}


@app.post("/trading/live/start")
async def trading_live_start_api():
    ok, msg = trading_live.live_feed.start()
    return {"ok": ok, "message": msg, "status": trading_live.live_feed.get_status()}


@app.post("/trading/live/stop")
async def trading_live_stop_api():
    trading_live.live_feed.stop()
    return {"ok": True, "status": trading_live.live_feed.get_status()}


@app.post("/trading/mode")
async def trading_mode_api(req: TradingModeRequest):
    ok, msg, st = set_trading_mode(req.mode, confirmed=req.confirmed)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    await _broadcast_live({"type": "status", **st})
    await _broadcast_trading({"type": "status", **st})
    return {"ok": True, "message": msg, "status": st}


@app.post("/trading/kill")
@app.post("/kill")
async def trading_kill_api(req: TradingKillRequest | None = None):
    reason = (req.reason if req else "Manual kill switch") or "Manual kill switch"
    st = trigger_kill_switch(reason=reason)
    cancel_summary = await asyncio.to_thread(get_live_broker().cancel_all_open_orders)
    await _resolve_trading_approvals(False)
    await _broadcast_live({"type": "kill_switch", **st, "cancelled": cancel_summary})
    await _broadcast_trading({"type": "kill_switch", **st})
    return {"ok": True, "status": st, "cancelled_orders": cancel_summary}


@app.post("/trading/kill/reset")
async def trading_kill_reset_api(req: TradingKillRequest):
    ok, msg, st = reset_kill_switch(confirmed=req.confirmed)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    await _broadcast_live({"type": "kill_switch", **st})
    await _broadcast_trading({"type": "kill_switch", **st})
    return {"ok": True, "message": msg, "status": st}


@app.websocket("/ws/live")
async def trading_live_ws(ws: WebSocket):
    origin = (ws.headers.get("origin") or "").rstrip("/")
    if origin not in ALLOWED_ORIGINS:
        await ws.close(code=1008)
        return
    await ws.accept()
    _live_clients.add(ws)
    try:
        await ws.send_json({"type": "status", **get_trading_status(), **trading_live.live_feed.get_status()})
        while True:
            raw = await ws.receive_text()
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            if msg.get("type") == "ping":
                await ws.send_json({"type": "pong", "ts": int(time.time() * 1000)})
    except WebSocketDisconnect:
        pass
    finally:
        _live_clients.discard(ws)


@app.websocket("/ws/trading")
async def trading_chat_ws(ws: WebSocket):
    origin = (ws.headers.get("origin") or "").rstrip("/")
    if origin not in ALLOWED_ORIGINS:
        await ws.close(code=1008)
        return
    await ws.accept()
    _trading_clients.add(ws)
    chat_queue: asyncio.Queue[str] = asyncio.Queue()
    stop_event = threading.Event()
    approval_future: asyncio.Future[bool] | None = None

    await ws.send_json({"type": "status", **get_trading_status()})

    async def _send(payload: dict) -> None:
        await _broadcast_trading(payload, ensure_ws=ws)

    async def _request_trading_approval(req: dict, timeout_s: float = 60.0) -> bool:
        nonlocal approval_future
        loop = asyncio.get_running_loop()
        approval_future = loop.create_future()
        _active_trading_approval_futures.add(approval_future)
        await _send(req)
        try:
            return await asyncio.wait_for(approval_future, timeout=timeout_s)
        except asyncio.TimeoutError:
            await _broadcast_trading({"type": "approval_resolved", "approved": False})
            return False
        finally:
            _active_trading_approval_futures.discard(approval_future)
            approval_future = None

    async def _process_trading_turn(text: str) -> None:
        lock = _get_trading_lock()
        async with lock:
            stop_event.clear()
            await _send({"type": "turn_start", "text": text})
            save_trading_message("user", text)

            notes = await asyncio.to_thread(recall_trading_notes, text, 5)
            news_ctx = await asyncio.to_thread(trading_news.format_news_context, 6)
            status = get_trading_status()
            recent = await asyncio.to_thread(clean_trading_history, 12, 6000)
            sys_prompt = (
                TRADING_SYSTEM
                + f"\n\nCurrent Trading Status JSON: {json.dumps(status, ensure_ascii=False)}"
                + (f"\n\n{news_ctx}" if news_ctx else "")
                + (f"\n\nRecalled trading_chat notes:\n{notes}" if notes else "")
            )
            messages = [
                {"role": "system", "content": sys_prompt},
                *recent,
                {"role": "user", "content": text},
            ]

            async def _exec_trading_call(call, _provider):
                name = call.function.name
                args = parse_tool_args(call.function.arguments)
                step_id = await asyncio.to_thread(
                    save_trading_work_step, name, json.dumps(args), "running", ""
                )
                await _send({"type": "step", "tool": name, "args": args, "status": "running"})

                if name == "propose_live_order":
                    ok_card, card_msg, card = build_validated_live_order_card(args)
                    if not ok_card:
                        audit_trading_event("manual_live_proposal_rejected", args, {"ok": False}, card_msg)
                        res = json.dumps({"ok": False, "error": card_msg})
                        await asyncio.to_thread(update_trading_work_step, step_id, "blocked", res)
                        await _send({"type": "step", "tool": name, "status": "error", "result": res})
                        return res, False, None, []
                    approved = await _request_trading_approval(
                        {
                            "type": "permission_request",
                            "tool": "live_order",
                            "input": card,
                            "critical": True,
                            "reason": "LIVE MONEY ORDER (Angel One) — verify symbol, qty, amount & stop-loss!",
                        },
                        timeout_s=60.0,
                    )
                    if not approved:
                        audit_trading_event("manual_live_order_denied", card, {"approved": False}, "denied")
                        res = json.dumps({"ok": False, "denied": True, "message": "User denied live order."})
                        await asyncio.to_thread(update_trading_work_step, step_id, "denied", res)
                        await _send({"type": "step", "tool": name, "status": "denied", "result": res})
                        return res, False, None, []
                    # Execute ONLY the exact validated card values (never re-generated by LLM!)
                    exec_res = await asyncio.to_thread(execute_approved_live_order, card)
                    res = json.dumps(exec_res, ensure_ascii=False)
                    step_status = "done" if exec_res.get("ok") else "error"
                    await asyncio.to_thread(update_trading_work_step, step_id, step_status, res)
                    await _send({"type": "step", "tool": name, "status": step_status, "result": res})
                    return res[:4000], False, None, []

                if name in TRADING_TOOLS_NEEDING_APPROVAL:
                    approved = await _request_trading_approval(
                        {
                            "type": "permission_request",
                            "tool": name,
                            "input": args,
                            "reason": f"Trading tool '{name}' modifies trading settings.",
                        },
                        timeout_s=60.0,
                    )
                    if not approved:
                        res = f"User denied '{name}'."
                        await asyncio.to_thread(update_trading_work_step, step_id, "denied", res)
                        await _send({"type": "step", "tool": name, "status": "denied", "result": res})
                        return res, False, None, []

                res = await asyncio.to_thread(run_trading_tool, name, args)
                step_status = "error" if str(res).startswith("Error:") else "done"
                await asyncio.to_thread(update_trading_work_step, step_id, step_status, str(res))
                await _send({"type": "step", "tool": name, "status": step_status, "result": str(res)})
                if name == "set_watchlist" and step_status == "done":
                    st_now = get_trading_status()
                    await _broadcast_live({"type": "status", **st_now})
                    await _broadcast_trading({"type": "status", **st_now})
                if name == "analyze_symbol" and step_status == "done":
                    try:
                        parsed_res = json.loads(str(res))
                        if parsed_res.get("chart_url"):
                            await _broadcast_live({"type": "chart_analysis", **parsed_res})
                            await _send({"type": "chart_analysis", **parsed_res})
                    except Exception:
                        pass
                return str(res)[:4000], False, None, []

            try:
                reply, _prov = await run_agent_loop(
                    messages=messages,
                    tools=TRADING_TOOLS,
                    user_text=text,
                    execute_call=_exec_trading_call,
                    ask_fn=ask,
                    step_limit=TRADING_STEP_LIMIT,
                    stop_event=stop_event,
                )
            except InterruptedError:
                reply = "Stopped by user."
            except RuntimeError as exc:
                reply = format_provider_error(exc)
            except Exception as exc:
                logger.exception("Trading chat turn failed")
                reply = f"Error: {exc}"

            save_trading_message("assistant", reply)
            await _send({"type": "message", "text": reply})

    async def _worker() -> None:
        while True:
            txt = await chat_queue.get()
            try:
                await _process_trading_turn(txt)
            finally:
                chat_queue.task_done()

    worker_task = asyncio.create_task(_worker())
    try:
        while True:
            payload = json.loads(await ws.receive_text())
            if payload.get("type") == "stop":
                stop_event.set()
                await _resolve_trading_approvals(False, exclude=ws)
                continue
            if "approved" in payload and _active_trading_approval_futures:
                await _resolve_trading_approvals(payload.get("approved") is True, exclude=ws)
                continue
            txt = (payload.get("text") or "").strip()
            if txt:
                await _broadcast_trading({"type": "user_message", "text": txt}, exclude=ws)
                await chat_queue.put(txt)
    except WebSocketDisconnect:
        pass
    finally:
        stop_event.set()
        if approval_future is not None and not approval_future.done():
            _active_trading_approval_futures.discard(approval_future)
            approval_future.set_result(False)
        worker_task.cancel()
        try:
            await worker_task
        except asyncio.CancelledError:
            pass
        _trading_clients.discard(ws)


# Keep this last, after all API routes
if Path("client/dist").is_dir():
    app.mount("/", StaticFiles(directory="client/dist", html=True), name="static")
