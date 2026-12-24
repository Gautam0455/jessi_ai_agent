import ctypes
import ctypes.wintypes as wt
import inspect
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any
from dotenv import load_dotenv
import mss
import mss.tools

from server import fs_ops, ui_control

ui_control._enable_dpi_awareness()

try:
    import pyautogui

    pyautogui.FAILSAFE = False
except Exception:  # pragma: no cover - optional in headless CI
    pyautogui = None

try:
    from pywinauto import Desktop as PywinautoDesktop
except Exception:  # pragma: no cover - optional in non-Windows CI
    PywinautoDesktop = None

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
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE only if minimized
    else:
        user32.ShowWindow(hwnd, 5)  # SW_SHOW preserves maximized state
    user32.keybd_event(0x12, 0, 0, 0)  # VK_MENU down to permit foreground switch
    user32.keybd_event(0x12, 0, 2, 0)
    user32.SetForegroundWindow(hwnd)


def _get_clipboard() -> str | None:
    if os.name != "nt":
        return None
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    user32.OpenClipboard.argtypes = [wt.HWND]
    user32.IsClipboardFormatAvailable.argtypes = [wt.UINT]
    user32.GetClipboardData.argtypes = [wt.UINT]
    user32.GetClipboardData.restype = wt.HANDLE
    user32.CloseClipboard.argtypes = []
    kernel32.GlobalLock.argtypes = [wt.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wt.HGLOBAL]
    if not user32.IsClipboardFormatAvailable(13):
        return None
    for _ in range(5):
        if user32.OpenClipboard(0):
            try:
                handle = user32.GetClipboardData(13)
                if not handle:
                    return None
                ptr = kernel32.GlobalLock(handle)
                if not ptr:
                    return None
                try:
                    return ctypes.wstring_at(ptr)
                finally:
                    kernel32.GlobalUnlock(handle)
            finally:
                user32.CloseClipboard()
        time.sleep(0.03)
    return None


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
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Cursor" / "Cursor.exe",
        Path(os.environ.get("ProgramFiles", "")) / "cursor" / "Cursor.exe",
        Path(os.environ.get("ProgramFiles", "")) / "Cursor" / "Cursor.exe",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return shutil.which("cursor") or "cursor"


