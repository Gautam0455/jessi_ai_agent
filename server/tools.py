import ctypes
import ctypes.wintypes as wt
import os
import shutil
import subprocess
import sys
import time
import webbrowser
from pathlib import Path
from dotenv import load_dotenv
import mss
import mss.tools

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


def focus_and_type(window_query, text, press_enter="true"):
    q = window_query.strip().lower()
    aliases = [q]
    if q in ("cmd", "command prompt", "terminal"):
        aliases.extend(["cmd.exe", "command prompt", "windowsterminal.exe", "powershell"])

    match = None
    for hwnd, _pid, proc, title in _enum_windows():
        haystack = f"{proc} {title}".lower()
        if any(a in haystack for a in aliases):
            match = (hwnd, proc, title)
            break

    if not match:
        return f"No open window matching '{window_query}' was found."

    hwnd, proc, title = match
    enter_cmd = (
        "\nStart-Sleep -Milliseconds 120\n[System.Windows.Forms.SendKeys]::SendWait('{ENTER}')"
        if str(press_enter).lower() in ("true", "1", "yes")
        else ""
    )
    script = f"""
{_WIN32_HELPER}
[WinFocus]::Focus([IntPtr]{hwnd})
Start-Sleep -Milliseconds 250
[System.Windows.Forms.Clipboard]::SetText($env:JESSI_TEXT)
Start-Sleep -Milliseconds 120
[System.Windows.Forms.SendKeys]::SendWait('^v'){enter_cmd}
"""
    _run_ps(script, extra_env={"JESSI_TEXT": text}, timeout=20)
    return f"Focused '{title}' ({proc}) and typed text."


def type_text(text, press_enter="false"):
    enter_cmd = (
        "\nStart-Sleep -Milliseconds 120\n[System.Windows.Forms.SendKeys]::SendWait('{ENTER}')"
        if str(press_enter).lower() in ("true", "1", "yes")
        else ""
    )
    script = f"""
Add-Type -AssemblyName System.Windows.Forms
[System.Windows.Forms.Clipboard]::SetText($env:JESSI_TEXT)
Start-Sleep -Milliseconds 120
[System.Windows.Forms.SendKeys]::SendWait('^v'){enter_cmd}
"""
    _run_ps(script, extra_env={"JESSI_TEXT": text})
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

    focus_script = f"""
{_WIN32_HELPER}
$proc = $null
for ($i = 0; $i -lt 30; $i++) {{
    $proc = Get-Process -Name "Cursor" -ErrorAction SilentlyContinue | Where-Object {{ $_.MainWindowHandle -ne 0 }} | Select-Object -First 1
    if ($proc) {{ break }}
    Start-Sleep -Milliseconds 300
}}
if (-not $proc) {{ throw "Cursor window did not open in time." }}
[WinFocus]::Focus($proc.MainWindowHandle)
"""
    _run_ps(focus_script, timeout=20)
    time.sleep(1.0)

    submit_cmd = (
        "\nStart-Sleep -Milliseconds 150\n[System.Windows.Forms.SendKeys]::SendWait('{ENTER}')"
        if str(submit).lower() in ("true", "1", "yes")
        else ""
    )
    paste_script = f"""
Add-Type -AssemblyName System.Windows.Forms
[System.Windows.Forms.Clipboard]::SetText($env:JESSI_PROMPT)
[System.Windows.Forms.SendKeys]::SendWait('^l')
Start-Sleep -Milliseconds 400
[System.Windows.Forms.SendKeys]::SendWait('^v'){submit_cmd}
"""
    _run_ps(paste_script, extra_env={"JESSI_PROMPT": prompt}, timeout=20)
    return "Opened Cursor and wrote prompt into Cursor AI chat."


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
    _tool("focus_and_type", "window_query", "text", optional=("press_enter",)),
    _tool("type_text", "text", optional=("press_enter",)),
    _tool("press_keys", "keys"),
    _tool("cursor_prompt", "prompt", optional=("project_path", "submit")),
]

NEEDS_APPROVAL = set() if FULL_PERMISSION else (set(FUNCS) - {"list_directory"})


def run_tool(name, args):
    return FUNCS[name](**args)
