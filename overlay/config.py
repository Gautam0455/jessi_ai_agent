from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

STATE_PATH = Path(os.getenv("JESSI_OVERLAY_STATE", "jessi_overlay.json"))


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        val = int(os.getenv(name, str(default)))
    except ValueError:
        val = default
    return max(minimum, min(maximum, val))


@dataclass
class OverlayConfig:
    enabled: bool
    dock_mode: str
    hide_in_fullscreen: bool
    auto_open_on_approval: bool
    autohide_on_blur: bool
    open_on_start: bool
    hotkey: str
    panel_width: int
    panel_height: int
    launcher_size: int
    server_url: str

    @classmethod
    def from_env(cls) -> "OverlayConfig":
        dock = os.getenv("OVERLAY_DOCK_MODE", "overlay").strip().lower()
        if dock not in ("overlay", "resize"):
            dock = "overlay"
        return cls(
            enabled=_env_bool("OVERLAY", True),
            dock_mode=dock,
            hide_in_fullscreen=_env_bool("OVERLAY_HIDE_IN_FULLSCREEN", True),
            auto_open_on_approval=_env_bool("OVERLAY_AUTO_OPEN_ON_APPROVAL", True),
            autohide_on_blur=_env_bool("OVERLAY_AUTOHIDE_ON_BLUR", False),
            open_on_start=_env_bool("OVERLAY_OPEN_ON_START", False),
            hotkey=os.getenv("OVERLAY_HOTKEY", "ctrl+alt+j").strip() or "ctrl+alt+j",
            panel_width=_env_int("OVERLAY_PANEL_WIDTH", 380, 300, 720),
            panel_height=_env_int("OVERLAY_PANEL_HEIGHT", 520, 360, 960),
            launcher_size=_env_int("OVERLAY_LAUNCHER_SIZE", 52, 40, 80),
            server_url=os.getenv("JESSI_SERVER_URL", "http://127.0.0.1:8000").rstrip("/"),
        )


def load_overlay_state(path: Path | None = None) -> dict:
    target = path or STATE_PATH
    try:
        if target.is_file():
            data = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {"monitor_device": "", "y_ratio": 1.0, "icon_hidden": True}


def save_overlay_state(state: dict, path: Path | None = None) -> None:
    target = path or STATE_PATH
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(state, indent=2), encoding="utf-8")
    except OSError:
        pass