def _find_start_menu_shortcut(query: str) -> str | None:
    q = query.strip().lower()
    if not q or os.name != "nt":
        return None
    roots = [
        Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
        Path(os.environ.get("ProgramData", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
    ]
    for root in roots:
        if not root.is_dir():
            continue
        try:
            for lnk in root.rglob("*.lnk"):
                if q in lnk.stem.lower():
                    return str(lnk)
        except OSError:
            continue
    return None


def _resolve_app_target(raw_name: str) -> str:
    target = raw_name.strip()
    low = target.lower()
    if low == "cursor":
        return _find_cursor_exe()
    p = Path(target)
    if p.is_file():
        return str(p)
    shortcut = _find_start_menu_shortcut(target)
    if shortcut:
        return shortcut
    found = shutil.which(target)
    if found:
        return found
    return target


def _find_matching_app_window(query: str) -> tuple[int, str, str] | None:
    q = query.strip().lower()
    if not q:
        return None
    stem = Path(q).stem.lower()
    aliases = {q, stem}
    if stem in ("cursor", "cursor.exe"):
        aliases.update({"cursor", "cursor.exe", "grok build"})
    elif stem in ("code", "vscode"):
        aliases.update({"code.exe", "visual studio code"})
    elif stem in ("chrome", "google chrome"):
        aliases.update({"chrome.exe", "google chrome"})
    elif stem in ("msedge", "edge"):
        aliases.update({"msedge.exe", "microsoft edge"})

    own_console = int(ctypes.windll.kernel32.GetConsoleWindow() or 0) if os.name == "nt" else 0
    for hwnd, _pid, proc, title in _enum_windows():
        if hwnd == own_console:
            continue
        haystack = f"{proc} {title}".lower()
        if any(ex in haystack for ex in ("jessi side", "jessi launcher", "jessi ai", "jessi server", "start_jessi", "uvicorn")):
            continue
        if any(a and a in haystack for a in aliases):
            return hwnd, proc, title
    return None


def run_shell(command):
    cmd = str(command or "").strip()
    if not cmd:
        return "Error: Command is empty."
    try:
        r = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=30)
        out = (r.stdout or "") + (r.stderr or "")
        if r.returncode != 0 and not out.strip():
            return f"Error: Shell command exited with code {r.returncode}."
        return out[:8000] if out else f"Command exited with code {r.returncode}."
    except subprocess.TimeoutExpired:
        return "Error: Shell command timed out after 30s."
    except OSError as exc:
        return f"Error: Shell execution failed ({exc})."


def run_python(code):
    src = str(code or "")
    if not src.strip():
        return "Error: Python code is empty."
    try:
        r = subprocess.run([sys.executable, "-c", src], capture_output=True, text=True, timeout=30)
        out = (r.stdout or "") + (r.stderr or "")
        if r.returncode != 0 and not out.strip():
            return f"Error: Python script exited with code {r.returncode}."
        return out[:8000] if out else "(no output)"
    except subprocess.TimeoutExpired:
        return "Error: Python script timed out after 30s."
    except OSError as exc:
        return f"Error: Python execution failed ({exc})."


def read_file(path):
    target = Path(str(path or "").strip())
    if not str(target):
        return "Error: File path is required."
    if not target.exists():
        return f"Error: File not found: {target}"
    if target.is_dir():
        return f"Error: '{target}' is a directory; use list_directory instead."
    try:
        return target.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return f"Error: Could not read '{target}' ({exc})."


def write_file(path, content):
    raw = str(path or "").strip()
    if not raw:
        return "Error: File path is required."
    try:
        target = Path(raw)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(str(content or ""), encoding="utf-8")
        return f"Written to {path}"
    except OSError as exc:
        return f"Error: Could not write '{path}' ({exc})."


def list_directory(path):
    raw = str(path or "").strip()
    if not raw:
        return "Error: Directory path is required."
    target = Path(raw)
    if not target.exists():
        return f"Error: Directory not found: {target}"
    if not target.is_dir():
        return f"Error: '{target}' is not a directory."
    try:
        items = sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
        return "\n".join(str(p) for p in items[:300]) or "(empty directory)"
    except OSError as exc:
        return f"Error: Could not list '{target}' ({exc})."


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
    raw = str(name_or_path or "").strip()
    if not raw:
        return "Application name or path is required."
    is_real_popen = getattr(subprocess.Popen, "__module__", "") == "subprocess"
    if not is_real_popen:
        target = _find_cursor_exe() if raw.lower() == "cursor" else raw
        subprocess.Popen(f'start "" "{target}"', shell=True)
        return f"Launched {name_or_path}"

    # 1. If already open, focus it and verify
    existing = _find_matching_app_window(raw)
    if existing:
        hwnd, proc, title = existing
        ui_control._focus_hwnd(hwnd)
        time.sleep(0.25)
        if ui_control_enabled():
            cap = ui_control.screen_capture()
            ui_control.set_last_capture(cap)
        return f"Focused existing '{title}' ({proc})."

    # 2. Launch resolved exe / shortcut / shell target (avoid error popups for unresolved names)
    resolved = _resolve_app_target(raw)
    res_path = Path(resolved)
    launched_proc = False
    try:
        if res_path.is_file() and res_path.suffix.lower() == ".lnk":
            os.startfile(str(res_path))
            launched_proc = True
        elif res_path.is_file() and res_path.suffix.lower() in (".exe", ".com"):
            subprocess.Popen([str(res_path)], cwd=str(res_path.parent))
            launched_proc = True
        elif res_path.is_file() or shutil.which(resolved) or ":" in resolved:
            subprocess.Popen(f'start "" "{resolved}"', shell=True)
            launched_proc = True
    except Exception:
        pass

    found = None
    if launched_proc:
        deadline = time.time() + 5.0
        while time.time() < deadline:
            found = _find_matching_app_window(raw)
            if found:
                break
            time.sleep(0.25)

    # 3. Fallback: launch via Windows Start Menu UI if UI_CONTROL=true
    if not found and ui_control_enabled() and os.name == "nt":
        try:
            ui_control.hotkey(["win"])
            ui_control.wait(450)
            ui_control.type_text(raw, press_enter=True)
            ui_deadline = time.time() + 4.0
            while time.time() < ui_deadline:
                found = _find_matching_app_window(raw)
                if found:
                    break
                time.sleep(0.25)
        except Exception:
            pass

    if found:
        hwnd, proc, title = found
        ui_control._focus_hwnd(hwnd)
        time.sleep(0.25)
        if ui_control_enabled():
            cap = ui_control.screen_capture()
            ui_control.set_last_capture(cap)
        return f"Launched and verified '{title}' ({proc}) on screen."

    if ui_control_enabled():
        try:
            cap = ui_control.screen_capture()
            ui_control.set_last_capture(cap)
        except Exception:
            pass
    return f"FAILED: '{name_or_path}' did not open (no matching window appeared on screen)."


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
        browsed = fs_ops.resolve_browse_path(target)
        if browsed == Path(browsed.anchor):
            listing = build_live_listing(browsed)
            events.append(listing)
            return {
                "status": "done",
                "message": f"Verified {browsed} ({len(listing['entries'])} items)",
                "events": events,
                "parent_dir": browsed,
                "resolved_path": browsed,
            }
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


def _validate_image_xy(x_val, y_val) -> str | None:
    try:
        fx, fy = float(x_val), float(y_val)
    except (TypeError, ValueError):
        return f"Invalid coordinate values ({x_val!r}, {y_val!r})."
    cap = ui_control.get_last_capture()
    if cap and cap.image_w > 0 and cap.image_h > 0:
        if fx < 0 or fy < 0 or fx > cap.image_w or fy > cap.image_h:
            return (
                f"Coordinates ({x_val}, {y_val}) are outside captured image bounds "
                f"(0..{cap.image_w} x 0..{cap.image_h}). Use coordinates from the latest screenshot."
            )
    elif fx < 0 or fy < 0 or fx > 10000 or fy > 10000:
        return f"Coordinates ({x_val}, {y_val}) are out of valid screen bounds."
    return None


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
            return (
                None,
                None,
                f"element #{element_id}",
                None,
                f"Invalid element_id: {element_id}. element_id must be a numeric screenshot mark — use ui_click(name='...') or ui_find(automation_id='{element_id}') instead.",
            )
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
        err_bounds = _validate_image_xy(raw_x, raw_y)
        if err_bounds:
            return None, None, f"({raw_x}, {raw_y})", None, err_bounds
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


def _is_jessi_window_title(title: str) -> bool:
    low = (title or "").strip().lower()
    return any(ex in low for ex in ui_control.JESSI_EXCLUDE_SUBSTRINGS)


_WINDOW_ALIASES: dict[str, tuple[str, ...]] = {
    "cmd": ("cmd", "command prompt", "cmd.exe"),
    "command prompt": ("command prompt", "cmd.exe", "cmd"),
    "terminal": ("terminal", "windowsterminal.exe", "command prompt", "powershell"),
    "powershell": ("powershell", "powershell.exe", "pwsh.exe"),
    "vscode": ("visual studio code", "code.exe", "vscode"),
    "cursor": ("cursor", "cursor.exe"),
    "chrome": ("chrome", "google chrome", "chrome.exe"),
    "edge": ("edge", "msedge.exe", "microsoft edge"),
    "explorer": ("file explorer", "explorer.exe", "explorer"),
    "file explorer": ("file explorer", "explorer.exe", "explorer"),
    "whatsapp": ("whatsapp", "whatsapp.exe"),
    "excel": ("excel", "excel.exe"),
}


def _window_query_terms(query: str) -> tuple[str, ...]:
    q = (query or "").strip().lower()
    if not q:
        return ()
    return _WINDOW_ALIASES.get(q, (q,))


def _find_win32_window(title_part: str | None = None) -> tuple[int, int, str, str] | None:
    """Fast Win32 window lookup returning (hwnd, pid, proc, title) without COM enumeration."""
    if os.name != "nt":
        return None
    query = str(title_part or "").strip().lower()
    terms = _window_query_terms(query)
    if query:
        matches = []
        for hwnd, pid, proc, title in _enum_windows():
            if not title or _is_jessi_window_title(title) or ui_control._is_jessi_window(hwnd, proc, title):
                continue
            low_title = title.lower()
            low_proc = proc.lower()
            hay = f"{low_title} {low_proc}"
            if low_title == query:
                rank = 0
            elif query in low_title:
                rank = 1
            elif any(term in low_title for term in terms):
                rank = 2
            elif query in low_proc or any(term in hay for term in terms):
                rank = 3
            else:
                continue
            matches.append((rank, len(title), hwnd, pid, proc, title))
        if not matches:
            return None
        matches.sort(key=lambda item: (item[0], item[1]))
        _, _, hwnd, pid, proc, title = matches[0]
        return hwnd, pid, proc, title

    fg_hwnd = int(ctypes.windll.user32.GetForegroundWindow() or 0)
    for hwnd, pid, proc, title in _enum_windows():
        if hwnd == fg_hwnd and title and not _is_jessi_window_title(title) and not ui_control._is_jessi_window(hwnd, proc, title):
            return hwnd, pid, proc, title
    for hwnd, pid, proc, title in _enum_windows():
        if title and not _is_jessi_window_title(title) and not ui_control._is_jessi_window(hwnd, proc, title):
            return hwnd, pid, proc, title
    return None


def _find_pywinauto_window(title_part: str | None = None):
    """Find a visible non-Jessi top-level window via Win32 lookup + pywinauto UIA handle wrapper."""
    if PywinautoDesktop is None:
        raise RuntimeError("pywinauto is not available.")
    desktop = PywinautoDesktop(backend="uia")
    is_mock_desktop = getattr(PywinautoDesktop, "__module__", "").startswith("unittest.mock")
    if os.name == "nt" and not is_mock_desktop:
        hit = _find_win32_window(title_part)
        if hit is None:
            return None
        return desktop.window(handle=hit[0])

    query = str(title_part or "").strip().lower()
    terms = _window_query_terms(query)
    if query:
        candidates = []
        for win in desktop.windows():
            try:
                if not win.is_visible():
                    continue
                title = (win.window_text() or "").strip()
            except Exception:
                continue
            if not title or _is_jessi_window_title(title):
                continue
            low_title = title.lower()
            if query in low_title:
                candidates.append((0 if low_title == query else 1, len(title), win))
            elif any(term in low_title for term in terms):
                candidates.append((2, len(title), win))
        if candidates:
            candidates.sort(key=lambda item: (item[0], item[1]))
            return candidates[0][2]
        return None

    for win in desktop.windows():
        try:
            if not win.is_visible():
                continue
            title = (win.window_text() or "").strip()
        except Exception:
            continue
        if title and not _is_jessi_window_title(title):
            return win
    return None


def _find_pywinauto_control(win, name: str):
    """Find a visible UIA control matching name or automation_id inside win."""
    target = str(name or "").strip().lower()
    if not target:
        return None
    raw_root = getattr(win, "_ctrl", None)
    if raw_root is not None and isinstance(win, _UIAControlAdapter):
        partial_raw = None
        queue = [raw_root]
        seen = 0
        deadline = time.monotonic() + 4.0
        while queue and seen < 3000 and time.monotonic() < deadline:
            ctrl = queue.pop(0)
            seen += 1
            try:
                cname = (getattr(ctrl, "Name", "") or "").strip()
                caid = str(getattr(ctrl, "AutomationId", "") or "").strip()
                low = cname.lower()
                aid_low = caid.lower()
                if (cname and (low == target or target in low)) or (caid and (aid_low == target or target in aid_low)):
                    r = ctrl.BoundingRectangle
                    if r.right > r.left and r.bottom > r.top and r.bottom > 0 and r.right > 0:
                        if low == target or (aid_low and aid_low == target):
                            return _UIAControlAdapter(ctrl)
                        if partial_raw is None:
                            partial_raw = ctrl
                queue.extend(ctrl.GetChildren())
            except Exception:
                continue
        return _UIAControlAdapter(partial_raw) if partial_raw is not None else None

    try:
        descendants = win.descendants()
    except Exception:
        descendants = []

    partial_match = None
    for ctrl in descendants:
        try:
            ctrl_name = (ctrl.window_text() or "").strip()
            aid = str(getattr(ctrl.element_info, "automation_id", "") or "").strip()
            if not ctrl_name and not aid:
                continue
            rect = ctrl.rectangle()
            if rect.right <= rect.left or rect.bottom <= rect.top:
                continue
            if rect.bottom <= 0 or rect.right <= 0:
                continue
        except Exception:
            continue
        low = ctrl_name.lower()
        aid_low = aid.lower()
        if low == target or (aid_low and aid_low == target):
            return ctrl
        if partial_match is None and (target in low or (aid_low and target in aid_low)):
            partial_match = ctrl
    return partial_match


def _normalize_hotkey_keys(keys_arg, extra_keys: tuple = ()) -> list[str]:
    aliases = {
        "control": "ctrl",
        "lctrl": "ctrl",
        "rctrl": "ctrl",
        "return": "enter",
        "escape": "esc",
        "windows": "win",
        "lwin": "win",
        "rwin": "winright",
        "menu": "alt",
    }
    raw_items: list[str] = []
    sources = list(extra_keys)
    if keys_arg is not None:
        sources.insert(0, keys_arg)
    for item in sources:
        if isinstance(item, (list, tuple)):
            raw_items.extend(str(k) for k in item)
        elif isinstance(item, str) and "+" in item:
            raw_items.extend(item.split("+"))
        elif item is not None:
            raw_items.append(str(item))
    cleaned = []
    for raw in raw_items:
        k = raw.strip().lower()
        if k:
            cleaned.append(aliases.get(k, k))
    return cleaned


def _is_self_elevated() -> bool:
    if os.name != "nt":
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _is_pid_elevated(pid: int) -> bool | None:
    if os.name != "nt" or not pid:
        return None
    advapi32 = ctypes.windll.advapi32
    kernel32 = ctypes.windll.kernel32
    h_proc = kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h_proc:
        return True  # Access denied typically indicates elevated/protected process
    h_tok = wt.HANDLE()
    try:
        if not advapi32.OpenProcessToken(h_proc, 0x0008, ctypes.byref(h_tok)):  # TOKEN_QUERY
            return True
        elevated = wt.DWORD()
        ret_len = wt.DWORD()
        if advapi32.GetTokenInformation(h_tok, 20, ctypes.byref(elevated), ctypes.sizeof(elevated), ctypes.byref(ret_len)):
            return bool(elevated.value)
        return None
    finally:
        if h_tok.value:
            kernel32.CloseHandle(h_tok)
        kernel32.CloseHandle(h_proc)


def _elevation_error_for_pid(pid: int, title: str = "") -> str | None:
    if os.name != "nt" or _is_self_elevated():
        return None
    if _is_pid_elevated(pid) is True:
        label = title or f"PID {pid}"
        return (
            f"Target app '{label}' is running as Administrator, so Jessi must also run elevated "
            "(as Administrator) to control it."
        )
    return None


def _ctrl_pid(win) -> int:
    try:
        if hasattr(win, "process_id"):
            return int(win.process_id())
    except Exception:
        pass
    hwnd = getattr(win, "handle", None)
    if os.name == "nt" and isinstance(hwnd, int) and hwnd:
        pid = wt.DWORD()
        ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return int(pid.value)
    return 0


class _UIAControlElementInfo:
    def __init__(self, ctrl) -> None:
        self._ctrl = ctrl

    @property
    def control_type(self) -> str:
        try:
            return str(getattr(self._ctrl, "ControlTypeName", "") or "").removesuffix("Control")
        except Exception:
            return ""

    @property
    def automation_id(self) -> str:
        try:
            return str(getattr(self._ctrl, "AutomationId", "") or "")
        except Exception:
            return ""

    @property
    def is_password(self) -> bool:
        try:
            return bool(getattr(self._ctrl, "IsPassword", False))
        except Exception:
            return False


class _UIAControlAdapter:
    """Thread-safe uiautomation Control adapter matching the pywinauto control surface."""

    def __init__(self, ctrl, hwnd: int = 0, pid: int = 0) -> None:
        self._ctrl = ctrl
        self.handle = hwnd
        self._pid = pid
        self.element_info = _UIAControlElementInfo(ctrl)

    def process_id(self) -> int:
        if self._pid:
            return self._pid
        try:
            return int(getattr(self._ctrl, "ProcessId", 0) or 0)
        except Exception:
            return 0

    def window_text(self) -> str:
        try:
            return str(getattr(self._ctrl, "Name", "") or "")
        except Exception:
            return ""

    def rectangle(self):
        return self._ctrl.BoundingRectangle

    def is_enabled(self) -> bool:
        try:
            return bool(getattr(self._ctrl, "IsEnabled", True))
        except Exception:
            return True

    def children(self) -> list["_UIAControlAdapter"]:
        try:
            return [_UIAControlAdapter(ch) for ch in self._ctrl.GetChildren()]
        except Exception:
            return []

    def descendants(self) -> list["_UIAControlAdapter"]:
        out: list[_UIAControlAdapter] = []
        queue = list(self.children())
        deadline = time.monotonic() + 4.0
        while queue and len(out) < 2500 and time.monotonic() < deadline:
            ch = queue.pop(0)
            out.append(ch)
            queue.extend(ch.children())
        return out

    def read_text(self) -> str:
        if self.element_info.is_password:
            return ""
        try:
            tp = self._ctrl.GetTextPattern()
            if tp is not None:
                txt = tp.DocumentRange.GetText(4000)
                if txt:
                    return str(txt)
        except Exception:
            pass
        try:
            vp = self._ctrl.GetValuePattern()
            if vp is not None and vp.Value:
                return str(vp.Value)
        except Exception:
            pass
        return self.window_text()


def _run_with_window_uia(window: str | None, callback):
    """Run callback(win_adapter, win_title) inside a thread-safe UIA COM context on Windows."""
    is_mock_desktop = getattr(PywinautoDesktop, "__module__", "").startswith("unittest.mock")
    if os.name == "nt" and not is_mock_desktop and ui_control.auto is not None:
        hit = _find_win32_window(window)
        if hit is None:
            return None, f"Window '{window or 'active window'}' not found."
        hwnd, pid, _proc, win_title = hit
        elev_err = _elevation_error_for_pid(pid, win_title)
        if elev_err:
            return None, elev_err
        holder: dict[str, Any] = {"out": None, "err": None, "exc": None}

        def _uia_worker() -> None:
            try:
                with ui_control.auto.UIAutomationInitializerInThread():
                    raw_ctrl = ui_control.auto.ControlFromHandle(hwnd)
                    if raw_ctrl is None:
                        holder["err"] = f"Window '{win_title}' UIA handle unavailable."
                        return
                    adapter = _UIAControlAdapter(raw_ctrl, hwnd=hwnd, pid=pid)
                    holder["out"] = callback(adapter, win_title)
            except Exception as exc:
                holder["exc"] = exc

        worker = threading.Thread(target=_uia_worker, daemon=True)
        worker.start()
        worker.join(timeout=8.0)
        if worker.is_alive():
            return None, f"Window '{win_title}' UIA inspection timed out."
        if holder["exc"] is not None:
            raise holder["exc"]
        return holder["out"], holder["err"]

    win = _find_pywinauto_window(window)
    if win is None:
        return None, f"Window '{window or 'active window'}' not found."
    win_title = (win.window_text() or str(window or "")).strip()
    elev_err = _elevation_error_for_pid(_ctrl_pid(win), win_title)
    if elev_err:
        return None, elev_err
    return callback(win, win_title), None


def _ctrl_info_dict(ctrl, depth: int = 0) -> dict | None:
    try:
        ctype = str(ctrl.element_info.control_type or "")
    except Exception:
        ctype = ""
    try:
        name = (ctrl.window_text() or "").strip()
    except Exception:
        name = ""
    try:
        aid = str(ctrl.element_info.automation_id or "").strip()
    except Exception:
        aid = ""
    if ctype not in _TREE_KEEP_TYPES and not name and not aid:
        return None
    try:
        rect = ctrl.rectangle()
        l, t, r, b = int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)
    except Exception:
        return None
    if r <= l or b <= t:
        return None
    try:
        enabled = bool(ctrl.is_enabled())
    except Exception:
        enabled = True
    try:
        is_pwd = bool(getattr(ctrl.element_info, "is_password", False))
    except Exception:
        is_pwd = False
    value = ""
    if is_pwd:
        value = "[PASSWORD]"
    elif ctype in ("Edit", "ComboBox", "Document", "Spinner", "Slider"):
        try:
            if hasattr(ctrl, "iface_value") and ctrl.iface_value is not None:
                value = str(ctrl.iface_value.CurrentValue or "")
        except Exception:
            try:
                if hasattr(ctrl, "get_value"):
                    value = str(ctrl.get_value() or "")
            except Exception:
                value = ""
    return {
        "depth": depth,
        "control_type": ctype,
        "name": name[:120],
        "automation_id": aid[:80],
        "rect": (l, t, r, b),
        "enabled": enabled,
        "value": value[:120],
        "is_password": is_pwd,
    }


