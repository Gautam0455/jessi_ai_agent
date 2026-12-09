import ctypes
import ctypes.wintypes as wt
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import webbrowser
from pathlib import Path
from dotenv import load_dotenv
import mss
import mss.tools

from server import fs_ops, ui_control

load_dotenv()

FULL_PERMISSION = os.getenv("FULL_PERMISSION", "true").lower() in ("1", "true", "yes")

_WIN32_HELPER = """
Add-Type -AssemblyName System.Windows.Forms
Add-Type @"
using System;
using System.Runtime.InteropServices;
public class WinFocus {
    [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);
    [DllImport("user32.dll")] public static extern void keybd_event(byte bVk, byte bScan, uint dwFlags, UIntPtr dwExtraInfo);
    public static void Focus(IntPtr hWnd) {
        ShowWindow(hWnd, 9);
        keybd_event(0x12, 0, 0, UIntPtr.Zero);
        keybd_event(0x12, 0, 2, UIntPtr.Zero);
        SetForegroundWindow(hWnd);
    }
}
"@
"""


def _run_ps(script: str, extra_env: dict | None = None, timeout: int = 30) -> str:
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    r = subprocess.run(
        ["powershell", "-NoProfile", "-STA", "-Command", script],
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
    )
    if r.returncode != 0 and r.stderr.strip():
        raise RuntimeError(r.stderr.strip())
    return (r.stdout + r.stderr).strip()


def _focus_window(hwnd: int) -> None:
    user32 = ctypes.windll.user32
    user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    user32.keybd_event(0x12, 0, 0, 0)  # VK_MENU down to permit foreground switch
    user32.keybd_event(0x12, 0, 2, 0)
    user32.SetForegroundWindow(hwnd)


def _set_clipboard(text: str) -> None:
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    user32.OpenClipboard.argtypes = [wt.HWND]
    user32.EmptyClipboard.argtypes = []
    user32.SetClipboardData.argtypes = [wt.UINT, wt.HANDLE]
    user32.SetClipboardData.restype = wt.HANDLE
    user32.CloseClipboard.argtypes = []
    kernel32.GlobalAlloc.argtypes = [wt.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wt.HGLOBAL
    kernel32.GlobalLock.argtypes = [wt.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wt.HGLOBAL]
    kernel32.GlobalFree.argtypes = [wt.HGLOBAL]

    raw = (text + "\0").encode("utf-16-le")
    for _ in range(5):
        if user32.OpenClipboard(0):
            try:
                user32.EmptyClipboard()
                h_mem = kernel32.GlobalAlloc(0x0002, len(raw))  # GMEM_MOVEABLE
                if not h_mem:
                    raise RuntimeError("GlobalAlloc failed")
                ptr = kernel32.GlobalLock(h_mem)
                try:
                    ctypes.memmove(ptr, raw, len(raw))
                finally:
                    kernel32.GlobalUnlock(h_mem)
                if not user32.SetClipboardData(13, h_mem):  # CF_UNICODETEXT = 13
                    kernel32.GlobalFree(h_mem)
                    raise RuntimeError("SetClipboardData failed")
                return
            finally:
                user32.CloseClipboard()
        time.sleep(0.04)
    raise RuntimeError("Clipboard is busy")


def _send_vks(*vks: int) -> None:
    user32 = ctypes.windll.user32
    for vk in vks:
        user32.keybd_event(vk, 0, 0, 0)
    time.sleep(0.02)
    for vk in reversed(vks):
        user32.keybd_event(vk, 0, 2, 0)


def _enum_windows() -> list[tuple[int, int, str, str]]:
    """Return list of (hwnd, pid, process_name, title) for visible top-level windows."""
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    results: list[tuple[int, int, str, str]] = []

    def _proc_name(pid: int) -> str:
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(260)
            size = wt.DWORD(260)
            if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return Path(buf.value).name
            return ""
        finally:
            kernel32.CloseHandle(handle)

    def _callback(hwnd, _lparam):
        if user32.IsWindowVisible(hwnd):
            length = user32.GetWindowTextLengthW(hwnd)
            if length > 0:
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                pid = wt.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                results.append((int(hwnd), int(pid.value), _proc_name(pid.value), buf.value))
        return True

    enum_proc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)(_callback)
    user32.EnumWindows(enum_proc, 0)
    return results


def _find_cursor_exe() -> str:
    candidates = [
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "cursor" / "Cursor.exe",
        Path(os.environ.get("ProgramFiles", "")) / "cursor" / "Cursor.exe",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return shutil.which("cursor") or "cursor"


def run_shell(command):
    r = subprocess.run(command, shell=True, capture_output=True, text=True, timeout=30)
    return r.stdout + r.stderr


def run_python(code):
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30)
    return r.stdout + r.stderr


def read_file(path):
    return Path(path).read_text(encoding="utf-8", errors="replace")


def write_file(path, content):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return f"Written to {path}"


def list_directory(path):
    return "\n".join(str(p) for p in Path(path).iterdir())


def open_url(url):
    if not url.startswith(("http://", "https://")):
        return "Only web links are allowed."
    webbrowser.open(url)
    return f"Opened {url}"


def take_screenshot():
    with mss.mss() as sct:  # saved locally, not sent to the AI
        img = sct.grab(sct.monitors[0])
        mss.tools.to_png(img.rgb, img.size, output="screenshot.png")
    return "Saved screenshot.png"


def open_app(name_or_path):
    target = name_or_path.strip()
    if target.lower() == "cursor":
        target = _find_cursor_exe()
    subprocess.Popen(f'start "" "{target}"', shell=True)
    return f"Launched {name_or_path}"


def list_windows():
    windows = _enum_windows()
    if not windows:
        return "No visible desktop windows found in current desktop session."
    return "\n".join(f"{hwnd} | {proc or 'unknown'} | {title}" for hwnd, _pid, proc, title in windows)


