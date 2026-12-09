import ctypes
import difflib
import os
import shutil
import threading
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv
from send2trash import send2trash

load_dotenv()

_AUDIT_LOCK = threading.Lock()
_PROTECTED_NAMES = {"system volume information", "$recycle.bin"}
_PROTECTED_PREFIXES = (
    Path(r"C:\Windows"),
    Path(r"C:\Program Files"),
    Path(r"C:\Program Files (x86)"),
    Path(r"C:\ProgramData"),
)


def get_allowed_roots() -> list[Path]:
    """Return resolved allowed root paths from FS_ALLOWED_ROOTS (default E:\\)."""
    raw = os.getenv("FS_ALLOWED_ROOTS", "E:\\")
    roots: list[Path] = []
    for part in raw.split(","):
        cleaned = part.strip()
        if cleaned:
            roots.append(Path(cleaned).resolve())
    return roots or [Path("E:\\").resolve()]


def _check_traversal_and_protected(raw_path: str | Path, allow_drive_root: bool) -> Path:
    raw_str = str(raw_path).strip()
    if not raw_str:
        raise ValueError("Path cannot be empty.")

    raw_obj = Path(raw_str)
    if ".." in raw_obj.parts:
        raise PermissionError(f"Path traversal ('..') is not allowed: {raw_str}")

    resolved = raw_obj.resolve()
    is_drive_root = resolved == Path(resolved.anchor)
    if is_drive_root and not allow_drive_root:
        raise PermissionError(f"Drive root operations are not allowed: {resolved}")

    home_root = Path.home().resolve()
    if resolved == home_root:
        raise PermissionError(f"User profile root is protected: {resolved}")

    if any(part.lower() in _PROTECTED_NAMES for part in resolved.parts):
        raise PermissionError(f"Protected system folder is not allowed: {resolved}")

    for prefix in _PROTECTED_PREFIXES:
        pref_res = prefix.resolve()
        if resolved == pref_res or pref_res in resolved.parents:
            raise PermissionError(f"Protected system path is not allowed: {resolved}")

    allowed_roots = get_allowed_roots()
    if not any(resolved == root or root in resolved.parents for root in allowed_roots):
        raise PermissionError(
            f"Path '{resolved}' is outside FS_ALLOWED_ROOTS ({', '.join(str(r) for r in allowed_roots)})."
        )

    return resolved


def resolve_safe(path: str | Path) -> Path:
    """Resolve and validate a target path, rejecting traversal, roots, protected dirs, and outside paths."""
    return _check_traversal_and_protected(path, allow_drive_root=False)


def resolve_browse_path(path: str | Path) -> Path:
    """Resolve a path for read-only browsing (allows exact FS_ALLOWED_ROOTS drive roots)."""
    return _check_traversal_and_protected(path, allow_drive_root=True)


def list_drives() -> list[str]:
    """Return available drive letters on Windows (e.g. ['C:', 'D:', 'E:'])."""
    drives: list[str] = []
    try:
        bitmask = ctypes.windll.kernel32.GetLogicalDrives()
        for i in range(26):
            if bitmask & (1 << i):
                drives.append(f"{chr(65 + i)}:")
    except Exception:
        for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ":
            if Path(f"{letter}:\\").exists():
                drives.append(f"{letter}:")
    return drives


def _entry_info(entry: Path) -> dict:
    try:
        st = entry.stat()
        size = 0 if entry.is_dir() else int(st.st_size)
        modified = datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds")
    except OSError:
        size = 0
        modified = ""
    return {
        "name": entry.name,
        "is_dir": entry.is_dir(),
        "size": size,
        "modified": modified,
    }


def list_dir(path: str | Path) -> list[dict]:
    """List directory entries as [{name, is_dir, size, modified}], sorted dirs first."""
    resolved = resolve_browse_path(path)
    if not resolved.is_dir():
        raise NotADirectoryError(f"Not a directory: {resolved}")
    children = sorted(
        resolved.iterdir(),
        key=lambda p: (not p.is_dir(), p.name.lower()),
    )
    return [_entry_info(p) for p in children]


def find_matches(parent: str | Path, name: str) -> list[dict]:
    """Case-insensitive and fuzzy match a file/folder name inside parent."""
    resolved_parent = resolve_browse_path(parent)
    if not resolved_parent.is_dir():
        raise NotADirectoryError(f"Not a directory: {resolved_parent}")

    query = name.strip().lower()
    if not query:
        return []

    children = sorted(
        resolved_parent.iterdir(),
        key=lambda p: (not p.is_dir(), p.name.lower()),
    )
    exact = [p for p in children if p.name.lower() == query]
    if exact:
        return [_entry_info(p) for p in exact]

    scored: list[tuple[float, Path]] = []
    for p in children:
        low = p.name.lower()
        if query in low or low in query:
            ratio = 0.95 if low.startswith(query) else 0.85
            scored.append((ratio, p))
        else:
            ratio = difflib.SequenceMatcher(None, query, low).ratio()
            if ratio >= 0.6:
                scored.append((ratio, p))

    scored.sort(key=lambda item: (-item[0], item[1].name.lower()))
    return [_entry_info(p) for _, p in scored]


def create_folder(path: str | Path) -> Path:
    resolved = resolve_safe(path)
    resolved.mkdir(parents=True, exist_ok=True)
    return resolved


def rename(path: str | Path, new_path: str | Path) -> Path:
    src = resolve_safe(path)
    dst = resolve_safe(new_path)
    if not src.exists():
        raise FileNotFoundError(f"Source does not exist: {src}")
    if dst.exists():
        raise FileExistsError(f"Destination already exists: {dst}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    src.rename(dst)
    return dst


def move(path: str | Path, new_path: str | Path) -> Path:
    src = resolve_safe(path)
    dst = resolve_safe(new_path)
    if not src.exists():
        raise FileNotFoundError(f"Source does not exist: {src}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dst))
    return dst


def copy(path: str | Path, new_path: str | Path) -> Path:
    src = resolve_safe(path)
    dst = resolve_safe(new_path)
    if not src.exists():
        raise FileNotFoundError(f"Source does not exist: {src}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.is_dir():
        shutil.copytree(src, dst, dirs_exist_ok=True)
    else:
        shutil.copy2(src, dst)
    return dst


def delete(path: str | Path, mode: str | None = None) -> Path:
    resolved = resolve_safe(path)
    if not resolved.exists():
        raise FileNotFoundError(f"Target does not exist: {resolved}")

    effective_mode = (mode or os.getenv("DELETE_MODE", "recycle")).strip().lower()
    if effective_mode not in ("recycle", "permanent"):
        raise ValueError(f"Invalid delete mode: {effective_mode}")

    if effective_mode == "permanent":
        if resolved.is_dir():
            shutil.rmtree(resolved)
        else:
            resolved.unlink()
    else:
        send2trash(str(resolved))
    return resolved


def verify_gone(path: str | Path) -> bool:
    resolved = resolve_safe(path)
    return not resolved.exists()


def audit_log(user_command: str, action: str, path: str, result: str) -> None:
    """Append an audit line to jessi_audit.log."""
    log_path = Path(os.getenv("JESSI_AUDIT_LOG", "jessi_audit.log"))
    ts = datetime.now().isoformat(timespec="seconds")
    line = (
        f"{ts} | cmd={user_command!r} | action={action} | path={path} | result={result}\n"
    )
    with _AUDIT_LOCK:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(line)