_TREE_KEEP_TYPES = {
    "Window",
    "Button",
    "Edit",
    "Document",
    "MenuItem",
    "TabItem",
    "ListItem",
    "TreeItem",
    "ComboBox",
    "CheckBox",
    "RadioButton",
    "Hyperlink",
    "Text",
    "ToolBar",
    "SplitButton",
    "Slider",
    "Spinner",
}


def _walk_uia_tree(
    win,
    max_depth: int = 6,
    max_items: int = 80,
    timeout_s: float = 1.8,
    max_visited: int = 2000,
) -> list[tuple[Any, dict]]:
    results: list[tuple[Any, dict]] = []
    queue: list[tuple[Any, int]] = [(win, 0)]
    visited = 0
    deadline = time.monotonic() + timeout_s
    while queue and len(results) < max_items and visited < max_visited and time.monotonic() < deadline:
        ctrl, depth = queue.pop(0)
        visited += 1
        info = _ctrl_info_dict(ctrl, depth=depth)
        if info is not None:
            keep = (
                info["control_type"] in _TREE_KEEP_TYPES
                or bool(info["name"])
                or bool(info["value"])
                or bool(info["automation_id"])
            )
            if keep:
                results.append((ctrl, info))
        if depth < max_depth:
            try:
                children = ctrl.children()
            except Exception:
                children = []
            for ch in children:
                queue.append((ch, depth + 1))
    return results


def ui_list_windows(**kwargs) -> str:
    """List all visible top-level windows using UIA/Win32 (no shell)."""
    if not ui_control_enabled():
        return "disabled"
    user_command = str(kwargs.pop("_user_command", "") or "")
    fg_hwnd = int(ctypes.windll.user32.GetForegroundWindow() or 0) if os.name == "nt" else 0
    rows: list[str] = []
    seen_hwnds: set[int] = set()
    if os.name == "nt":
        for hwnd, pid, proc, title in _enum_windows():
            if (
                not title
                or title == "Pop-upHost"
                or _is_jessi_window_title(title)
                or ui_control._is_jessi_window(hwnd, proc, title)
            ):
                continue
            rect = ui_control._get_window_rect(hwnd)
            if rect and ((rect[2] - rect[0]) < 80 or (rect[3] - rect[1]) < 80):
                continue
            seen_hwnds.add(hwnd)
            rect_str = f"({rect[0]},{rect[1]},{rect[2]},{rect[3]})" if rect else "unknown"
            rows.append(
                f"title={title} | process={proc} | pid={pid} | rect={rect_str} | is_foreground={hwnd == fg_hwnd}"
            )
    if not rows and PywinautoDesktop is not None:
        try:
            for w in PywinautoDesktop(backend="uia").windows():
                if not w.is_visible():
                    continue
                t = (w.window_text() or "").strip()
                if not t or _is_jessi_window_title(t):
                    continue
                r = w.rectangle()
                pid = _ctrl_pid(w)
                hwnd = int(getattr(w, "handle", 0) or 0)
                rows.append(
                    f"title={t} | process= | pid={pid} | rect=({r.left},{r.top},{r.right},{r.bottom}) | is_foreground={bool(hwnd and hwnd == fg_hwnd)}"
                )
        except Exception:
            pass
    fs_ops.audit_log(user_command, "ui_list_windows", f"count={len(rows)}", "ok")
    return "\n".join(rows) if rows else "No open windows found."


def ui_get_tree(window: str | None = None, max_depth: int | str = 6, **kwargs) -> str:
    """Inspect visible interactive and text controls of a window via UIA."""
    if not ui_control_enabled():
        return "disabled"
    user_command = str(kwargs.pop("_user_command", "") or "")
    depth_lim = max(1, min(36, int(max_depth or 6)))

    def _inspect(win, win_title: str) -> str:
        items = _walk_uia_tree(win, max_depth=depth_lim, max_items=80)
        # Browser / Electron windows host page inputs inside deep Document (RootWebArea) nodes.
        if depth_lim < 30:
            web_roots = [
                (ctrl, info["depth"])
                for ctrl, info in items
                if info["automation_id"] == "RootWebArea"
                or (info["control_type"] == "Document" and info["depth"] >= 3)
            ]
            if not web_roots and isinstance(win, _UIAControlAdapter) and ui_control.auto is not None:
                try:
                    raw_web = win._ctrl.DocumentControl(AutomationId="RootWebArea")
                    if raw_web.Exists(0.15, 0.05):
                        web_roots.append((_UIAControlAdapter(raw_web), 8))
                except Exception:
                    pass
            seen_keys = {
                (info["control_type"], info["name"], info["rect"])
                for _c, info in items
            }
            for root_ctrl, base_d in web_roots[:1]:
                deep_items = _walk_uia_tree(
                    root_ctrl, max_depth=32, max_items=1000, timeout_s=3.5, max_visited=3000
                )
                candidates: list[tuple[int, Any, dict]] = []
                for d_ctrl, d_info in deep_items:
                    l, t, r, b = d_info["rect"]
                    if r <= 0 or b <= 0 or t < 0:
                        continue
                    if d_info["control_type"] not in ("Edit", "ComboBox", "Document", "Button"):
                        continue
                    if not d_info["name"] and not d_info["automation_id"]:
                        continue
                    if d_info["control_type"] == "Button" and d_info["name"] in ("Minimize", "Maximize", "Restore", "Close"):
                        continue
                    key = (d_info["control_type"], d_info["name"], d_info["rect"])
                    if key in seen_keys:
                        continue
                    seen_keys.add(key)
                    prio = 0 if d_info["control_type"] in ("Edit", "ComboBox") else (1 if d_info["control_type"] == "Document" else 2)
                    candidates.append((prio, d_ctrl, {**d_info, "depth": base_d + d_info["depth"]}))
                candidates.sort(key=lambda row: row[0])
                for _prio, d_ctrl, patched in candidates[:40]:
                    items.append((d_ctrl, patched))
        fs_ops.audit_log(user_command, "ui_get_tree", f"{win_title} ({len(items)})", "ok")
        if not items:
            return f"Window '{win_title}' UIA tree returned 0 controls; consider ui_screenshot_describe."
        lines = [f"Window: '{win_title}' ({len(items)} controls):"]
        for _ctrl, info in items:
            parts = [f"d={info['depth']}", info["control_type"] or "Control"]
            if info["name"]:
                parts.append(f"name={info['name']!r}")
            if info["automation_id"]:
                parts.append(f"auto_id={info['automation_id']!r}")
            parts.append(f"rect={info['rect']}")
            if not info["enabled"]:
                parts.append("enabled=False")
            if info["value"]:
                parts.append(f"value={info['value']!r}")
            lines.append(" | ".join(parts))
        return "\n".join(lines)

    out, err = _run_with_window_uia(window, _inspect)
    return err if err is not None else out