def focus_and_type(window_query, text, press_enter="true", hwnd=""):
    q = window_query.strip().lower()
    aliases = [q]
    if q in ("cmd", "command prompt", "terminal"):
        aliases.extend(["cmd.exe", "command prompt", "windowsterminal.exe", "powershell"])

    own_console = int(ctypes.windll.kernel32.GetConsoleWindow() or 0)
    matches = []
    for win_hwnd, _pid, proc, title in _enum_windows():
        if win_hwnd == own_console:
            continue
        title_lower = title.lower()
        if any(skip in title_lower for skip in ("jessi server", "jessi launcher", "jessi side", "start_jessi", "uvicorn")):
            continue
        if hwnd and str(win_hwnd) == str(hwnd).strip():
            matches = [(win_hwnd, proc, title)]
            break
        haystack = f"{proc} {title}".lower()
        if any(a in haystack for a in aliases):
            matches.append((win_hwnd, proc, title))

    if not matches:
        return (
            f"No separate open window matching '{window_query}' was found "
            "(skipping Jessi's own server window). Open a separate CMD/app window first, "
            "or run `open_app` to launch one."
        )

    if len(matches) > 1 and not str(hwnd).strip():
        options = "\n".join(
            f"{i}. hwnd={h} | {p or 'unknown'} | {t}"
            for i, (h, p, t) in enumerate(matches, start=1)
        )
        return (
            f"Multiple open windows match '{window_query}'. Ask the user which window to use, "
            f"then call `focus_and_type` again with that window's `hwnd`:\n{options}"
        )

    target_hwnd, proc, title = matches[0]
    _focus_window(target_hwnd)
    time.sleep(0.08)
    _set_clipboard(text)
    if proc.lower() == "windowsterminal.exe":
        _send_vks(0x11, 0x10, 0x56)  # Ctrl+Shift+V
    else:
        _send_vks(0x11, 0x56)  # Ctrl+V
    if str(press_enter).lower() in ("true", "1", "yes"):
        time.sleep(0.05)
        _send_vks(0x0D)  # Enter
    return f"Focused '{title}' ({proc}) and typed text."


def type_text(text, press_enter="false"):
    _set_clipboard(text)
    _send_vks(0x11, 0x56)  # Ctrl+V
    if str(press_enter).lower() in ("true", "1", "yes"):
        time.sleep(0.05)
        _send_vks(0x0D)  # Enter
    return "Typed text into active window."


def press_keys(keys):
    script = """
Add-Type -AssemblyName System.Windows.Forms
[System.Windows.Forms.SendKeys]::SendWait($env:JESSI_KEYS)
"""
    _run_ps(script, extra_env={"JESSI_KEYS": keys})
    return f"Sent keys: {keys}"


def cursor_prompt(prompt, project_path="", submit="true"):
    cursor_exe = _find_cursor_exe()
    args = [cursor_exe]
    if project_path and project_path.strip():
        args.append(project_path.strip())

    subprocess.Popen(args, shell=cursor_exe.lower().endswith(".cmd"))

    cursor_hwnd = None
    deadline = time.time() + 6.0
    while time.time() < deadline:
        cursor_hwnd = _find_window("cursor", exclude_substrings=("jessi", "uvicorn"))
        if cursor_hwnd:
            break
        time.sleep(0.2)
    if not cursor_hwnd:
        raise RuntimeError("Cursor window did not open in time.")

    _focus_window(cursor_hwnd)
    time.sleep(0.4)
    _set_clipboard(prompt)
    _send_vks(0x11, 0x4C)  # Ctrl+L
    time.sleep(0.25)
    _send_vks(0x11, 0x56)  # Ctrl+V
    if str(submit).lower() in ("true", "1", "yes"):
        time.sleep(0.08)
        _send_vks(0x0D)  # Enter
    return "Opened Cursor and wrote prompt into Cursor AI chat."


def _resolve_step_path(raw_path: str, resolved_map: dict[str, Path]) -> Path:
    raw = str(raw_path or "").strip()
    return resolved_map.get(raw.lower(), Path(raw))


def build_live_listing(folder_path: Path, highlight: str = "") -> dict:
    """Build a live_listing WebSocket payload for folder_path."""
    entries = fs_ops.list_dir(folder_path)
    hi_lower = highlight.strip().lower()
    decorated = [
        {**entry, "highlight": bool(hi_lower and entry["name"].lower() == hi_lower)}
        for entry in entries
    ]
    breadcrumb = [p.rstrip("\\/") or p for p in folder_path.parts]
    active_drive = folder_path.drive or (breadcrumb[0] if breadcrumb else "")
    return {
        "type": "live_listing",
        "path": str(folder_path),
        "breadcrumb": breadcrumb,
        "drives": fs_ops.list_drives(),
        "active_drive": active_drive,
        "entries": decorated,
    }


def describe_fs_step_approval(step: dict) -> tuple[bool, bool, str]:
    """Return (needs_approval, critical, reason) for a single fs_plan step."""
    action = str(step.get("action") or "").strip().lower()
    path = str(step.get("path") or "").strip()
    if action == "delete":
        mode = str(step.get("mode") or os.getenv("DELETE_MODE", "recycle")).strip().lower()
        if mode == "permanent":
            return (
                True,
                True,
                f"WARNING: Permanently delete '{path}'? This bypasses the Recycle Bin and cannot be undone.",
            )
        return True, True, f"Move '{path}' to Recycle Bin?"
    if action in ("move", "rename"):
        new_path = str(step.get("new_path") or "").strip()
        return True, False, f"{action.title()} '{path}' to '{new_path}'?"
    return False, False, ""


def _resolve_existing_target(target: Path, resolved_map: dict[str, Path]) -> tuple[Path | None, str | None, list[dict]]:
    """Resolve exact/fuzzy match inside target.parent; return (matched_path, error_msg, parent_entries)."""
    safe_target = fs_ops.resolve_safe(target)
    if safe_target.exists():
        resolved_map[str(target).lower()] = safe_target
        return safe_target, None, fs_ops.list_dir(safe_target.parent)

    matches = fs_ops.find_matches(safe_target.parent, safe_target.name)
    parent_entries = fs_ops.list_dir(safe_target.parent)
    if not matches:
        names = ", ".join(e["name"] for e in parent_entries[:20]) or "(empty)"
        return None, f"No match found for '{safe_target.name}' in {safe_target.parent}. Entries: {names}", parent_entries
    if len(matches) > 1:
        names = ", ".join(m["name"] for m in matches)
        return None, f"needs_choice: Multiple matches for '{safe_target.name}' in {safe_target.parent}: {names}", parent_entries
    matched = safe_target.parent / matches[0]["name"]
    resolved_map[str(target).lower()] = matched
    return matched, None, parent_entries