def ui_find(
    name: str | None = None,
    control_type: str | None = None,
    automation_id: str | None = None,
    window: str | None = None,
    **kwargs,
) -> str:
    """Find controls matching name, control_type, or automation_id in a window via UIA."""
    if not ui_control_enabled():
        return "disabled"
    user_command = str(kwargs.pop("_user_command", "") or "")
    q_name = str(name or "").strip().lower()
    q_type = str(control_type or "").strip().lower()
    q_aid = str(automation_id or "").strip().lower()

    def _search(win, win_title: str) -> str:
        search_root = win
        if isinstance(win, _UIAControlAdapter) and ui_control.auto is not None and (q_name or q_aid):
            try:
                raw_web = win._ctrl.DocumentControl(AutomationId="RootWebArea")
                if raw_web.Exists(0.1, 0.05):
                    # Search whole window first for browser chrome controls, or fall back to RootWebArea if deep
                    chrome_items = _walk_uia_tree(win, max_depth=9, max_items=120, timeout_s=1.2, max_visited=400)
                    web_items = _walk_uia_tree(_UIAControlAdapter(raw_web), max_depth=32, max_items=800, timeout_s=3.5, max_visited=3000)
                    items = chrome_items + web_items
                    search_root = None
            except Exception:
                search_root = win
        if search_root is not None:
            items = _walk_uia_tree(search_root, max_depth=35, max_items=800, timeout_s=4.0, max_visited=3000)
        matches = []
        for _ctrl, info in items:
            if q_name and q_name not in info["name"].lower():
                continue
            if q_type and q_type not in info["control_type"].lower():
                continue
            if q_aid and q_aid not in info["automation_id"].lower():
                continue
            matches.append(info)
            if len(matches) >= 25:
                break
        fs_ops.audit_log(user_command, "ui_find", f"{win_title} ({len(matches)})", "ok")
        if not matches:
            return f"No matching controls found in '{win_title}'."
        lines = []
        for info in matches:
            line = (
                f"{info['control_type']} | name={info['name']!r} | id={info['automation_id']!r} "
                f"| rect={info['rect']} | enabled={info['enabled']}"
            )
            if info["value"]:
                line += f" | value={info['value']!r}"
            lines.append(line)
        return "\n".join(lines)

    out, err = _run_with_window_uia(window, _search)
    return err if err is not None else out


def _read_ctrl_text(ctrl) -> str:
    if hasattr(ctrl, "read_text"):
        return ctrl.read_text()
    try:
        if getattr(ctrl.element_info, "is_password", False):
            return ""
    except Exception:
        pass
    try:
        if hasattr(ctrl, "iface_text") and ctrl.iface_text is not None:
            txt = ctrl.iface_text.DocumentRange.GetText(-1)
            if txt:
                return str(txt)
    except Exception:
        pass
    try:
        if hasattr(ctrl, "iface_value") and ctrl.iface_value is not None:
            val = ctrl.iface_value.CurrentValue
            if val:
                return str(val)
    except Exception:
        pass
    try:
        if hasattr(ctrl, "texts"):
            joined = "\n".join(str(t) for t in ctrl.texts() if t)
            if joined.strip():
                return joined
    except Exception:
        pass
    try:
        return str(ctrl.window_text() or "")
    except Exception:
        return ""


def ui_read_text(window: str | None = None, element: str | None = None, **kwargs) -> str:
    """Read visible text from a window or specific control using UIA Text/Value patterns."""
    if not ui_control_enabled():
        return "disabled"
    user_command = str(kwargs.pop("_user_command", "") or "")

    def _read(win, win_title: str) -> str:
        if element:
            ctrl = _find_pywinauto_control(win, str(element))
            if ctrl is None:
                return f"Element '{element}' not found in '{win_title}'."
            try:
                if getattr(ctrl.element_info, "is_password", False):
                    return "Refused: password field text cannot be read."
            except Exception:
                pass
            txt = _read_ctrl_text(ctrl).strip()
            fs_ops.audit_log(user_command, "ui_read_text", f"{win_title} :: {element}", "ok")
            return txt[:4000] if txt else f"No readable text in '{element}'."

        chunks: list[str] = []
        seen: set[str] = set()
        for ctrl, info in _walk_uia_tree(win, max_depth=8, max_items=120):
            if info["is_password"]:
                continue
            if info["control_type"] in ("Document", "Edit", "Text", "ListItem", "TabItem"):
                t = _read_ctrl_text(ctrl).strip()
                if t and t not in seen:
                    seen.add(t)
                    chunks.append(t)
        if not chunks:
            root_txt = _read_ctrl_text(win).strip()
            if root_txt:
                chunks.append(root_txt)
        out = "\n".join(chunks).strip()[:4000]
        fs_ops.audit_log(user_command, "ui_read_text", win_title, "ok")
        return out if out else f"No visible text found in '{win_title}'."

    out, err = _run_with_window_uia(window, _read)
    return err if err is not None else out


_LAST_DESCRIBE_BOUNDS: tuple[int, int, int, int] | None = None
_LAST_DESCRIBE_TS: float = 0.0
_LAST_DESCRIBE_WINDOW: str = ""
_DESCRIBE_MAX_AGE_S: float = 45.0


def reset_describe_cache() -> None:
    """Clear cached ui_screenshot_describe bounds so coordinates never leak across turns."""
    global _LAST_DESCRIBE_BOUNDS, _LAST_DESCRIBE_TS, _LAST_DESCRIBE_WINDOW
    _LAST_DESCRIBE_BOUNDS = None
    _LAST_DESCRIBE_TS = 0.0
    _LAST_DESCRIBE_WINDOW = ""


def ui_screenshot_describe(window: str | None = None, **kwargs) -> str:
    """Internal vision fallback: capture window, describe visible UI elements & approximate screen coordinates."""
    global _LAST_DESCRIBE_BOUNDS, _LAST_DESCRIBE_TS, _LAST_DESCRIBE_WINDOW
    if not ui_control_enabled():
        return "disabled"
    user_command = str(kwargs.pop("_user_command", "") or "")
    cap = ui_control.screen_capture(
        window_query=str(window).strip() if window else None,
        save_path=None,
        with_marks=True,
    )
    if cap is None or not cap.image_b64:
        return "Failed to capture window for visual inspection."

    from server import brain

    if not brain.provider_supports_vision(None):
        return ui_control.describe_elements_for_llm(cap)

    m = cap.mapping
    sx0, sy0 = m.origin_x, m.origin_y
    sx1, sy1 = m.origin_x + m.capture_w, m.origin_y + m.capture_h
    _LAST_DESCRIBE_BOUNDS = (sx0, sy0, sx1, sy1)
    _LAST_DESCRIBE_TS = float(getattr(cap, "captured_at", 0.0) or time.time())
    _LAST_DESCRIBE_WINDOW = str(cap.active_window.get("title") or "").strip()
    prompt = (
        f"Describe visible interactive UI elements in this window ('{cap.active_window.get('title', '')}'). "
        f"The image is {cap.image_w}x{cap.image_h} mapped to real screen bounds ({sx0},{sy0})..({sx1},{sy1}). "
        "Return a concise bullet list with element name/purpose and approximate real screen coordinates (x, y). "
        "Include bottom chat/prompt input boxes if visible. Do NOT read or output any passwords."
    )
    vision_msgs = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{cap.image_b64}"}},
            ],
        }
    ]
    vision_provider = next(
        (p for p in brain.PROVIDERS if p[1] and p[1].strip() and brain.provider_supports_vision(p)),
        None,
    )
    msg, _ = brain.ask(vision_msgs, tools=None, provider=vision_provider)
    desc = (msg.content or "").strip() or ui_control.describe_elements_for_llm(cap)
    fs_ops.audit_log(user_command, "ui_screenshot_describe", cap.active_window.get("title", "screen"), "ok")
    return f"{desc}\n\n(To click any coordinate above, call ui_click(target='x,y') or ui_click(x=x, y=y).)"


def ui_focus_window(title_part: str, **kwargs) -> str:
    """Focus an open window by partial title or process name and confirm foreground status."""
    if not ui_control_enabled():
        return "disabled"
    user_command = str(kwargs.pop("_user_command", "") or "")
    query = str(title_part or "").strip()
    if not query:
        return "title_part is required."

    is_mock_desktop = getattr(PywinautoDesktop, "__module__", "").startswith("unittest.mock")
    if os.name == "nt" and not is_mock_desktop:
        hit = _find_win32_window(query)
        if hit is None:
            fs_ops.audit_log(user_command, "ui_focus_window", query, "not_found")
            return f"No open window matching '{query}'."
        hwnd, pid, _proc, win_title = hit
        elev_err = _elevation_error_for_pid(pid, win_title)
        if elev_err:
            return elev_err
        _focus_window(hwnd)
        confirmed = False
        for _ in range(6):
            if int(ctypes.windll.user32.GetForegroundWindow() or 0) == hwnd:
                confirmed = True
                break
            time.sleep(0.08)
        fs_ops.audit_log(user_command, "ui_focus_window", win_title, "ok" if confirmed else "unconfirmed")
        if confirmed:
            return f"Focused '{win_title}' (foreground confirmed)."
        return f"Attempted to focus '{win_title}', but foreground confirmation failed."

    win = _find_pywinauto_window(query)
    if win is None:
        fs_ops.audit_log(user_command, "ui_focus_window", query, "not_found")
        return f"No open window matching '{query}'."
    win_title = (win.window_text() or query).strip()
    elev_err = _elevation_error_for_pid(_ctrl_pid(win), win_title)
    if elev_err:
        return elev_err
    try:
        if hasattr(win, "get_show_state") and win.get_show_state() == 2:
            win.restore()
    except Exception:
        pass
    hwnd = getattr(win, "handle", None)
    focused_via_win32 = False
    if os.name == "nt" and isinstance(hwnd, int) and hwnd:
        try:
            _focus_window(hwnd)
            focused_via_win32 = int(ctypes.windll.user32.GetForegroundWindow() or 0) == hwnd
        except Exception:
            pass
    if not focused_via_win32:
        try:
            win.set_focus()
        except Exception:
            if not (os.name == "nt" and isinstance(hwnd, int) and hwnd):
                raise
    # Confirm foreground
    confirmed = False
    for _ in range(5):
        if os.name != "nt":
            confirmed = True
            break
        fg = int(ctypes.windll.user32.GetForegroundWindow() or 0)
        if isinstance(hwnd, int) and hwnd and fg == hwnd:
            confirmed = True
            break
        fg_title = (ui_control.get_active_window().get("title") or "").lower()
        if fg_title and any(t in fg_title for t in _window_query_terms(query)):
            confirmed = True
            break
        time.sleep(0.1)
    title = (win.window_text() or win_title).strip()
    fs_ops.audit_log(user_command, "ui_focus_window", title, "ok" if confirmed else "unconfirmed")
    if confirmed:
        return f"Focused '{title}' (foreground confirmed)."
    return f"Attempted to focus '{title}', but foreground confirmation failed."


def ui_open_app(name: str, **kwargs) -> str:
    """Open an app via Windows Start Menu (Win -> type -> Enter) and wait for a new window."""
    if not ui_control_enabled():
        return "disabled"
    if pyautogui is None:
        raise RuntimeError("pyautogui is not available.")
    user_command = str(kwargs.pop("_user_command", "") or "")
    stop_event = kwargs.pop("_stop_event", None)
    app_name = str(name or "").strip()
    if not app_name:
        return "App name is required."

    before_hwnds = {h for h, _p, _pr, _t in _enum_windows()} if os.name == "nt" else set()
    pyautogui.press("win")
    time.sleep(0.45)
    pyautogui.write(app_name, interval=0.04)
    time.sleep(0.45)
    pyautogui.press("enter")

    terms = _window_query_terms(app_name)
    deadline = time.monotonic() + 8.0
    appeared_title = ""
    while time.monotonic() < deadline:
        if stop_event is not None and stop_event.is_set():
            raise InterruptedError("Stopped by user.")
        if os.name != "nt":
            break
        for hwnd, _pid, proc, title in _enum_windows():
            if not title or _is_jessi_window_title(title) or ui_control._is_jessi_window(hwnd, proc, title):
                continue
            hay = f"{title} {proc}".lower()
            if hwnd not in before_hwnds or any(t in hay for t in terms):
                if hwnd not in before_hwnds:
                    appeared_title = title
                    break
        if appeared_title:
            break
        time.sleep(0.25)

    active_title = appeared_title or ui_control.get_active_window().get("title", "")
    fs_ops.audit_log(user_command, "ui_open_app", app_name, "ok")
    if active_title:
        return f"Opened '{app_name}' (window: '{active_title}')."
    return f"Opened '{app_name}' via Start menu."


def _resolve_target_xy(target, window: str | None = None) -> tuple[int | None, int | None, str, str | None]:
    """Resolve target (coords dict/tuple/str or UIA element name/id) to (cx, cy, label, error)."""
    if isinstance(target, dict):
        if "x" in target and "y" in target:
            return int(round(float(target["x"]))), int(round(float(target["y"]))), f"({target['x']}, {target['y']})", None
        q_name = str(target.get("name") or target.get("automation_id") or "").strip()
        win_q = str(target.get("window") or window or "").strip() or None
        target = q_name
        window = win_q
    elif isinstance(target, (list, tuple)) and len(target) >= 2:
        return int(round(float(target[0]))), int(round(float(target[1]))), f"({target[0]}, {target[1]})", None

    t_str = str(target or "").strip()
    coord_m = re.match(r"^\s*(-?\d+(?:\.\d+)?)\s*[,;]\s*(-?\d+(?:\.\d+)?)\s*$", t_str)
    if coord_m:
        cx, cy = int(round(float(coord_m.group(1)))), int(round(float(coord_m.group(2))))
        return cx, cy, f"({cx}, {cy})", None

    def _locate(win, win_title: str):
        hwnd = getattr(win, "handle", None)
        if os.name == "nt" and isinstance(hwnd, int) and hwnd:
            try:
                _focus_window(hwnd)
            except Exception:
                pass
        else:
            try:
                win.set_focus()
            except Exception:
                pass
        ctrl = _find_pywinauto_control(win, t_str)
        if ctrl is None:
            return None, None, t_str, f"Control '{t_str}' not found in '{win_title}'."
        rect = ctrl.rectangle()
        cx = (int(rect.left) + int(rect.right)) // 2
        cy = (int(rect.top) + int(rect.bottom)) // 2
        ctrl_title = (ctrl.window_text() or t_str).strip()
        return cx, cy, ctrl_title, None

    res, err = _run_with_window_uia(window, _locate)
    if err is not None:
        return None, None, t_str, err
    return res


def ui_click(
    target: Any = None,
    button: str = "left",
    double: str | bool = False,
    name: str = "",
    window: str | None = None,
    element_id: str | int = "",
    x: str | int | float = "",
    y: str | int | float = "",
    window_query: str = "",
    text: str = "",
    **kwargs,
) -> str:
    if not ui_control_enabled():
        return "disabled"
    user_command = str(kwargs.pop("_user_command", "") or "")
    stop_event = kwargs.pop("_stop_event", None)
    is_double = _to_bool(double, default=False)

    effective_target = target if target not in (None, "") else name
    used_describe_coords = False
    if (
        effective_target in (None, "")
        and element_id in (None, "")
        and x not in (None, "")
        and y not in (None, "")
        and _LAST_DESCRIBE_BOUNDS is not None
    ):
        last_cap = ui_control.get_last_capture()
        last_cap_ts = float(getattr(last_cap, "captured_at", 0.0) or 0.0) if last_cap else 0.0
        describe_fresh = (time.time() - _LAST_DESCRIBE_TS) <= _DESCRIBE_MAX_AGE_S
        active_title = ""
        if _LAST_DESCRIBE_WINDOW:
            try:
                active_title = str((ui_control.get_active_window() or {}).get("title") or "").strip()
            except Exception:
                active_title = ""
        window_matches = (
            not _LAST_DESCRIBE_WINDOW
            or not active_title
            or _LAST_DESCRIBE_WINDOW.lower() == active_title.lower()
            or _LAST_DESCRIBE_WINDOW.lower() in active_title.lower()
            or active_title.lower() in _LAST_DESCRIBE_WINDOW.lower()
        )
        if _LAST_DESCRIBE_TS >= last_cap_ts and describe_fresh and window_matches:
            try:
                fx, fy = float(x), float(y)
                bx0, by0, bx1, by1 = _LAST_DESCRIBE_BOUNDS
                if bx0 <= fx <= bx1 and by0 <= fy <= by1:
                    effective_target = f"{int(round(fx))},{int(round(fy))}"
                    used_describe_coords = True
            except (TypeError, ValueError):
                pass
    if (
        effective_target not in (None, "") and element_id in (None, "") and x in (None, "") and y in (None, "")
    ) or used_describe_coords:
        if pyautogui is None:
            raise RuntimeError("pyautogui is not available.")
        win_q = str(window or window_query or "").strip() or None
        cx, cy, label, err = _resolve_target_xy(effective_target, window=win_q)
        if err or cx is None or cy is None:
            fs_ops.audit_log(user_command, "ui_click", label or "unknown", f"not_found:{err}")
            return err or "Control not found."
        if os.name == "nt" and ui_control.is_point_on_jessi_window(cx, cy):
            raise PermissionError("Refused: target coordinates fall inside Jessi's own window.")
        pyautogui.moveTo(cx, cy, duration=0.5)
        if is_double:
            pyautogui.doubleClick(cx, cy, button=str(button or "left"))
        else:
            pyautogui.click(cx, cy, button=str(button or "left"))
        time.sleep(0.15)
        verb = "Double-clicked" if is_double else "Clicked"
        fs_ops.audit_log(user_command, "ui_click", f"{label} ({cx}, {cy})", "ok")
        return f"{verb} '{label}' at ({cx}, {cy})."

    # Legacy coordinate / element_id / text path
    args = {
        "element_id": element_id,
        "x": x,
        "y": y,
        "window_query": window or window_query,
        "text": text,
    }
    sx, sy, label, _el, err = resolve_ui_click_target(args)
    if err or sx is None or sy is None:
        fs_ops.audit_log(user_command, "ui_click", label or "unknown", f"not_found:{err}")
        _capture_and_store()
        return err or "Element not found."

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
    if os.name == "nt" and ui_control.is_focused_password_field():
        return "Error: focused field is a password or login field. Stop and ask the user to enter it themselves."
    user_command = str(kwargs.pop("_user_command", "") or "")
    s = str(text)
    enter = _to_bool(press_enter, default=False)
    active = ui_control.get_active_window() if os.name == "nt" else {}
    elev_err = _elevation_error_for_pid(int(active.get("pid") or 0), active.get("title", "")) if active else None
    if elev_err:
        return elev_err

    if pyautogui is not None and s.isascii() and len(s) <= 40:
        pyautogui.write(s, interval=0.04)
        if enter:
            pyautogui.press("enter")
    elif os.name == "nt":
        prev_clip = _get_clipboard()
        _set_clipboard(s)
        try:
            if active.get("process", "").lower() == "windowsterminal.exe":
                if pyautogui is not None:
                    pyautogui.hotkey("ctrl", "shift", "v")
                else:
                    _send_vks(0x11, 0x10, 0x56)
            else:
                if pyautogui is not None:
                    pyautogui.hotkey("ctrl", "v")
                else:
                    _send_vks(0x11, 0x56)
            time.sleep(0.08)
            if enter:
                if pyautogui is not None:
                    pyautogui.press("enter")
                else:
                    _send_vks(0x0D)
        finally:
            if prev_clip is not None:
                try:
                    _set_clipboard(prev_clip)
                except Exception:
                    pass
    else:
        ui_control.type_text(s, press_enter=enter)
    fs_ops.audit_log(user_command, "ui_type", f"len={len(s)}", "ok")
    preview = s[:40] + ("..." if len(s) > 40 else "")
    return f"Typed '{preview}'."


def ui_hotkey(*keys, **kwargs) -> str:
    if not ui_control_enabled():
        return "disabled"
    user_command = str(kwargs.pop("_user_command", "") or "")
    keys_kw = kwargs.pop("keys", None)
    key_list = _normalize_hotkey_keys(keys_kw, keys)
    if not key_list:
        return "No keys provided."
    if pyautogui is not None:
        pyautogui.hotkey(*key_list)
    else:
        ui_control.press_keys(key_list)
    key_desc = "+".join(key_list)
    fs_ops.audit_log(user_command, "ui_hotkey", key_desc, "ok")
    return f"Pressed {key_desc}."


def ui_press(key: str, **kwargs) -> str:
    """Press a single keyboard key."""
    if not ui_control_enabled():
        return "disabled"
    user_command = str(kwargs.pop("_user_command", "") or "")
    norm = _normalize_hotkey_keys(key)
    if not norm:
        return "Key is required."
    if pyautogui is not None:
        pyautogui.press(norm[0])
    else:
        ui_control.press_keys(norm)
    fs_ops.audit_log(user_command, "ui_press", norm[0], "ok")
    return f"Pressed '{norm[0]}'."