def execute_fs_step(step: dict, resolved_map: dict[str, Path], user_command: str = "") -> dict:
    """Execute one fs_plan step and return {status, message, events, parent_dir}."""
    action = str(step.get("action") or "").strip().lower()
    raw_path = str(step.get("path") or "").strip()
    target = _resolve_step_path(raw_path, resolved_map)
    events: list[dict] = []

    if action in ("open_drive", "list_dir", "navigate"):
        resolved = fs_ops.resolve_browse_path(target)
        listing = build_live_listing(resolved)
        events.append(listing)
        return {
            "status": "done",
            "message": f"Opened {resolved} ({len(listing['entries'])} items)",
            "events": events,
            "parent_dir": resolved,
            "resolved_path": resolved,
        }

    if action == "select":
        matched, err, _parent_entries = _resolve_existing_target(target, resolved_map)
        parent = fs_ops.resolve_browse_path(target.parent)
        if err:
            events.append(build_live_listing(parent))
            return {
                "status": "error",
                "message": err,
                "events": events,
                "parent_dir": parent,
            }
        events.append(build_live_listing(matched.parent, highlight=matched.name))
        events.append({"type": "live_cursor", "path": str(matched.parent), "target": matched.name})
        return {
            "status": "done",
            "message": f"Selected {matched}",
            "events": events,
            "parent_dir": matched.parent,
            "resolved_path": matched,
        }

    if action == "create_folder":
        created = fs_ops.create_folder(target)
        fs_ops.audit_log(user_command, "create_folder", str(created), "ok")
        events.append(build_live_listing(created.parent, highlight=created.name))
        events.append({"type": "live_cursor", "path": str(created.parent), "target": created.name})
        return {
            "status": "done",
            "message": f"Created folder {created}",
            "events": events,
            "parent_dir": created.parent,
            "resolved_path": created,
        }

    if action == "rename":
        new_path = str(step.get("new_path") or "").strip()
        dst = fs_ops.rename(target, new_path)
        fs_ops.audit_log(user_command, "rename", f"{target} -> {dst}", "ok")
        events.append(build_live_listing(dst.parent, highlight=dst.name))
        events.append({"type": "live_cursor", "path": str(dst.parent), "target": dst.name})
        return {
            "status": "done",
            "message": f"Renamed to {dst}",
            "events": events,
            "parent_dir": dst.parent,
            "resolved_path": dst,
        }

    if action == "move":
        new_path = str(step.get("new_path") or "").strip()
        dst = fs_ops.move(target, new_path)
        fs_ops.audit_log(user_command, "move", f"{target} -> {dst}", "ok")
        events.append(build_live_listing(dst.parent, highlight=dst.name))
        events.append({"type": "live_cursor", "path": str(dst.parent), "target": dst.name})
        return {
            "status": "done",
            "message": f"Moved to {dst}",
            "events": events,
            "parent_dir": dst.parent,
            "resolved_path": dst,
        }

    if action == "copy":
        new_path = str(step.get("new_path") or "").strip()
        dst = fs_ops.copy(target, new_path)
        fs_ops.audit_log(user_command, "copy", f"{target} -> {dst}", "ok")
        events.append(build_live_listing(dst.parent, highlight=dst.name))
        events.append({"type": "live_cursor", "path": str(dst.parent), "target": dst.name})
        return {
            "status": "done",
            "message": f"Copied to {dst}",
            "events": events,
            "parent_dir": dst.parent,
            "resolved_path": dst,
        }

    if action == "delete":
        matched, err, _parent_entries = _resolve_existing_target(target, resolved_map)
        parent = fs_ops.resolve_browse_path(target.parent)
        if err:
            events.append(build_live_listing(parent))
            return {
                "status": "error",
                "message": err,
                "events": events,
                "parent_dir": parent,
            }
        mode = str(step.get("mode") or os.getenv("DELETE_MODE", "recycle")).strip().lower()
        fs_ops.delete(matched, mode=mode)
        fs_ops.audit_log(user_command, f"delete:{mode}", str(matched), "ok")
        events.append({"type": "live_deleted", "path": str(matched), "mode": mode})
        events.append(build_live_listing(matched.parent))
        return {
            "status": "done",
            "message": f"Deleted {matched} (mode={mode})",
            "events": events,
            "parent_dir": matched.parent,
            "resolved_path": matched,
        }

    if action == "verify":
        safe_target = fs_ops.resolve_safe(target)
        gone = fs_ops.verify_gone(safe_target)
        events.append(build_live_listing(safe_target.parent))
        return {
            "status": "done",
            "message": (
                f"Verified {safe_target} is gone"
                if gone
                else f"Verified {safe_target} exists"
            ),
            "events": events,
            "parent_dir": safe_target.parent,
            "resolved_path": safe_target,
        }

    raise ValueError(f"Unsupported fs_plan action: {action}")


def fs_plan(steps):
    """Execute a file/folder operation plan using safe Python filesystem operations."""
    if not isinstance(steps, list) or not steps:
        return "fs_plan requires a non-empty list of steps."
    resolved_map: dict[str, Path] = {}
    summaries: list[str] = []
    for step in steps:
        res = execute_fs_step(step, resolved_map)
        summaries.append(res["message"])
        if res["status"] != "done":
            break
    return "\n".join(summaries)


def ui_control_enabled() -> bool:
    return os.getenv("UI_CONTROL", "true").lower() in ("1", "true", "yes")


def ui_require_approval_for_risky() -> bool:
    return os.getenv("UI_REQUIRE_APPROVAL_FOR_RISKY", "true").lower() in ("1", "true", "yes")


def ui_action_delay_ms() -> int:
    try:
        return max(300, int(os.getenv("UI_ACTION_DELAY_MS", "400")))
    except ValueError:
        return 400