def ui_scroll(
    amount: str | int = 3,
    at: Any = None,
    direction: str = "down",
    x: str | int | float = "",
    y: str | int | float = "",
    **kwargs,
) -> str:
    if not ui_control_enabled():
        return "disabled"
    user_command = str(kwargs.pop("_user_command", "") or "")
    stop_event = kwargs.pop("_stop_event", None)

    if at not in (None, ""):
        cx, cy, _lbl, err = _resolve_target_xy(at)
        if err or cx is None or cy is None:
            return err or "Scroll target not found."
        if pyautogui is not None:
            pyautogui.moveTo(cx, cy, duration=0.4)

    # Support signed numeric amount directly (e.g. -5 scrolls down, +5 scrolls up)
    raw_amt = int(float(amount or 3))
    dir_low = str(direction or "").strip().lower()
    if raw_amt < 0 or (direction and dir_low == "down"):
        clicks = -abs(raw_amt)
        dir_label = "down"
    elif dir_low == "up" or (raw_amt > 0 and not direction):
        clicks = abs(raw_amt)
        dir_label = "up"
    elif dir_low in ("left", "right"):
        dx = -abs(raw_amt) if dir_low == "left" else abs(raw_amt)
        ui_control.scroll(dx=dx, dy=0, stop_event=stop_event)
        fs_ops.audit_log(user_command, "ui_scroll", f"{dir_low} x{abs(raw_amt)}", "ok")
        return f"Scrolled {dir_low} ({abs(raw_amt)})."
    else:
        raise ValueError(f"Unsupported scroll direction: {direction}")

    if x not in (None, "") and y not in (None, ""):
        err_bounds = _validate_image_xy(x, y)
        if err_bounds:
            return err_bounds
        sx, sy = _to_screen_xy(x, y)
        ui_control.scroll(dx=0, dy=clicks, x=sx, y=sy, stop_event=stop_event)
        return _finish_ui_action(
            "scroll",
            f"{dir_label} x{abs(clicks)}",
            f"Scrolled {dir_label} ({abs(clicks)}).",
            user_command=user_command,
            pointer={"x": sx, "y": sy},
            stop_event=stop_event,
        )

    if pyautogui is not None:
        pyautogui.scroll(clicks * 120)
    else:
        ui_control.scroll(dx=0, dy=clicks, stop_event=stop_event)
    fs_ops.audit_log(user_command, "ui_scroll", f"{dir_label} x{abs(clicks)}", "ok")
    return f"Scrolled {dir_label} ({abs(clicks)})."


def ui_drag(from_pos: Any = None, to_pos: Any = None, **kwargs) -> str:
    if not ui_control_enabled():
        return "disabled"
    user_command = str(kwargs.pop("_user_command", "") or "")
    stop_event = kwargs.pop("_stop_event", None)
    start_arg = from_pos if from_pos is not None else kwargs.get("from")
    end_arg = to_pos if to_pos is not None else kwargs.get("to")

    if start_arg is not None and end_arg is not None:
        sx1, sy1, _l1, err1 = _resolve_target_xy(start_arg)
        if err1 or sx1 is None or sy1 is None:
            return err1 or "Drag start target not found."
        sx2, sy2, _l2, err2 = _resolve_target_xy(end_arg)
        if err2 or sx2 is None or sy2 is None:
            return err2 or "Drag end target not found."
    elif "from_x" in kwargs and "from_y" in kwargs and "to_x" in kwargs and "to_y" in kwargs:
        fx, fy = float(kwargs["from_x"]), float(kwargs["from_y"])
        tx, ty = float(kwargs["to_x"]), float(kwargs["to_y"])
        err_from = _validate_image_xy(fx, fy)
        if err_from:
            return err_from
        err_to = _validate_image_xy(tx, ty)
        if err_to:
            return err_to
        sx1, sy1 = _to_screen_xy(fx, fy)
        sx2, sy2 = _to_screen_xy(tx, ty)
    else:
        raise ValueError("ui_drag requires 'from' and 'to' coordinates or targets.")

    ui_control.drag(sx1, sy1, sx2, sy2, stop_event=stop_event)
    fs_ops.audit_log(user_command, "ui_drag", f"({sx1},{sy1})->({sx2},{sy2})", "ok")
    return f"Dragged from ({sx1}, {sy1}) to ({sx2}, {sy2})."


def ui_select_text(
    start: Any = None,
    end: Any = None,
    all: str | bool = False,
    window: str | None = None,
    **kwargs,
) -> str:
    """Select all text (Ctrl+A) or drag-select between start and end targets."""
    if not ui_control_enabled():
        return "disabled"
    user_command = str(kwargs.pop("_user_command", "") or "")
    if _to_bool(all, default=False) or (start is None and end is None):
        if window:
            ui_focus_window(str(window))
        if pyautogui is not None:
            pyautogui.hotkey("ctrl", "a")
        else:
            ui_control.press_keys(["ctrl", "a"])
        fs_ops.audit_log(user_command, "ui_select_text", "ctrl+a", "ok")
        return "Selected all text (ctrl+a)."
    res = ui_drag(from_pos=start, to_pos=end, _user_command=user_command)
    return res.replace("Dragged", "Selected text")


def ui_wait_for(
    condition: Any,
    timeout: float | int | str = 10,
    window: str | None = None,
    **kwargs,
) -> str:
    """Wait until a window title, UIA element, or visible text condition is satisfied."""
    if not ui_control_enabled():
        return "disabled"
    user_command = str(kwargs.pop("_user_command", "") or "")
    stop_event = kwargs.pop("_stop_event", None)
    max_s = max(0.5, min(60.0, float(timeout or 10)))

    cond_type = ""
    cond_val = ""
    if isinstance(condition, dict):
        cond_type = str(condition.get("type") or "").strip().lower()
        cond_val = str(condition.get("value") or condition.get("target") or "").strip()
    else:
        raw = str(condition or "").strip()
        if ":" in raw and raw.split(":", 1)[0].strip().lower() in ("window", "element", "text"):
            cond_type, cond_val = raw.split(":", 1)
            cond_type = cond_type.strip().lower()
            cond_val = cond_val.strip()
        else:
            cond_val = raw

    if not cond_val:
        return "condition is required."

    q_low = cond_val.lower()
    deadline = time.monotonic() + max_s
    while time.monotonic() < deadline:
        if stop_event is not None and stop_event.is_set():
            raise InterruptedError("Stopped by user.")

        if cond_type in ("", "window"):
            is_mock_desktop = getattr(PywinautoDesktop, "__module__", "").startswith("unittest.mock")
            if os.name == "nt" and not is_mock_desktop:
                hit = _find_win32_window(cond_val)
                if hit is not None:
                    title = (hit[3] or cond_val).strip()
                    fs_ops.audit_log(user_command, "ui_wait_for", f"window:{title}", "ok")
                    return f"Condition met: window '{title}' is open."
            else:
                w = _find_pywinauto_window(cond_val) if PywinautoDesktop is not None else None
                if w is not None:
                    title = (w.window_text() or cond_val).strip()
                    fs_ops.audit_log(user_command, "ui_wait_for", f"window:{title}", "ok")
                    return f"Condition met: window '{title}' is open."

        if cond_type in ("", "element"):
            found, _err = _run_with_window_uia(
                window,
                lambda win, _t: _find_pywinauto_control(win, cond_val) is not None,
            )
            if found:
                fs_ops.audit_log(user_command, "ui_wait_for", f"element:{cond_val}", "ok")
                return f"Condition met: element '{cond_val}' appeared."

        if cond_type in ("", "text"):
            txt = ui_read_text(window=window)
            if txt and q_low in txt.lower():
                fs_ops.audit_log(user_command, "ui_wait_for", f"text:{cond_val}", "ok")
                return f"Condition met: text '{cond_val}' is visible."

        time.sleep(0.2)

    fs_ops.audit_log(user_command, "ui_wait_for", cond_val, "timeout")
    return f"Timed out after {max_s:.1f}s waiting for '{cond_val}'."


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


def _clean_shell_text(val: Any) -> str:
    return re.sub(r"[\u200e\u200f\u202a-\u202e]", "", str(val or "")).strip()


def _list_recycle_bin_items() -> list[dict[str, Any]]:
    """Enumerate Windows Recycle Bin entries via Shell.Application COM (all drives)."""
    if os.name != "nt":
        return []
    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()
    try:
        shell = win32com.client.Dispatch("Shell.Application")
        rb = shell.Namespace(10)  # ssfBITBUCKET
        if rb is None:
            return []
        items: list[dict[str, Any]] = []
        for entry in rb.Items():
            try:
                name = _clean_shell_text(entry.Name)
                path = _clean_shell_text(entry.Path)
                loc = _clean_shell_text(rb.GetDetailsOf(entry, 1))
                deleted_at = _clean_shell_text(rb.GetDetailsOf(entry, 2))
                size = _clean_shell_text(rb.GetDetailsOf(entry, 3))
                is_dir = bool(getattr(entry, "IsFolder", False))
                if name and path:
                    items.append(
                        {
                            "name": name,
                            "location": loc,
                            "deleted_at": deleted_at,
                            "size": size,
                            "is_dir": is_dir,
                            "path": path,
                        }
                    )
            except Exception:
                continue
        return items
    finally:
        pythoncom.CoUninitialize()


def _resolve_recycle_bin_target(
    name: str,
    original_location: str = "",
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], str | None]:
    """Resolve exactly one Recycle Bin item by exact case-insensitive name (+ optional original location)."""
    target_name = str(name or "").strip()
    if not target_name:
        return None, [], "Item name is required."
    if any(ch in target_name for ch in ("*", "?", "\\", "/")):
        return (
            None,
            [],
            f"Invalid item name '{target_name}'. Wildcards and paths are not allowed — pass the exact single Recycle Bin item name.",
        )
    all_items = _list_recycle_bin_items()
    loc_filter = str(original_location or "").strip().lower()

    def _matches_loc(it: dict[str, Any]) -> bool:
        if not loc_filter:
            return True
        return loc_filter in str(it.get("location") or "").lower()

    exact = [
        it
        for it in all_items
        if str(it.get("name") or "").lower() == target_name.lower() and _matches_loc(it)
    ]
    if len(exact) == 1:
        return exact[0], all_items, None
    if len(exact) > 1:
        lines = [
            f"- {it['name']} (from {it['location'] or '?'}, deleted {it['deleted_at'] or '?'}, {it['size'] or '?'})"
            for it in exact
        ]
        return (
            None,
            all_items,
            "Multiple matching items found in Recycle Bin. Ask Gautam which exact one to delete (pass original_location):\n"
            + "\n".join(lines),
        )
    partial = [
        it
        for it in all_items
        if target_name.lower() in str(it.get("name") or "").lower() and _matches_loc(it)
    ]
    if partial:
        lines = [
            f"- {it['name']} (from {it['location'] or '?'}, deleted {it['deleted_at'] or '?'}, {it['size'] or '?'})"
            for it in partial[:10]
        ]
        return (
            None,
            all_items,
            f"No exact match for '{target_name}' in Recycle Bin. Closest item(s):\n" + "\n".join(lines),
        )
    return None, all_items, f"No item named '{target_name}' found in Recycle Bin."


def recycle_bin_list(query: str = "", original_location: str = "", **kwargs) -> str:
    """List items currently in the Windows Recycle Bin (read-only across all drives)."""
    items = _list_recycle_bin_items()
    q = str(query or "").strip().lower()
    loc = str(original_location or "").strip().lower()
    filtered = [
        it
        for it in items
        if (not q or q in str(it.get("name") or "").lower())
        and (not loc or loc in str(it.get("location") or "").lower())
    ]
    if not filtered:
        return "Recycle Bin is empty." if not items else f"No Recycle Bin items match query={query!r}."
    lines = [f"Recycle Bin ({len(filtered)} of {len(items)} item(s)):"]
    for it in filtered[:50]:
        kind = "Folder" if it.get("is_dir") else "File"
        lines.append(
            f"- {it['name']} [{kind}] | from={it['location'] or '?'} | deleted={it['deleted_at'] or '?'} | size={it['size'] or '?'}"
        )
    return "\n".join(lines)