def _to_bool(val, default: bool = False) -> bool:
    if val is None or val == "":
        return default
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in ("1", "true", "yes")


def _to_screen_xy(x, y) -> tuple[int, int]:
    fx, fy = float(x), float(y)
    cap = ui_control.get_last_capture()
    if cap and cap.mapping:
        return cap.mapping.image_to_screen(fx, fy)
    return round(fx), round(fy)


def _parse_xy_arg(val) -> tuple[float, float]:
    if isinstance(val, dict):
        return float(val["x"]), float(val["y"])
    if isinstance(val, (list, tuple)) and len(val) >= 2:
        return float(val[0]), float(val[1])
    if isinstance(val, str):
        parts = [p.strip() for p in val.replace(";", ",").split(",") if p.strip()]
        if len(parts) >= 2:
            return float(parts[0]), float(parts[1])
    raise ValueError(f"Invalid coordinate value: {val!r}")


def resolve_ui_click_target(args: dict | None) -> tuple[int | None, int | None, str, dict | None, str | None]:
    """Resolve (screen_x, screen_y, target_label, element_info, error_msg) for ui_click."""
    args = args or {}
    element_id = args.get("element_id")
    text = str(args.get("text") or "").strip()
    window_query = str(args.get("window_query") or "").strip()
    raw_x = args.get("x")
    raw_y = args.get("y")

    if element_id not in (None, ""):
        try:
            eid = int(str(element_id).strip())
        except ValueError:
            return None, None, f"element #{element_id}", None, f"Invalid element_id: {element_id}"
        cap = ui_control.get_last_capture()
        marks = cap.marks if cap else []
        matched = next((m for m in marks if m.get("id") == eid), None)
        if not matched:
            return (
                None,
                None,
                f"element #{eid}",
                None,
                f"Element #{eid} was not found in the latest screenshot. Take a fresh ui_screenshot first.",
            )
        r = matched["rect"]
        raw_name = str(matched.get("name") or "").strip()
        ctype = str(matched.get("control_type") or "Element").strip() or "Element"
        label = raw_name if raw_name and raw_name.lower() != "none" else f"{ctype} #{eid}"
        return int(r["cx"]), int(r["cy"]), label, matched, None

    if text:
        found = ui_control.find_element(window_query=window_query, text=text)
        if not found:
            return (
                None,
                None,
                text,
                None,
                f"Element '{text}' not found in '{window_query or 'active window'}'. Try scrolling or switching tab/window.",
            )
        r = found["rect"]
        return int(r["cx"]), int(r["cy"]), found["name"], found, None

    if raw_x not in (None, "") and raw_y not in (None, ""):
        sx, sy = _to_screen_xy(raw_x, raw_y)
        return sx, sy, f"({raw_x}, {raw_y})", None, None

    return None, None, "", None, "ui_click requires element_id, x/y coordinates, or text."


def _capture_and_store(window_query: str | None = None, pointer: dict[str, int] | None = None):
    cap = ui_control.screen_capture(window_query=window_query, pointer=pointer)
    if cap is not None:
        ui_control.set_last_capture(cap)
    return cap


def _finish_ui_action(
    action: str,
    target: str,
    summary: str,
    user_command: str = "",
    pointer: dict[str, int] | None = None,
    stop_event=None,
    capture_after: bool = True,
    window_title: str = "",
) -> str:
    active_title = window_title or ui_control.get_active_window().get("title", "")
    fs_ops.audit_log(user_command, f"ui_{action}", f"{active_title} :: {target}", "ok")
    if capture_after:
        delay_ms = ui_action_delay_ms()
        ui_control.wait(delay_ms, stop_event=stop_event)
        cap = _capture_and_store(pointer=pointer)
        after_title = cap.active_window.get("title", "") or active_title
        extra = f" Active window: '{after_title}'." if after_title else ""
        if cap.uia_note:
            extra += f" {cap.uia_note}"
        return f"{summary}{extra}".strip()
    return summary


def ui_screenshot(window_query: str = "", **kwargs) -> str:
    if not ui_control_enabled():
        return "disabled"
    user_command = str(kwargs.pop("_user_command", "") or "")
    cap = _capture_and_store(window_query=window_query.strip() or None)
    win_title = cap.active_window.get("title", "")
    fs_ops.audit_log(user_command, "ui_screenshot", win_title or (window_query or "full_screen"), "ok")
    msg = f"Captured screen ({len(cap.marks)} UIA marks). Active window: '{win_title}'."
    if cap.uia_note:
        msg += f" {cap.uia_note}"
    return msg


def ui_click(
    element_id: str | int = "",
    x: str | int | float = "",
    y: str | int | float = "",
    window_query: str = "",
    text: str = "",
    button: str = "left",
    double: str | bool = "false",
    **kwargs,
) -> str:
    if not ui_control_enabled():
        return "disabled"
    user_command = str(kwargs.pop("_user_command", "") or "")
    stop_event = kwargs.pop("_stop_event", None)
    args = {
        "element_id": element_id,
        "x": x,
        "y": y,
        "window_query": window_query,
        "text": text,
    }
    sx, sy, label, _el, err = resolve_ui_click_target(args)
    if err or sx is None or sy is None:
        fs_ops.audit_log(user_command, "ui_click", label or "unknown", f"not_found:{err}")
        _capture_and_store()
        return err or "Element not found."

    is_double = _to_bool(double, default=False)
    ui_control.click(sx, sy, button=str(button or "left"), double=is_double, stop_event=stop_event)
    verb = "Double-clicked" if is_double else "Clicked"
    if x not in (None, "") and y not in (None, ""):
        summary = f"{verb} at screenshot ({x}, {y}) -> real ({sx}, {sy})."
        audit_target = f"screenshot ({x}, {y}) -> real ({sx}, {sy})"
    else:
        summary = f"{verb} '{label}' -> real ({sx}, {sy})."
        audit_target = f"{label} -> real ({sx}, {sy})"
    return _finish_ui_action(
        "click",
        audit_target,
        summary,
        user_command=user_command,
        pointer={"x": sx, "y": sy},
        stop_event=stop_event,
    )