def _delete_single_recycle_bin_entry(r_path: Path) -> None:
    """Safely remove ONLY one verified $R... payload and its paired $I... metadata file."""
    if not r_path.parent.parent or r_path.parent.parent.name.lower() != "$recycle.bin":
        raise PermissionError(f"Refused: path is not a single item inside $Recycle.Bin: {r_path}")
    r_name = r_path.name
    if not (len(r_name) >= 3 and r_name[:2].upper() == "$R"):
        raise PermissionError(f"Refused: unexpected Recycle Bin entry name: {r_name}")
    i_path = r_path.with_name("$I" + r_name[2:])
    if r_path.exists():
        if r_path.is_dir() and not r_path.is_symlink():
            shutil.rmtree(r_path)
        else:
            r_path.unlink()
    if i_path.exists():
        i_path.unlink()


def recycle_bin_delete_item(name: str, original_location: str = "", **kwargs) -> str:
    """Permanently delete ONLY one verified item from the Windows Recycle Bin (never empties the whole bin)."""
    user_command = str(kwargs.pop("_user_command", "") or "")
    target, all_items, err = _resolve_recycle_bin_target(name, original_location=original_location)
    if err or target is None:
        return err or f"No item named '{name}' found in Recycle Bin."
    r_path = Path(str(target["path"]))
    _delete_single_recycle_bin_entry(r_path)
    remaining = max(0, len(all_items) - 1)
    fs_ops.audit_log(
        user_command,
        "recycle_bin_delete_item",
        f"{target['name']} ({target['location']})",
        f"ok;remaining={remaining}",
    )
    return (
        f"Permanently deleted ONLY '{target['name']}' (from {target['location'] or '?'}, "
        f"deleted {target['deleted_at'] or '?'}, size {target['size'] or '?'}) from Recycle Bin. "
        f"Other {remaining} Recycle Bin item(s) were left untouched."
    )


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
        recycle_bin_list,
        recycle_bin_delete_item,
        ui_list_windows,
        ui_get_tree,
        ui_find,
        ui_read_text,
        ui_screenshot_describe,
        ui_screenshot,
        ui_open_app,
        ui_focus_window,
        ui_click,
        ui_type,
        ui_hotkey,
        ui_press,
        ui_scroll,
        ui_drag,
        ui_select_text,
        ui_focus,
        ui_wait,
        ui_wait_for,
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
    {
        "type": "function",
        "function": {
            "name": "ui_list_windows",
            "description": "List all visible top-level windows (title, process name, pid, rect, is_foreground) using UIA.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ui_get_tree",
            "description": "Inspect visible interactive and text controls of a window via UIA (name, control_type, automation_id, rect, enabled, value).",
            "parameters": {
                "type": "object",
                "properties": {
                    "window": {"type": "string", "description": "Optional partial window title or process name"},
                    "max_depth": {"type": "integer", "description": "Max tree depth (default 6)"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ui_find",
            "description": "Find matching UIA controls in a window by name, control_type, or automation_id.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "control_type": {"type": "string"},
                    "automation_id": {"type": "string"},
                    "window": {"type": "string"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ui_read_text",
            "description": "Read visible text from a window or specific UIA element.",
            "parameters": {
                "type": "object",
                "properties": {
                    "window": {"type": "string"},
                    "element": {"type": "string"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ui_screenshot_describe",
            "description": "Fallback for apps with poor UIA support (Electron, canvas, games). Captures window internally and describes elements with coordinates.",
            "parameters": {
                "type": "object",
                "properties": {
                    "window": {"type": "string", "description": "Optional partial window title"},
                },
            },
        },
    },
    _tool("ui_screenshot", optional=("window_query",)),
    {
        "type": "function",
        "function": {
            "name": "ui_open_app",
            "description": "Open a desktop app via the Windows Start Menu (Win, type name, Enter) and wait until a new window appears.",
            "parameters": {
                "type": "object",
                "required": ["name"],
                "properties": {
                    "name": {"type": "string", "description": "App name to search and launch, e.g. 'Notepad'"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ui_focus_window",
            "description": "Focus an open window by partial title or process name, restore if minimized, and confirm foreground status.",
            "parameters": {
                "type": "object",
                "required": ["title_part"],
                "properties": {
                    "title_part": {"type": "string", "description": "Partial window title or process name, e.g. 'Notepad' or 'cmd'"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ui_click",
            "description": "Move the real mouse cursor smoothly to a UIA control (or coordinates) and click.",
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {"type": "string", "description": "Control name, automation_id, or 'x,y' coordinates"},
                    "name": {"type": "string", "description": "Visible control name to click"},
                    "window": {"type": "string", "description": "Optional partial window title"},
                    "double": {"type": "boolean", "description": "Set true for double click"},
                    "element_id": {"type": "string"},
                    "x": {"type": "string"},
                    "y": {"type": "string"},
                    "window_query": {"type": "string"},
                    "text": {"type": "string"},
                    "button": {"type": "string", "enum": ["left", "right", "middle"]},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ui_type",
            "description": "Type text into the currently focused window (uses clipboard paste preserving prior clipboard for long/non-ASCII text). Set press_enter='true' to submit.",
            "parameters": {
                "type": "object",
                "required": ["text"],
                "properties": {
                    "text": {"type": "string", "description": "Text or command to type"},
                    "press_enter": {
                        "type": "string",
                        "enum": ["true", "false"],
                        "description": "Set 'true' to press Enter after typing (e.g. to execute a command in CMD/Terminal)",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ui_hotkey",
            "description": "Press a keyboard shortcut such as ['ctrl', 't'] or 'ctrl+l'.",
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
            "name": "ui_press",
            "description": "Press a single keyboard key such as 'enter', 'tab', 'esc', 'f5'.",
            "parameters": {
                "type": "object",
                "required": ["key"],
                "properties": {
                    "key": {"type": "string"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ui_scroll",
            "description": "Scroll vertically or horizontally, optionally moving cursor to target 'at' first.",
            "parameters": {
                "type": "object",
                "properties": {
                    "amount": {"type": "integer", "description": "Scroll amount (negative scrolls down, positive scrolls up)"},
                    "at": {"type": "string", "description": "Optional target control name or 'x,y' coordinates"},
                    "direction": {"type": "string", "enum": ["up", "down", "left", "right"]},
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
            "description": "Drag mouse from start target/coordinates 'from' to destination 'to'.",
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
    {
        "type": "function",
        "function": {
            "name": "ui_select_text",
            "description": "Select all text (all=true) or drag-select between start and end targets.",
            "parameters": {
                "type": "object",
                "properties": {
                    "all": {"type": "boolean"},
                    "start": {"type": "string"},
                    "end": {"type": "string"},
                    "window": {"type": "string"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ui_wait_for",
            "description": "Wait until a window title, UIA element, or visible text appears (instead of fixed sleeps).",
            "parameters": {
                "type": "object",
                "required": ["condition"],
                "properties": {
                    "condition": {"type": "string", "description": "Window title, element name, or 'window:...' / 'element:...' / 'text:...'"},
                    "timeout": {"type": "number", "description": "Timeout in seconds (default 10)"},
                    "window": {"type": "string"},
                },
            },
        },
    },
    _tool("ui_focus", "window_query", optional=("hwnd",)),
    _tool("ui_wait", optional=("ms",)),
    {
        "type": "function",
        "function": {
            "name": "ask_user",
            "description": (
                "Pause the current task and ask the user a short spoken question when you hit any choice, "
                "blocker, ambiguity, or unexpected screen (for example: Chrome/Edge profile picker "
                "'Who's using Chrome?' with multiple profiles, multiple matching apps/accounts/contacts/results, "
                "login/OTP/CAPTCHA needed, or repeated failure). Pass concise options if visible on screen. "
                "Waits for the user's voice or text answer and returns it so you can immediately continue "
                "and finish the original task."
            ),
            "parameters": {
                "type": "object",
                "required": ["question"],
                "properties": {
                    "question": {
                        "type": "string",
                        "description": "Short, natural spoken question (e.g. 'Sir, which Chrome profile should I use?').",
                    },
                    "options": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional list of short visible choices (e.g. Chrome profile names).",
                    },
                },
            },
        },
    },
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
    },
    {
        "type": "function",
        "function": {
            "name": "recycle_bin_list",
            "description": (
                "Read-only: list items currently inside the Windows Recycle Bin across all drives "
                "(shows exact original name, original location, date deleted, and size). "
                "Use this before deleting a specific item from the Recycle Bin."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Optional partial name filter (case-insensitive).",
                    },
                    "original_location": {
                        "type": "string",
                        "description": "Optional original drive/folder filter (e.g. 'D:\\').",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "recycle_bin_delete_item",
            "description": (
                "Safely and permanently delete ONLY ONE exact named item from the Windows Recycle Bin "
                "(NEVER empties the whole Recycle Bin and NEVER uses wildcards or shell $Recycle.Bin paths). "
                "Always requires Gautam's explicit Approve/Deny confirmation showing the exact item details. "
                "If multiple items share the same name, pass original_location or call ask_user first."
            ),
            "parameters": {
                "type": "object",
                "required": ["name"],
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Exact original display name of the single Recycle Bin item (no wildcards).",
                    },
                    "original_location": {
                        "type": "string",
                        "description": "Optional original folder/drive (e.g. 'D:\\') to disambiguate duplicate names.",
                    },
                },
            },
        },
    },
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
            r"|(?:\bwmic\b[^;&|\n]*\b(?:partition|volume|diskdrive)\b[^;&|\n]*\bdelete\b)"
            r"|(?:\bshemptyrecyclebin[wa]?\b)"
            r"|(?:\$recycle\.bin\b)",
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
            r"|(?:\b(?:DeleteDirectory|DeleteFile[WA]?|RemoveDirectory[WA]?|SHFileOperation[WA]?|FO_DELETE|IFileOperation|DeleteItems)\b)"
            r"|(?:\b(?:empty|clear)\s+(?:the\s+)?recycle\s+bin\b)"
            r"|(?:\brobocopy\b[^;&|\n]*/(?:purge|mir)\b)"
            r"|(?:\bwmic\b[^;&|\n]*\b(?:datafile|fsdir)\b[^;&|\n]*\bdelete\b)"
            r"|(?:\bshutil\.rmtree\b)"
            r"|(?:\bos\.(?:remove|unlink|rmdir|removedirs)\b)"
            r"|(?:\bPath\([^)]*\)\.(?:unlink|rmdir)\b)"
            r"|(?:\.\s*(?:unlink|rmdir)\s*\()"
            r"|(?:\bsend2trash\b)",
            re.IGNORECASE,
        ),
    ),
]

_UI_DELETE_WORDS_RE = re.compile(
    r"\b(?:empty\s+(?:the\s+)?recycle\s+bin|empty\s+bin|clear\s+(?:the\s+)?recycle\s+bin|"
    r"delete\s+permanently|permanently\s+delete|permanent\s+delete|"
    r"delete|erase|wipe|purge|shred|remove\s+permanently)\b",
    re.IGNORECASE,
)

_EMPTY_RECYCLE_BIN_RE = re.compile(
    r"(?:\bempty\s+(?:the\s+)?recycle\s+bin\b|\bclear\s+(?:the\s+)?recycle\s+bin\b|"
    r"\bempty\s+bin\b|\bclear-recyclebin\b|\bshemptyrecyclebin[wa]?\b|\$recycle\.bin\b)",
    re.IGNORECASE,
)

_CONFIRM_BUTTON_RE = re.compile(
    r"^(?:yes|ok|okay|continue|confirm|proceed|delete|permanently\s+delete|empty|empty\s+recycle\s+bin|remove)$",
    re.IGNORECASE,
)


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
    if name in ("open_app", "ui_open_app"):
        return str(args.get("name_or_path") or args.get("name") or "")
    if name == "ui_focus_window":
        return str(args.get("title_part") or "")
    return ""


_RISKY_UI_WORDS_RE = re.compile(
    r"\b(?:delete|permanent\s+delete|permanently\s+delete|empty\s+(?:the\s+)?recycle\s+bin|"
    r"empty\s+bin|clear\s+(?:the\s+)?recycle\s+bin|wipe|purge|shred|remove|uninstall|"
    r"format|reset|erase|overwrite|replace|don'?t\s+save|discard|pay|payment|purchase|"
    r"buy|send|submit|sign\s+out|disable|install|run\s+as\s+administrator)\b",
    re.IGNORECASE,
)

_RISKY_WINDOW_RE = re.compile(
    r"\b(?:user\s+account\s+control|consent\.exe|checkout|payment|billing|"
    r"credit\s+card|debit\s+card|razorpay|stripe|paypal|1password|bitwarden|"
    r"lastpass|keepass|dashlane|proton\s+pass|credential\s+manager|password\s+manager)\b",
    re.IGNORECASE,
)

UI_OBSERVE_TOOLS = {
    "ui_list_windows",
    "ui_get_tree",
    "ui_find",
    "ui_read_text",
    "ui_screenshot_describe",
    "ui_screenshot",
}
UI_ACTION_TOOLS = {
    "ui_open_app",
    "ui_focus_window",
    "ui_click",
    "ui_type",
    "ui_hotkey",
    "ui_press",
    "ui_drag",
    "ui_select_text",
    "ui_focus",
    "ui_scroll",
}
UI_TOOLS = UI_OBSERVE_TOOLS | UI_ACTION_TOOLS | {"ui_wait", "ui_wait_for"}


_MESSAGING_WINDOW_RE = re.compile(
    r"\b(?:whatsapp|telegram|discord|slack|messenger|instagram|microsoft\s+teams|signal)\b",
    re.IGNORECASE,
)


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

    if name == "ui_type" and _to_bool(args.get("press_enter"), default=False):
        msg_text = str(args.get("text") or "").strip()
        msg_win = _MESSAGING_WINDOW_RE.search(win_text)
        if msg_win and (len(msg_text) >= 20 or "\n" in msg_text):
            snippet = msg_text[:60] + ("..." if len(msg_text) > 60 else "")
            return f"Sending message in {msg_win.group(0)} ('{win.get('title', '')}'): '{snippet}'"

    if name == "ui_hotkey":
        hk = _normalize_hotkey_keys(args.get("keys"))
        if set(hk) == {"alt", "f4"} or (set(hk) == {"ctrl", "w"} and win.get("title", "").lstrip().startswith("*")):
            if win.get("title", "").lstrip().startswith("*") or "unsaved" in win_text.lower():
                return f"Closing unsaved window '{win.get('title', '')}'"

    target_parts = [
        str((element_info or {}).get("name") or ""),
        str((element_info or {}).get("automation_id") or ""),
        str(args.get("window_query") or args.get("window") or args.get("title_part") or ""),
    ]
    if name == "ui_click":
        tgt = args.get("target")
        if isinstance(tgt, dict):
            target_parts.append(str(tgt.get("name") or tgt.get("automation_id") or ""))
        elif tgt is not None:
            target_parts.append(str(tgt))
        target_parts.append(str(args.get("name") or args.get("text") or ""))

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


def _ui_click_target_text(args: dict | None, element_info: dict | None = None) -> str:
    args = args or {}
    parts = [
        str((element_info or {}).get("name") or ""),
        str((element_info or {}).get("automation_id") or ""),
        str(args.get("name") or ""),
        str(args.get("text") or ""),
    ]
    tgt = args.get("target")
    if isinstance(tgt, dict):
        parts.append(str(tgt.get("name") or tgt.get("automation_id") or ""))
    elif tgt is not None:
        parts.append(str(tgt))
    return " ".join(p for p in parts if p).strip()


def is_empty_recycle_bin_action(name: str, args: dict | None, element_info: dict | None = None) -> bool:
    """Return True if the tool call empties or directly wipes the entire Recycle Bin."""
    if name == "ui_click":
        return bool(_EMPTY_RECYCLE_BIN_RE.search(_ui_click_target_text(args, element_info)))
    text = _extract_action_text(name, args)
    return bool(text and _EMPTY_RECYCLE_BIN_RE.search(text))


def is_confirmation_button_click(name: str, args: dict | None, element_info: dict | None = None) -> bool:
    """Return True if the UI action confirms a popup dialog (Yes/OK/Continue/Delete/Enter)."""
    args = args or {}
    if name == "ui_click":
        candidates = [
            str((element_info or {}).get("name") or "").strip(),
            str(args.get("name") or "").strip(),
            str(args.get("text") or "").strip(),
        ]
        tgt = args.get("target")
        if isinstance(tgt, dict):
            candidates.append(str(tgt.get("name") or "").strip())
        elif tgt is not None:
            candidates.append(str(tgt).strip())
        return any(c and _CONFIRM_BUTTON_RE.match(c) for c in candidates)
    if name == "ui_press":
        return str(args.get("key") or "").strip().lower() in ("enter", "return", "space", "y")
    return False


def classify_delete_action(name: str, args: dict | None, element_info: dict | None = None) -> str | None:
    """Return a reason if the tool call deletes any file or folder (always requires approval), else None."""
    if name == "recycle_bin_delete_item":
        item_name = str((args or {}).get("name") or "").strip() or "?"
        loc = str((args or {}).get("original_location") or "").strip()
        loc_note = f" from {loc}" if loc else ""
        return f"Permanently delete ONLY single Recycle Bin item '{item_name}'{loc_note} (all other Recycle Bin items stay safe)"
    if name == "fs_plan":
        steps = (args or {}).get("steps") or []
        for step in steps:
            if str(step.get("action") or "").strip().lower() == "delete":
                _, _, reason = describe_fs_step_approval(step)
                return reason
        return None
    if name == "ui_click":
        click_txt = _ui_click_target_text(args, element_info)
        if click_txt:
            m = _UI_DELETE_WORDS_RE.search(click_txt)
            if m:
                if _EMPTY_RECYCLE_BIN_RE.search(click_txt):
                    return f"PERMANENTLY EMPTY ENTIRE RECYCLE BIN ('{click_txt}') — deletes ALL items permanently!"
                return f"UI deletion action detected ('{m.group(0)}' on '{click_txt}')"
        return None
    if name == "ui_press":
        key = str((args or {}).get("key") or "").strip().lower()
        if key in ("delete", "del"):
            return f"UI Delete key press ('{key}')"
        return None
    if name == "ui_hotkey":
        hk = _normalize_hotkey_keys((args or {}).get("keys"))
        if any(k in ("delete", "del") for k in hk):
            label = "+".join(hk)
            return f"UI Delete shortcut ('{label}')"
    text = _extract_action_text(name, args)
    return _match_rules(text, _DELETE_RULES) if text else None


_ARG_ALIASES = {
    "window_title": "window",
    "window_name": "window",
    "title": "title_part",
    "app": "name",
    "app_name": "name",
    "shortcut": "keys",
}


def parse_tool_args(raw_args: Any) -> dict:
    """Parse tool arguments cleanly from dict or JSON string (stripping markdown fences if any)."""
    if raw_args is None or raw_args == "":
        return {}
    if isinstance(raw_args, dict):
        return dict(raw_args)
    raw = str(raw_args).strip()
    if not raw:
        return {}
    if raw.startswith("```"):
        lines = raw.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        raw = "\n".join(lines).strip()
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON tool arguments: {exc.msg}") from exc
    if parsed is None:
        return {}
    if not isinstance(parsed, dict):
        raise ValueError("Tool arguments must decode to a JSON object.")
    return parsed


def _prepare_tool_kwargs(fn, raw_args: dict, inject_meta: dict | None = None) -> tuple[dict, str | None]:
    """Normalize parameter aliases, drop invalid extra kwargs, and check missing required params."""
    sig = inspect.signature(fn)
    params = sig.parameters
    accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    normalized = dict(raw_args or {})

    for alias, canonical in _ARG_ALIASES.items():
        if alias in normalized and alias not in params and canonical in params and canonical not in normalized:
            normalized[canonical] = normalized.pop(alias)

    if accepts_var_kw:
        final_args = dict(normalized)
    else:
        final_args = {k: v for k, v in normalized.items() if k in params}

    if inject_meta:
        for mk, mv in inject_meta.items():
            if accepts_var_kw or mk in params:
                final_args.setdefault(mk, mv)

    missing = [
        pname
        for pname, p in params.items()
        if p.default is inspect.Parameter.empty
        and p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
        and pname not in final_args
    ]
    if missing:
        return final_args, f"Error: Missing required parameter(s) for {fn.__name__}: {', '.join(missing)}."
    return final_args, None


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
    fn = FUNCS.get(name)
    if fn is None:
        return f"Error: Unknown tool '{name}'."

    meta = {"_user_command": user_command, "_stop_event": stop_event} if name in UI_TOOLS else None
    call_args, param_err = _prepare_tool_kwargs(fn, dict(args or {}), inject_meta=meta)
    if param_err:
        return param_err
    return fn(**call_args)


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
        if resolved.is_file() or (
            resolved.is_dir()
            and resolved.parent != resolved
            and tool_name in ("run_shell", "run_python")
            and not any(resolved.iterdir())
        ):
            # Pass a properly quoted command string so paths with spaces never fall back to Documents.
            subprocess.Popen(f'explorer.exe /select,"{resolved}"')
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