def ui_type(text: str, press_enter: str | bool = "false", **kwargs) -> str:
    if not ui_control_enabled():
        return "disabled"
    user_command = str(kwargs.pop("_user_command", "") or "")
    stop_event = kwargs.pop("_stop_event", None)
    enter = _to_bool(press_enter, default=False)
    msg = ui_control.type_text(str(text), press_enter=enter)
    safe_target = f"len={len(str(text))}"
    return _finish_ui_action(
        "type",
        safe_target,
        msg,
        user_command=user_command,
        stop_event=stop_event,
    )


def ui_hotkey(keys, **kwargs) -> str:
    if not ui_control_enabled():
        return "disabled"
    user_command = str(kwargs.pop("_user_command", "") or "")
    stop_event = kwargs.pop("_stop_event", None)
    msg = ui_control.press_keys(keys)
    key_desc = "+".join(keys) if isinstance(keys, (list, tuple)) else str(keys)
    return _finish_ui_action(
        "hotkey",
        key_desc,
        msg,
        user_command=user_command,
        stop_event=stop_event,
    )


def ui_scroll(
    direction: str = "down",
    amount: str | int = "3",
    x: str | int | float = "",
    y: str | int | float = "",
    **kwargs,
) -> str:
    if not ui_control_enabled():
        return "disabled"
    user_command = str(kwargs.pop("_user_command", "") or "")
    stop_event = kwargs.pop("_stop_event", None)
    dir_low = str(direction or "down").strip().lower()
    amt = max(1, min(20, int(float(amount or 3))))
    dx, dy = 0, 0
    if dir_low == "up":
        dy = amt
    elif dir_low == "down":
        dy = -amt
    elif dir_low == "left":
        dx = -amt
    elif dir_low == "right":
        dx = amt
    else:
        raise ValueError(f"Unsupported scroll direction: {direction}")

    sx, sy = None, None
    pointer = None
    if x not in (None, "") and y not in (None, ""):
        sx, sy = _to_screen_xy(x, y)
        pointer = {"x": sx, "y": sy}

    ui_control.scroll(dx=dx, dy=dy, x=sx, y=sy, stop_event=stop_event)
    return _finish_ui_action(
        "scroll",
        f"{dir_low} x{amt}",
        f"Scrolled {dir_low} ({amt}).",
        user_command=user_command,
        pointer=pointer,
        stop_event=stop_event,
    )


def ui_drag(**kwargs) -> str:
    if not ui_control_enabled():
        return "disabled"
    user_command = str(kwargs.pop("_user_command", "") or "")
    stop_event = kwargs.pop("_stop_event", None)
    if "from" in kwargs and "to" in kwargs:
        fx, fy = _parse_xy_arg(kwargs["from"])
        tx, ty = _parse_xy_arg(kwargs["to"])
    elif "from_x" in kwargs and "from_y" in kwargs and "to_x" in kwargs and "to_y" in kwargs:
        fx, fy = float(kwargs["from_x"]), float(kwargs["from_y"])
        tx, ty = float(kwargs["to_x"]), float(kwargs["to_y"])
    else:
        raise ValueError("ui_drag requires 'from' and 'to' coordinates.")

    sx1, sy1 = _to_screen_xy(fx, fy)
    sx2, sy2 = _to_screen_xy(tx, ty)
    ui_control.drag(sx1, sy1, sx2, sy2, stop_event=stop_event)
    return _finish_ui_action(
        "drag",
        f"({sx1},{sy1})->({sx2},{sy2})",
        f"Dragged from ({sx1}, {sy1}) to ({sx2}, {sy2}).",
        user_command=user_command,
        pointer={"x": sx2, "y": sy2},
        stop_event=stop_event,
    )


def ui_focus(window_query: str, hwnd: str = "", **kwargs) -> str:
    if not ui_control_enabled():
        return "disabled"
    user_command = str(kwargs.pop("_user_command", "") or "")
    stop_event = kwargs.pop("_stop_event", None)
    res = ui_control.focus_window(window_query, hwnd=str(hwnd or ""))
    if not res.get("ok"):
        fs_ops.audit_log(user_command, "ui_focus", window_query, "not_focused")
        return res["message"]
    return _finish_ui_action(
        "focus",
        res.get("title") or window_query,
        res["message"],
        user_command=user_command,
        stop_event=stop_event,
        window_title=res.get("title", ""),
    )


def ui_wait(ms: str | int = "500", **kwargs) -> str:
    if not ui_control_enabled():
        return "disabled"
    user_command = str(kwargs.pop("_user_command", "") or "")
    stop_event = kwargs.pop("_stop_event", None)
    waited = ui_control.wait(int(ms or 500), stop_event=stop_event)
    fs_ops.audit_log(user_command, "ui_wait", f"{waited}ms", "ok")
    cap = _capture_and_store()
    return f"Waited {waited}ms. Active window: '{cap.active_window.get('title', '')}'."


FUNCS = {
    f.__name__: f
    for f in (
        run_shell,
        run_python,
        read_file,
        write_file,
        list_directory,
        open_url,
        take_screenshot,
        open_app,
        list_windows,
        focus_and_type,
        type_text,
        press_keys,
        cursor_prompt,
        fs_plan,
        ui_screenshot,
        ui_click,
        ui_type,
        ui_hotkey,
        ui_scroll,
        ui_drag,
        ui_focus,
        ui_wait,
    )
}


def _tool(name, *params, optional=()):
    all_params = list(params) + list(optional)
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": name.replace("_", " "),
            "parameters": {
                "type": "object",
                "required": list(params),
                "properties": {p: {"type": "string"} for p in all_params},
            },
        },
    }


TOOLS = [
    _tool("run_shell", "command"),
    _tool("run_python", "code"),
    _tool("read_file", "path"),
    _tool("write_file", "path", "content"),
    _tool("list_directory", "path"),
    _tool("open_url", "url"),
    _tool("take_screenshot"),
    _tool("open_app", "name_or_path"),
    _tool("list_windows"),
    _tool("focus_and_type", "window_query", "text", optional=("press_enter", "hwnd")),
    _tool("type_text", "text", optional=("press_enter",)),
    _tool("press_keys", "keys"),
    _tool("cursor_prompt", "prompt", optional=("project_path", "submit")),
    {
        "type": "function",
        "function": {
            "name": "fs_plan",
            "description": (
                "Execute a visual step-by-step file manager plan for browse, create_folder, "
                "rename, move, copy, delete, and verify."
            ),
            "parameters": {
                "type": "object",
                "required": ["steps"],
                "properties": {
                    "steps": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "required": ["action", "path"],
                            "properties": {
                                "action": {
                                    "type": "string",
                                    "enum": [
                                        "open_drive",
                                        "list_dir",
                                        "navigate",
                                        "select",
                                        "create_folder",
                                        "rename",
                                        "move",
                                        "copy",
                                        "delete",
                                        "verify",
                                    ],
                                },
                                "path": {"type": "string"},
                                "new_path": {"type": "string"},
                                "mode": {"type": "string", "enum": ["recycle", "permanent"]},
                            },
                        },
                    }
                },
            },
        },
    },
    _tool("ui_screenshot", optional=("window_query",)),
    {
        "type": "function",
        "function": {
            "name": "ui_click",
            "description": "Click a UI element by element_id from screenshot marks, window_query+text, or x/y screenshot coordinates.",
            "parameters": {
                "type": "object",
                "properties": {
                    "element_id": {"type": "string"},
                    "x": {"type": "string"},
                    "y": {"type": "string"},
                    "window_query": {"type": "string"},
                    "text": {"type": "string"},
                    "button": {"type": "string", "enum": ["left", "right", "middle"]},
                    "double": {"type": "string", "enum": ["true", "false"]},
                },
            },
        },
    },
    _tool("ui_type", "text", optional=("press_enter",)),
    {
        "type": "function",
        "function": {
            "name": "ui_hotkey",
            "description": "Press a keyboard shortcut such as ['ctrl', 'l'] or 'ctrl+l'.",
            "parameters": {
                "type": "object",
                "required": ["keys"],
                "properties": {
                    "keys": {
                        "type": "array",
                        "items": {"type": "string"},
                    }
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ui_scroll",
            "description": "Scroll in a direction (up, down, left, right) optionally at x,y screenshot coordinates.",
            "parameters": {
                "type": "object",
                "required": ["direction"],
                "properties": {
                    "direction": {"type": "string", "enum": ["up", "down", "left", "right"]},
                    "amount": {"type": "string"},
                    "x": {"type": "string"},
                    "y": {"type": "string"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ui_drag",
            "description": "Drag mouse from start screenshot coordinate 'from' to destination 'to' (format 'x,y').",
            "parameters": {
                "type": "object",
                "required": ["from", "to"],
                "properties": {
                    "from": {"type": "string"},
                    "to": {"type": "string"},
                },
            },
        },
    },
    _tool("ui_focus", "window_query", optional=("hwnd",)),
    _tool("ui_wait", optional=("ms",)),
]

NEEDS_APPROVAL = set() if FULL_PERMISSION else (set(FUNCS) - {"list_directory"})

_FORMAT_OPT = r"(?:[a-zA-Z]:\\[^\s\"']*\\|%[^%\s]+%\\)?"
_BLOCKED_DISK_RULES = [
    (
        "Disk/partition format, delete, or wipe command",
        re.compile(
            rf"(?:(?:^|[;&|\n(]\s*|cmd(?:\.exe)?\s+/[ck]\s+)[\"']?{_FORMAT_OPT}format(?:\.com|\.exe)?[\"']?(?=\s|$))"
            rf"|(?:\b{_FORMAT_OPT}format(?:\.com|\.exe)?\s+(?:[a-zA-Z]:|/[a-zA-Z]+))"
            r"|(?:\b(?:format-volume|clear-disk|initialize-disk|remove-partition|reset-physicaldisk|remove-disk|remove-virtualdisk|diskpart)\b)"
            r"|(?:\bcipher\s+/w\b)"
            r"|(?:\bvssadmin\s+delete\b)"
            r"|(?:\bfsutil\s+(?:volume\s+dismount|dirty|file\s+setzero)\b)"
            r"|(?:\bwmic\b[^;&|\n]*\b(?:partition|volume|diskdrive)\b[^;&|\n]*\bdelete\b)",
            re.IGNORECASE,
        ),
    ),
]

_DELETE_RULES = [
    (
        "File/folder deletion command",
        re.compile(
            r"(?:\b(?:del|erase|rmdir|rd|rm|remove-item|clear-content|clc|deltree|clear-recyclebin)\b)"
            r"|(?:(?:^|[;&|\n(]\s*)ri\b)"
            r"|(?:\b(?:System\.IO\.(?:File|Directory))\]?::Delete\b)"
            r"|(?:\brobocopy\b[^;&|\n]*/(?:purge|mir)\b)"
            r"|(?:\bwmic\b[^;&|\n]*\b(?:datafile|fsdir)\b[^;&|\n]*\bdelete\b)"
            r"|(?:\bshutil\.rmtree\b)"
            r"|(?:\bos\.(?:remove|unlink|rmdir|removedirs)\b)"
            r"|(?:\.\s*(?:unlink|rmdir)\s*\()"
            r"|(?:\bsend2trash\b)",
            re.IGNORECASE,
        ),
    ),
]


def _match_rules(text: str, rules: list[tuple[str, re.Pattern]]) -> str | None:
    for label, pattern in rules:
        match = pattern.search(text)
        if match:
            snippet = match.group(0).strip()
            return f"{label} detected ('{snippet}')"
    return None


def _extract_action_text(name: str, args: dict | None) -> str:
    args = args or {}
    if name == "run_shell":
        return str(args.get("command") or "")
    if name == "run_python":
        return str(args.get("code") or "")
    if name in ("focus_and_type", "type_text", "ui_type"):
        return str(args.get("text") or "")
    if name == "ui_hotkey":
        keys = args.get("keys")
        return " ".join(str(k) for k in keys) if isinstance(keys, list) else str(keys or "")
    if name == "open_app":
        return str(args.get("name_or_path") or "")
    return ""


_RISKY_UI_WORDS_RE = re.compile(
    r"\b(?:delete|remove|uninstall|format|reset|erase|pay|purchase|buy|send|submit|"
    r"sign\s+out|disable|install|run\s+as\s+administrator)\b",
    re.IGNORECASE,
)

_RISKY_WINDOW_RE = re.compile(
    r"\b(?:user\s+account\s+control|consent\.exe|checkout|payment|billing|"
    r"credit\s+card|debit\s+card|razorpay|stripe|paypal|1password|bitwarden|"
    r"lastpass|keepass|dashlane|proton\s+pass|credential\s+manager|password\s+manager)\b",
    re.IGNORECASE,
)

UI_ACTION_TOOLS = {"ui_click", "ui_type", "ui_hotkey", "ui_drag", "ui_focus", "ui_scroll"}
UI_TOOLS = UI_ACTION_TOOLS | {"ui_screenshot", "ui_wait"}


def classify_risky_ui_action(
    name: str,
    args: dict | None,
    element_info: dict | None = None,
    active_window: dict | None = None,
) -> str | None:
    """Return a reason if a UI action targets a risky button/field or sensitive window, else None."""
    if name not in UI_ACTION_TOOLS:
        return None
    args = args or {}

    if element_info is None and name == "ui_click" and args.get("element_id") not in (None, ""):
        cap = ui_control.get_last_capture()
        if cap:
            try:
                eid = int(str(args.get("element_id")).strip())
                element_info = next((m for m in cap.marks if m.get("id") == eid), None)
            except ValueError:
                pass

    win = active_window if active_window is not None else ui_control.get_active_window()
    win_text = f"{win.get('title', '')} {win.get('process', '')}".strip()
    win_match = _RISKY_WINDOW_RE.search(win_text)
    if win_match:
        return f"Sensitive window detected ('{win_match.group(0)}')"

    target_parts = [
        str((element_info or {}).get("name") or ""),
        str((element_info or {}).get("automation_id") or ""),
        str(args.get("window_query") or ""),
    ]
    if name == "ui_click":
        target_parts.append(str(args.get("text") or ""))

    combined_target = " ".join(p for p in target_parts if p).strip()
    if combined_target:
        m = _RISKY_UI_WORDS_RE.search(combined_target)
        if m:
            return f"Risky UI action '{m.group(0)}' on '{combined_target}'"
    return None


def classify_blocked_action(name: str, args: dict | None) -> str | None:
    """Return a reason if the tool call is permanently blocked (disk/partition format/delete/wipe), else None."""
    text = _extract_action_text(name, args)
    return _match_rules(text, _BLOCKED_DISK_RULES) if text else None


def classify_delete_action(name: str, args: dict | None) -> str | None:
    """Return a reason if the tool call deletes any file or folder (always requires approval), else None."""
    if name == "fs_plan":
        steps = (args or {}).get("steps") or []
        for step in steps:
            if str(step.get("action") or "").strip().lower() == "delete":
                _, _, reason = describe_fs_step_approval(step)
                return reason
        return None
    text = _extract_action_text(name, args)
    return _match_rules(text, _DELETE_RULES) if text else None


def run_tool(
    name,
    args,
    approved_delete: bool = False,
    approved_risky: bool = False,
    user_command: str = "",
    stop_event=None,
):
    blocked_reason = classify_blocked_action(name, args)
    if blocked_reason:
        raise PermissionError(
            f"Blocked command (always denied): {blocked_reason}"
        )
    delete_reason = classify_delete_action(name, args)
    if delete_reason and not approved_delete:
        raise PermissionError(
            f"File/folder deletion requires explicit user approval: {delete_reason}"
        )
    if ui_require_approval_for_risky() and not approved_risky:
        risky_reason = classify_risky_ui_action(name, args)
        if risky_reason:
            raise PermissionError(
                f"Risky UI action requires explicit user approval: {risky_reason}"
            )
    call_args = dict(args or {})
    if name in UI_TOOLS:
        call_args.setdefault("_user_command", user_command)
        call_args.setdefault("_stop_event", stop_event)
    return FUNCS[name](**call_args)


_PATH_IN_CMD_RE = re.compile(
    r"""["']([a-zA-Z]:[\\/][^"']+)["']|([a-zA-Z]:(?:[\\/][^"'\s;&|<>`]+)+|[a-zA-Z]:[\\/])"""
)


def extract_target_path(name: str, args: dict | None) -> Path | None:
    """Extract the primary filesystem Path targeted by a tool call, if any."""
    args = args or {}
    if name in ("read_file", "write_file", "list_directory"):
        raw = str(args.get("path") or "").strip()
        return Path(raw) if raw else None

    if name == "cursor_prompt":
        raw = str(args.get("project_path") or "").strip()
        return Path(raw) if raw else None

    if name in ("run_shell", "run_python"):
        text = str(args.get("command") or args.get("code") or "")
        candidates = [
            Path((m.group(1) or m.group(2)).strip().rstrip(".,);"))
            for m in _PATH_IN_CMD_RE.finditer(text)
        ]
        for cand in reversed(candidates):
            if cand.exists() or cand.parent.exists():
                return cand
        return candidates[-1] if candidates else None

    return None


def folder_snapshot(target: Path, tool_name: str = "", limit: int = 50) -> dict | None:
    """Return a directory listing snapshot around target for live UI display."""
    if not target.exists():
        if not target.parent.exists():
            return None
        folder = target.parent
        highlight = target.name
    elif target.is_file():
        folder = target.parent
        highlight = target.name
    elif target.is_dir():
        is_empty_sub = target.parent != target and not any(target.iterdir())
        if is_empty_sub and tool_name in ("run_shell", "run_python"):
            folder = target.parent
            highlight = target.name
        else:
            folder = target
            highlight = ""
    else:
        return None

    try:
        children = sorted(
            folder.iterdir(),
            key=lambda p: (not p.is_dir(), p.name.lower()),
        )
    except OSError:
        return None

    entries = []
    if highlight:
        # Put the highlighted item first if present so it is always visible in the UI
        for p in children:
            if p.name.lower() == highlight.lower():
                entries.append({"name": p.name, "is_dir": p.is_dir(), "highlight": True})
                break
    for p in children:
        if len(entries) >= limit:
            break
        if highlight and p.name.lower() == highlight.lower():
            continue
        entries.append({"name": p.name, "is_dir": p.is_dir(), "highlight": False})

    return {
        "target": str(target),
        "folder": str(folder),
        "highlight": highlight,
        "entries": entries,
    }


def reveal_in_explorer(target: Path, tool_name: str = "") -> bool:
    """Open Windows File Explorer at target (selecting newly created items) on the user's desktop."""
    resolved = target if target.exists() else target.parent
    if not resolved.exists():
        return False
    try:
        if resolved.is_file():
            subprocess.Popen(["explorer.exe", f"/select,{resolved}"])
        elif (
            resolved.is_dir()
            and resolved.parent != resolved
            and tool_name in ("run_shell", "run_python")
            and not any(resolved.iterdir())
        ):
            subprocess.Popen(["explorer.exe", f"/select,{resolved}"])
        else:
            subprocess.Popen(["explorer.exe", str(resolved)])
        return True
    except OSError:
        return False


def _find_app_browser() -> str | None:
    candidates = [
        shutil.which("msedge"),
        str(Path(os.environ.get("ProgramFiles(x86)", "")) / "Microsoft" / "Edge" / "Application" / "msedge.exe"),
        str(Path(os.environ.get("ProgramFiles", "")) / "Microsoft" / "Edge" / "Application" / "msedge.exe"),
        shutil.which("chrome"),
        str(Path(os.environ.get("ProgramFiles", "")) / "Google" / "Chrome" / "Application" / "chrome.exe"),
        str(Path(os.environ.get("ProgramFiles(x86)", "")) / "Google" / "Chrome" / "Application" / "chrome.exe"),
        str(Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Chrome" / "Application" / "chrome.exe"),
    ]
    for c in candidates:
        if c and Path(c).is_file():
            return c
    return None


def _get_work_area() -> tuple[int, int, int, int]:
    """Return (left, top, width, height) of primary desktop excluding taskbar."""
    rect = wt.RECT()
    if ctypes.windll.user32.SystemParametersInfoW(48, 0, ctypes.byref(rect), 0):
        return rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top
    w = ctypes.windll.user32.GetSystemMetrics(0)
    h = ctypes.windll.user32.GetSystemMetrics(1)
    return 0, 0, w, h


def _place_window(hwnd: int, x: int, y: int, w: int, h: int, topmost: bool = False, activate: bool = False) -> None:
    user32 = ctypes.windll.user32
    user32.ShowWindow(hwnd, 9)  # SW_RESTORE so maximized/minimized windows resize cleanly
    insert_after = -1 if topmost else 0  # HWND_TOPMOST=-1, HWND_TOP=0
    flags = 0x0040 | (0 if activate else 0x0010)  # SWP_SHOWWINDOW | optional SWP_NOACTIVATE
    user32.SetWindowPos(hwnd, insert_after, x, y, w, h, flags)
    if activate:
        user32.SetForegroundWindow(hwnd)


def _find_window(query: str = "", exclude_substrings: tuple[str, ...] = ()) -> int | None:
    own_console = int(ctypes.windll.kernel32.GetConsoleWindow() or 0)
    q = query.strip().lower()
    for hwnd, _pid, proc, title in _enum_windows():
        if hwnd == own_console:
            continue
        haystack = f"{proc} {title}".lower()
        if any(ex in haystack for ex in exclude_substrings):
            continue
        if not q or q in haystack:
            return hwnd
    return None


def open_side_panel(
    url: str = "http://127.0.0.1:8000/?mode=mini",
    title_hint: str = "Jessi Side",
) -> int | None:
    """Open (or reuse) a compact Always-On-Top Jessi Side command panel on the right edge."""
    work_x, work_y, work_w, work_h = _get_work_area()
    side_w = min(380, max(320, work_w // 4))
    side_x = work_x + work_w - side_w

    side_hwnd = _find_window(title_hint)
    if not side_hwnd:
        browser = _find_app_browser()
        if not browser:
            return None
        profile_dir = Path(tempfile.gettempdir()) / "jessi_side_profile"
        profile_dir.mkdir(parents=True, exist_ok=True)
        subprocess.Popen(
            [
                browser,
                f"--app={url}",
                f"--user-data-dir={profile_dir}",
                "--new-window",
                f"--window-size={side_w},{work_h}",
            ]
        )
        deadline = time.time() + 4.0
        while time.time() < deadline:
            side_hwnd = _find_window(title_hint)
            if side_hwnd:
                break
            time.sleep(0.2)

    if side_hwnd:
        _place_window(side_hwnd, side_x, work_y, side_w, work_h, topmost=True, activate=False)
    return side_hwnd


def arrange_app_and_side_panel(
    app_query: str = "",
    side_url: str = "http://127.0.0.1:8000/?mode=mini",
    title_hint: str = "Jessi Side",
) -> dict:
    """Place the target app across the main left area and Jessi Side panel on the right edge."""
    work_x, work_y, work_w, work_h = _get_work_area()
    side_w = min(380, max(320, work_w // 4))
    app_w = max(480, work_w - side_w)

    side_hwnd = open_side_panel(url=side_url, title_hint=title_hint)

    skip = ("jessi side", "jessi launcher", "jessi server", "start_jessi", "uvicorn", title_hint.lower())
    app_hwnd = None
    if app_query.strip():
        deadline = time.time() + 2.5
        while time.time() < deadline:
            app_hwnd = _find_window(app_query, exclude_substrings=skip)
            if app_hwnd:
                break
            time.sleep(0.2)
    else:
        app_hwnd = _find_window("", exclude_substrings=skip + ("jessi ai",))

    if app_hwnd and app_hwnd != side_hwnd:
        _place_window(app_hwnd, work_x, work_y, app_w, work_h, topmost=False, activate=True)

    return {"side_hwnd": side_hwnd, "app_hwnd": app_hwnd}
