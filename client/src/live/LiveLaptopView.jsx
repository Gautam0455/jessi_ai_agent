import { useCallback, useEffect, useRef, useState } from "react";
import PermissionBox from "./PermissionBox";

const QUALITY_PRESETS = {
  low: { label: "Low", max_width: 960, quality: 62, fps: 6 },
  med: { label: "Med", max_width: 1280, quality: 74, fps: 8 },
  hd: { label: "HD", max_width: 1600, quality: 84, fps: 8 },
};

function defaultQualityKey() {
  return window.innerWidth <= 820 ? "hd" : "med";
}

function defaultZoom() {
  return 1;
}

const MIN_ZOOM = 1;
const MAX_ZOOM = 5;

const QUICK_KEYS = [
  { label: "Esc", payload: { type: "key", key: "esc" } },
  { label: "Enter", payload: { type: "key", key: "enter" } },
  { label: "Tab", payload: { type: "key", key: "tab" } },
  { label: "⌫", payload: { type: "key", key: "backspace" } },
  { label: "Alt+Tab", payload: { type: "hotkey", keys: ["alt", "tab"] } },
  { label: "Win", payload: { type: "key", key: "win" } },
  { label: "Copy", payload: { type: "hotkey", keys: ["ctrl", "c"] } },
  { label: "Paste", payload: { type: "hotkey", keys: ["ctrl", "v"] } },
  { label: "Ctrl+L", payload: { type: "hotkey", keys: ["ctrl", "l"] } },
  { label: "Ctrl+T", payload: { type: "hotkey", keys: ["ctrl", "t"] } },
  { label: "Ctrl+W", payload: { type: "hotkey", keys: ["ctrl", "w"] } },
];

const APP_ACTIONS = [
  { label: "Chrome", name: "chrome" },
  { label: "Files", name: "explorer" },
  { label: "Desktop", name: "desktop" },
];

const STEP_STATUS_ICON = {
  running: "⏳",
  done: "✅",
  denied: "🚫",
  blocked: "⛔",
  error: "❌",
};

export default function LiveLaptopView({
  assistantName = "Jessi",
  busy = false,
  elapsedSec = 0,
  steps = [],
  activities = [],
  uiActions = [],
  latestReply = null,
  pendingApproval = null,
  onAnswer,
  onStop,
  onSendPrompt,
  onAuthExpired,
  sidebarOpen = false,
  onToggleSidebar,
}) {
  const [streamStatus, setStreamStatus] = useState("connecting"); // connecting | live | paused | offline | error
  const [streamError, setStreamError] = useState("");
  const [monitors, setMonitors] = useState([]);
  const [monitorId, setMonitorId] = useState(1);
  const [qualityKey, setQualityKey] = useState(defaultQualityKey);
  const [paused, setPaused] = useState(false);
  const [controlEnabled, setControlEnabled] = useState(true);
  const [mode, setMode] = useState(() => (window.innerWidth <= 820 ? "control" : "watch")); // watch | control
  const [nextRightClick, setNextRightClick] = useState(false);
  const [dragMode, setDragMode] = useState(false);
  const [fullscreen, setFullscreen] = useState(() => window.innerWidth <= 820);
  const [zoom, setZoom] = useState(defaultZoom);
  const [pan, setPan] = useState({ x: 0, y: 0 });
  const [fsPrompt, setFsPrompt] = useState("");
  const [frameUrl, setFrameUrl] = useState("");
  const [frameMeta, setFrameMeta] = useState({
    w: 1280,
    h: 720,
    sw: 1920,
    sh: 1080,
    cx: null,
    cy: null,
  });
  const [liveFps, setLiveFps] = useState(0);
  const [ripple, setRipple] = useState(null); // { nx, ny, kind, id }
  const [laptopLocked, setLaptopLocked] = useState(false);
  const [laptopAsleep, setLaptopAsleep] = useState(false);
  const [unlockPin, setUnlockPin] = useState("");
  const [unlockBusy, setUnlockBusy] = useState(false);
  const [unlockError, setUnlockError] = useState("");

  const wsRef = useRef(null);
  const imgRef = useRef(null);
  const wrapRef = useRef(null);
  const remoteInputRef = useRef(null);
  const railDragRef = useRef(null);
  const lastPointerRef = useRef({ nx: 0.5, ny: 0.5 });
  const modeRef = useRef(mode);
  const activeUrlRef = useRef("");
  const pendingUrlRef = useRef("");
  const fpsCounterRef = useRef({ count: 0, start: Date.now() });
  const lastTapRef = useRef({ time: 0, nx: 0, ny: 0 });
  const longPressTimerRef = useRef(null);
  const pinchRef = useRef(null);
  const panDragRef = useRef(null);
  const zoomRef = useRef(defaultZoom());
  const panStateRef = useRef({ x: 0, y: 0 });
  const touchStartRef = useRef(null);
  const longPressTriggeredRef = useRef(false);
  const rippleTimerRef = useRef(null);

  const sendScreenCmd = useCallback((payload) => {
    const sock = wsRef.current;
    if (!sock || sock.readyState !== WebSocket.OPEN) return false;
    const needsTarget = payload && ["type", "key", "hotkey"].includes(payload.type);
    const pt = lastPointerRef.current;
    const body =
      needsTarget && pt && payload.nx == null
        ? { ...payload, nx: pt.nx, ny: pt.ny }
        : payload;
    sock.send(JSON.stringify(body));
    return true;
  }, []);

  modeRef.current = mode;

  const showTapRipple = useCallback((nx, ny, kind = "left") => {
    clearTimeout(rippleTimerRef.current);
    setRipple({ nx, ny, kind, id: Date.now() });
    rippleTimerRef.current = setTimeout(() => setRipple(null), 550);
  }, []);

  // Connect to WS /ws/screen
  useEffect(() => {
    let stopped = false;
    let reconnectTimer = null;

    const connect = () => {
      if (stopped) return;
      setStreamStatus("connecting");
      setStreamError("");
      const scheme = location.protocol === "https:" ? "wss" : "ws";
      const socket = new WebSocket(`${scheme}://${location.host}/ws/screen`);
      socket.binaryType = "blob";
      wsRef.current = socket;

      socket.onopen = () => {
        if (stopped) return;
        const preset = QUALITY_PRESETS[qualityKey] || QUALITY_PRESETS.med;
        socket.send(
          JSON.stringify({
            type: "config",
            max_width: preset.max_width,
            quality: preset.quality,
            fps: preset.fps,
            paused,
          })
        );
      };

      socket.onmessage = (event) => {
        if (stopped) return;
        if (event.data instanceof Blob) {
          const url = URL.createObjectURL(event.data);
          if (pendingUrlRef.current && pendingUrlRef.current !== activeUrlRef.current) {
            URL.revokeObjectURL(pendingUrlRef.current);
          }
          pendingUrlRef.current = url;
          setFrameUrl(url);
          setStreamStatus((prev) => (prev === "paused" ? "paused" : "live"));

          const now = Date.now();
          fpsCounterRef.current.count += 1;
          const dt = now - fpsCounterRef.current.start;
          if (dt >= 1000) {
            setLiveFps(Math.round((fpsCounterRef.current.count * 1000) / dt));
            fpsCounterRef.current = { count: 0, start: now };
          }
          return;
        }

        if (typeof event.data === "string") {
          try {
            const msg = JSON.parse(event.data);
            if (msg.type === "screen_meta") {
              if (Array.isArray(msg.monitors)) setMonitors(msg.monitors);
              if (msg.monitor != null) setMonitorId(msg.monitor);
              if (msg.control_enabled != null) setControlEnabled(Boolean(msg.control_enabled));
              if (msg.locked != null) setLaptopLocked(Boolean(msg.locked));
              if (msg.display_asleep != null || msg.screensaver != null) {
                setLaptopAsleep(Boolean(msg.display_asleep || msg.screensaver));
              }
              if (msg.paused != null) {
                setPaused(Boolean(msg.paused));
                setStreamStatus(msg.paused ? "paused" : "live");
              }
            } else if (msg.type === "session_state") {
              setLaptopLocked(Boolean(msg.locked));
              setLaptopAsleep(Boolean(msg.display_asleep || msg.screensaver));
              if (!msg.locked) {
                setUnlockError("");
                setUnlockBusy(false);
              }
            } else if (msg.type === "frame_meta") {
              setFrameMeta({
                w: msg.w || 1280,
                h: msg.h || 720,
                sw: msg.sw || 1920,
                sh: msg.sh || 1080,
                cx: msg.cx ?? null,
                cy: msg.cy ?? null,
              });
            } else if (msg.type === "screen_error") {
              setStreamError(msg.error || "Screen capture error.");
              setStreamStatus("error");
            } else if (msg.type === "input_ack") {
              if (msg.locked != null) setLaptopLocked(Boolean(msg.locked));
              if (msg.display_asleep != null || msg.screensaver != null) {
                setLaptopAsleep(Boolean(msg.display_asleep || msg.screensaver));
              }
              if (msg.action === "unlock") {
                setUnlockBusy(false);
                if (msg.ok && msg.unlocked) {
                  setUnlockPin("");
                  setUnlockError("");
                  setLaptopLocked(false);
                } else {
                  setUnlockError(msg.error || "Laptop unlock nahi hua.");
                }
              } else if (msg.action === "click" && msg.button !== "right") {
                if (msg.locked) {
                  remoteInputRef.current?.blur();
                } else if (msg.editable) {
                  openRemoteKeyboard();
                } else {
                  remoteInputRef.current?.blur();
                }
              }
            }
          } catch {
            // Ignore malformed JSON frames
          }
        }
      };

      socket.onclose = (ev) => {
        if (stopped) return;
        setLiveFps(0);
        if (ev?.code === 4401) {
          stopped = true;
          setStreamStatus("offline");
          onAuthExpired?.();
          return;
        }
        setStreamStatus("offline");
        reconnectTimer = setTimeout(connect, 2500);
      };

      socket.onerror = () => {
        if (!stopped) setStreamStatus("offline");
      };
    };

    connect();
    return () => {
      stopped = true;
      clearTimeout(reconnectTimer);
      clearTimeout(longPressTimerRef.current);
      clearTimeout(rippleTimerRef.current);
      try {
        wsRef.current?.close();
      } catch {
        // Ignore close errors
      }
      if (activeUrlRef.current) {
        URL.revokeObjectURL(activeUrlRef.current);
        activeUrlRef.current = "";
      }
      if (pendingUrlRef.current) {
        URL.revokeObjectURL(pendingUrlRef.current);
        pendingUrlRef.current = "";
      }
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [onAuthExpired]);

  useEffect(() => {
    const applyViewport = () => {
      const height = Math.round(window.visualViewport?.height || window.innerHeight);
      document.documentElement.style.setProperty("--app-vh", `${height}px`);
    };
    applyViewport();
    window.visualViewport?.addEventListener("resize", applyViewport);
    window.visualViewport?.addEventListener("scroll", applyViewport);
    window.addEventListener("resize", applyViewport);
    return () => {
      window.visualViewport?.removeEventListener("resize", applyViewport);
      window.visualViewport?.removeEventListener("scroll", applyViewport);
      window.removeEventListener("resize", applyViewport);
    };
  }, []);

  useEffect(() => {
    const el = wrapRef.current;
    if (!el) return undefined;
    const prevent = (event) => {
      if (modeRef.current === "control") event.preventDefault();
    };
    el.addEventListener("touchmove", prevent, { passive: false });
    return () => el.removeEventListener("touchmove", prevent);
  }, [frameUrl, mode]);

  const handleImgLoad = () => {
    if (pendingUrlRef.current && pendingUrlRef.current !== activeUrlRef.current) {
      if (activeUrlRef.current) {
        URL.revokeObjectURL(activeUrlRef.current);
      }
      activeUrlRef.current = pendingUrlRef.current;
    }
  };

  const togglePause = () => {
    const next = !paused;
    setPaused(next);
    setStreamStatus(next ? "paused" : "live");
    sendScreenCmd({ type: "config", paused: next });
  };

  const handleQualityChange = (key) => {
    const preset = QUALITY_PRESETS[key];
    if (!preset) return;
    setQualityKey(key);
    sendScreenCmd({
      type: "config",
      max_width: preset.max_width,
      quality: preset.quality,
      fps: preset.fps,
    });
  };

  const handleMonitorChange = (e) => {
    const nextId = Number(e.target.value);
    setMonitorId(nextId);
    sendScreenCmd({ type: "config", monitor: nextId });
  };

  // Convert pointer/touch clientX/Y to normalized [0..1] on the rendered laptop image
  const getNormalizedCoords = (clientX, clientY) => {
    const el = imgRef.current;
    if (!el) return null;
    const rect = el.getBoundingClientRect();
    if (!rect.width || !rect.height) return null;
    const nx = (clientX - rect.left) / rect.width;
    const ny = (clientY - rect.top) / rect.height;
    if (nx < 0 || nx > 1 || ny < 0 || ny > 1) return null;
    const pt = { nx: Math.max(0, Math.min(1, nx)), ny: Math.max(0, Math.min(1, ny)) };
    lastPointerRef.current = pt;
    return pt;
  };

  // Desktop mouse click in Control mode
  const handleMouseClick = (e) => {
    if (mode !== "control" || !controlEnabled) return;
    // Touch events are handled by onTouchStart/End to avoid duplicate clicks
    if (e.nativeEvent?.sourceCapabilities?.firesTouchEvents) return;
    const pt = getNormalizedCoords(e.clientX, e.clientY);
    if (!pt) return;
    const button = nextRightClick ? "right" : "left";
    const isDouble = e.detail === 2 && !nextRightClick;
    if (nextRightClick) setNextRightClick(false);
    sendScreenCmd({ type: "click", nx: pt.nx, ny: pt.ny, button, double: isDouble });
    showTapRipple(pt.nx, pt.ny, button);
  };

  const handleContextMenu = (e) => {
    if (mode !== "control" || !controlEnabled) return;
    e.preventDefault();
    const pt = getNormalizedCoords(e.clientX, e.clientY);
    if (!pt) return;
    sendScreenCmd({ type: "click", nx: pt.nx, ny: pt.ny, button: "right", double: false });
    showTapRipple(pt.nx, pt.ny, "right");
  };

  const handleWheel = (e) => {
    if (mode !== "control" || !controlEnabled) return;
    e.preventDefault();
    const pt = getNormalizedCoords(e.clientX, e.clientY);
    const dy = e.deltaY > 0 ? -3 : 3;
    sendScreenCmd({ type: "scroll", nx: pt?.nx, ny: pt?.ny, dx: 0, dy });
  };

  // Mobile touch gestures in Control mode:
  // Tap = left click, Double tap = double click, Long press (480ms) = right click, 2-finger vertical drag = scroll
  const handleTouchStart = (e) => {
    if (e.target?.closest?.(".laptop-scroll-rail")) return;
    if (mode !== "control") {
      handleZoomTouchStart(e);
      return;
    }
    if (!controlEnabled) return;
    clearTimeout(longPressTimerRef.current);
    longPressTriggeredRef.current = false;

    if (e.touches.length === 2) {
      const midY = (e.touches[0].clientY + e.touches[1].clientY) / 2;
      const midX = (e.touches[0].clientX + e.touches[1].clientX) / 2;
      touchStartRef.current = { fingers: 2, x: midX, y: midY, lastY: midY };
      return;
    }

    if (e.touches.length === 1) {
      const t = e.touches[0];
      const pt = getNormalizedCoords(t.clientX, t.clientY);
      touchStartRef.current = {
        fingers: 1,
        x: t.clientX,
        y: t.clientY,
        pt,
        moved: false,
        panX: panStateRef.current.x,
        panY: panStateRef.current.y,
      };
      if (pt) {
        longPressTimerRef.current = setTimeout(() => {
          if (touchStartRef.current && !touchStartRef.current.moved) {
            longPressTriggeredRef.current = true;
            sendScreenCmd({ type: "click", nx: pt.nx, ny: pt.ny, button: "right", double: false });
            showTapRipple(pt.nx, pt.ny, "right");
          }
        }, 480);
      }
    }
  };

  const handleTouchMove = (e) => {
    if (e.target?.closest?.(".laptop-scroll-rail")) return;
    if (mode !== "control") {
      handleZoomTouchMove(e);
      return;
    }
    if (!controlEnabled || !touchStartRef.current) return;

    if (e.touches.length === 2 && touchStartRef.current.fingers === 2) {
      e.preventDefault();
      const midY = (e.touches[0].clientY + e.touches[1].clientY) / 2;
      const midX = (e.touches[0].clientX + e.touches[1].clientX) / 2;
      const deltaY = midY - touchStartRef.current.lastY;
      if (Math.abs(deltaY) >= 18) {
        const pt = getNormalizedCoords(midX, midY);
        sendLaptopScroll(deltaY > 0 ? 3 : -3, pt);
        touchStartRef.current.lastY = midY;
      }
      return;
    }

    if (e.touches.length === 1 && touchStartRef.current.fingers === 1) {
      const t = e.touches[0];
      const dx = t.clientX - touchStartRef.current.x;
      const dy = t.clientY - touchStartRef.current.y;
      const dist = Math.hypot(dx, dy);
      if (dist > 12) {
        touchStartRef.current.moved = true;
        clearTimeout(longPressTimerRef.current);
        if (dragMode) {
          e.preventDefault();
          touchStartRef.current.endX = t.clientX;
          touchStartRef.current.endY = t.clientY;
        } else if (zoomRef.current > 1.01) {
          e.preventDefault();
          applyZoom(zoomRef.current, {
            x: touchStartRef.current.panX + dx,
            y: touchStartRef.current.panY + dy,
          });
        } else {
          e.preventDefault();
          const lastY = touchStartRef.current.lastY ?? touchStartRef.current.y;
          const deltaY = t.clientY - lastY;
          if (Math.abs(deltaY) >= 12) {
            sendLaptopScroll(deltaY > 0 ? 3 : -3, touchStartRef.current.pt);
            touchStartRef.current.lastY = t.clientY;
          }
        }
      }
    }
  };

  const handleTouchEnd = (e) => {
    if (e.target?.closest?.(".laptop-scroll-rail")) return;
    handleZoomTouchEnd();
    if (mode !== "control" || !controlEnabled) return;
    clearTimeout(longPressTimerRef.current);
    const start = touchStartRef.current;
    touchStartRef.current = null;
    if (dragMode && start?.moved && start.pt) {
      const t = e.changedTouches?.[0];
      const end = t ? getNormalizedCoords(t.clientX, t.clientY) : null;
      if (end) {
        sendScreenCmd({
          type: "drag",
          nx1: start.pt.nx,
          ny1: start.pt.ny,
          nx2: end.nx,
          ny2: end.ny,
        });
      }
      return;
    }
    if (!start || start.fingers !== 1 || start.moved || longPressTriggeredRef.current) return;
    e.preventDefault();

    const pt = start.pt;
    if (!pt) return;

    if (nextRightClick) {
      setNextRightClick(false);
      sendScreenCmd({ type: "click", nx: pt.nx, ny: pt.ny, button: "right", double: false });
      showTapRipple(pt.nx, pt.ny, "right");
      remoteInputRef.current?.blur();
      return;
    }

    const now = Date.now();
    const prev = lastTapRef.current;
    const isDouble =
      now - prev.time < 320 && Math.hypot(pt.nx - prev.nx, pt.ny - prev.ny) < 0.06;
    lastTapRef.current = { time: isDouble ? 0 : now, nx: pt.nx, ny: pt.ny };

    sendScreenCmd({ type: "click", nx: pt.nx, ny: pt.ny, button: "left", double: isDouble });
    showTapRipple(pt.nx, pt.ny, isDouble ? "double" : "left");
  };

  const openRemoteKeyboard = () => {
    const el = remoteInputRef.current;
    if (!el) return;
    el.focus({ preventScroll: true });
  };

  const sendLiveLaptopText = (text) => {
    if (!text) return;
    sendScreenCmd({ type: "type", text, press_enter: false });
  };

  const flushLiveLaptopInput = (el) => {
    if (!el) return;
    const text = el.value || "";
    el.value = "";
    sendLiveLaptopText(text);
  };

  const clampZoom = (value) => Math.max(MIN_ZOOM, Math.min(MAX_ZOOM, value));

  const clampPan = (x, y, z) => {
    if (z <= 1.01) return { x: 0, y: 0 };
    const img = imgRef.current;
    const wrap = img?.closest(".laptop-stage-wrap");
    const stage = img?.closest(".laptop-stage");
    const wrapW = wrap?.clientWidth || window.innerWidth;
    const wrapH = wrap?.clientHeight || window.innerHeight;
    const stageW = stage?.offsetWidth || wrapW;
    const stageH = stage?.offsetHeight || wrapH;
    const maxX = Math.max(24, Math.round((stageW * z - wrapW) / 2 + 24));
    const maxY = Math.max(24, Math.round((stageH * z - wrapH) / 2 + 24));
    return {
      x: Math.max(-maxX, Math.min(maxX, x)),
      y: Math.max(-maxY, Math.min(maxY, y)),
    };
  };

  const applyZoom = (nextZoom, nextPan = panStateRef.current) => {
    const z = clampZoom(nextZoom);
    const panNext = clampPan(nextPan.x, nextPan.y, z);
    zoomRef.current = z;
    panStateRef.current = panNext;
    setZoom(z);
    setPan(panNext);
  };

  const sendLaptopScroll = (dy, pt = null) => {
    if (pt) lastPointerRef.current = pt;
    const { nx, ny } = lastPointerRef.current;
    sendScreenCmd({ type: "scroll", nx, ny, dx: 0, dy });
  };

  const handleRailTouchStart = (e) => {
    e.stopPropagation();
    const t = e.touches[0];
    railDragRef.current = { y: t.clientY };
  };

  const handleRailTouchMove = (e) => {
    e.preventDefault();
    e.stopPropagation();
    const t = e.touches[0];
    if (!railDragRef.current) return;
    const dy = t.clientY - railDragRef.current.y;
    if (Math.abs(dy) >= 14) {
      sendLaptopScroll(dy > 0 ? -3 : 3);
      railDragRef.current.y = t.clientY;
    }
  };

  const handleRailTouchEnd = (e) => {
    e.stopPropagation();
    railDragRef.current = null;
  };

  const handleZoomTouchStart = (e) => {
    if (e.touches.length === 2) {
      const dist = Math.hypot(
        e.touches[0].clientX - e.touches[1].clientX,
        e.touches[0].clientY - e.touches[1].clientY
      );
      pinchRef.current = { dist, zoom: zoomRef.current };
      panDragRef.current = null;
      return true;
    }
    if (e.touches.length === 1 && zoomRef.current > 1.01 && mode !== "control") {
      const t = e.touches[0];
      panDragRef.current = {
        x: t.clientX,
        y: t.clientY,
        panX: panStateRef.current.x,
        panY: panStateRef.current.y,
      };
      return true;
    }
    return false;
  };

  const handleZoomTouchMove = (e) => {
    if (e.touches.length === 2 && pinchRef.current) {
      e.preventDefault();
      const dist = Math.hypot(
        e.touches[0].clientX - e.touches[1].clientX,
        e.touches[0].clientY - e.touches[1].clientY
      );
      if (pinchRef.current.dist > 0) {
        applyZoom(pinchRef.current.zoom * (dist / pinchRef.current.dist));
      }
      return true;
    }
    if (e.touches.length === 1 && panDragRef.current) {
      e.preventDefault();
      const t = e.touches[0];
      applyZoom(zoomRef.current, {
        x: panDragRef.current.panX + (t.clientX - panDragRef.current.x),
        y: panDragRef.current.panY + (t.clientY - panDragRef.current.y),
      });
      return true;
    }
    return false;
  };

  const handleZoomTouchEnd = () => {
    pinchRef.current = null;
    panDragRef.current = null;
  };

  const launchLaptopApp = (name) => {
    sendScreenCmd({ type: "launch", name });
  };

  const wakeLaptopScreen = () => {
    sendScreenCmd({ type: "wake" });
  };

  const submitLaptopUnlock = (e) => {
    e?.preventDefault?.();
    const pin = unlockPin.trim();
    if (!pin || unlockBusy) return;
    setUnlockBusy(true);
    setUnlockError("");
    sendScreenCmd({ type: "unlock", pin });
  };

  const handleLiveLaptopInput = (e) => {
    if (e.nativeEvent?.isComposing) return;
    flushLiveLaptopInput(e.currentTarget);
  };

  const handleLiveLaptopKeyDown = (e) => {
    if (e.key === "Backspace") {
      e.preventDefault();
      if (e.currentTarget.value) {
        e.currentTarget.value = "";
        return;
      }
      sendScreenCmd({ type: "key", key: "backspace" });
      return;
    }
    if (e.key === "Enter") {
      e.preventDefault();
      flushLiveLaptopInput(e.currentTarget);
      sendScreenCmd({ type: "key", key: "enter" });
    }
  };

  const handleLiveLaptopBeforeInput = (e) => {
    const kind = e.nativeEvent?.inputType || "";
    if (kind === "deleteContentBackward" || kind === "deleteContentForward") {
      e.preventDefault();
      sendScreenCmd({ type: "key", key: kind === "deleteContentForward" ? "delete" : "backspace" });
    }
  };

  const handleFullscreenPromptSubmit = (e) => {
    e.preventDefault();
    const trimmed = fsPrompt.trim();
    if (!trimmed || busy) return;
    onSendPrompt?.(trimmed);
    setFsPrompt("");
  };

  // Build unified live feed of what Jessi is doing right now
  const liveFeed =
    steps.length > 0
      ? steps.slice(-6).map((s) => ({
          id: s.id,
          status: s.status,
          label: s.tool,
          detail: s.argsDesc || s.tool,
          output: s.result || "",
        }))
      : uiActions.length > 0
        ? uiActions.slice(-6).map((a) => ({
            id: `ua-${a.step}`,
            status: a.status,
            label: a.action,
            detail: a.message || a.target || a.action,
            output: "",
          }))
        : activities.slice(-6).map((a) => ({
            id: a.id,
            status: a.status,
            label: a.tool || "Step",
            detail: a.detail,
            output: a.output || "",
          }));

  const runningItem = liveFeed.find((item) => item.status === "running");

  const formatTimer = (sec) => {
    const s = Math.max(0, Math.floor(sec || 0));
    return `${String(Math.floor(s / 60)).padStart(2, "0")}:${String(s % 60).padStart(2, "0")}`;
  };

  return (
    <section className={`laptop-view-shell ${fullscreen ? "fullscreen" : ""}`}>
      {/* Toolbar */}
      <div className="laptop-toolbar">
        <div className="laptop-toolbar-left">
          {onToggleSidebar && fullscreen && !sidebarOpen && (
            <button
              type="button"
              className="sidebar-dots-btn"
              onClick={onToggleSidebar}
              aria-label="Open sidebar menu"
              aria-expanded={false}
              title="Sidebar menu"
            >
              <span />
              <span />
              <span />
            </button>
          )}
          <span className={`laptop-status-pill ${streamStatus}`}>
            <span className="laptop-status-dot" />
            {streamStatus === "live"
              ? `LIVE · ${liveFps} fps`
              : streamStatus === "paused"
                ? "PAUSED"
                : streamStatus === "connecting"
                  ? "Connecting…"
                  : "Offline"}
          </span>
          <span className="laptop-res-tag">
            {frameMeta.sw}×{frameMeta.sh}
          </span>
        </div>

        <div className="laptop-toolbar-actions">
          <div className="laptop-mode-switch" role="group" aria-label="Interaction mode">
            <button
              type="button"
              className={`laptop-chip ${mode === "watch" ? "active" : ""}`}
              onClick={() => {
                setMode("watch");
                setNextRightClick(false);
              }}
              title="Watch only — touches will not click laptop"
            >
              👁 Watch
            </button>
            <button
              type="button"
              className={`laptop-chip control ${mode === "control" ? "active" : ""}`}
              onClick={() => {
                setMode("control");
              }}
              disabled={!controlEnabled}
              title="Control mode — tap screen to click laptop"
            >
              🖱 Control
            </button>
          </div>

          <button
            type="button"
            className="laptop-chip"
            onClick={togglePause}
            title={paused ? "Resume stream" : "Pause stream"}
          >
            {paused ? "▶" : "⏸"}
          </button>

          <select
            className="laptop-select"
            value={qualityKey}
            onChange={(e) => handleQualityChange(e.target.value)}
            aria-label="Stream quality"
          >
            {Object.entries(QUALITY_PRESETS).map(([k, p]) => (
              <option key={k} value={k}>
                {p.label}
              </option>
            ))}
          </select>

          {monitors.length > 1 && (
            <select
              className="laptop-select"
              value={monitorId}
              onChange={handleMonitorChange}
              aria-label="Monitor selector"
            >
              {monitors.map((m) => (
                <option key={m.id} value={m.id}>
                  {m.label}
                </option>
              ))}
            </select>
          )}

          <button
            type="button"
            className="laptop-chip"
            onClick={() => applyZoom(zoomRef.current - 0.4)}
            title="Zoom out"
          >
            −
          </button>
          <button
            type="button"
            className="laptop-chip"
            onClick={() => applyZoom(1)}
            title="Reset zoom"
          >
            {zoom.toFixed(1)}x
          </button>
          <button
            type="button"
            className="laptop-chip"
            onClick={() => applyZoom(zoomRef.current + 0.4)}
            title="Zoom in"
          >
            +
          </button>
          <button
            type="button"
            className="laptop-chip"
            onClick={() => setFullscreen((f) => !f)}
            title={fullscreen ? "Exit fullscreen" : "Fullscreen laptop view"}
          >
            {fullscreen ? "✕ Exit" : "⛶ Full"}
          </button>
        </div>
      </div>

      {/* Live Laptop Screen Stage */}
      <div
        ref={wrapRef}
        className={`laptop-stage-wrap ${mode === "control" ? "control-active" : ""}`}
        onTouchStart={handleTouchStart}
        onTouchMove={handleTouchMove}
        onTouchEnd={handleTouchEnd}
      >
        {frameUrl ? (
          <div
            className="laptop-stage"
            style={{
              transform: `translate(${pan.x}px, ${pan.y}px) scale(${zoom})`,
            }}
          >
            <img
              ref={imgRef}
              src={frameUrl}
              alt="Live laptop screen"
              className="laptop-screen-img"
              draggable={false}
              onLoad={handleImgLoad}
              onClick={handleMouseClick}
              onContextMenu={handleContextMenu}
              onWheel={handleWheel}
            />
            <svg
              className="laptop-screen-overlay"
              viewBox={`0 0 ${frameMeta.w || 1280} ${frameMeta.h || 720}`}
              preserveAspectRatio="none"
            >
              {frameMeta.cx != null && frameMeta.cy != null && (
                <g>
                  <circle
                    cx={frameMeta.cx * (frameMeta.w || 1280)}
                    cy={frameMeta.cy * (frameMeta.h || 720)}
                    r="16"
                    className="laptop-cursor-ring"
                  />
                  <circle
                    cx={frameMeta.cx * (frameMeta.w || 1280)}
                    cy={frameMeta.cy * (frameMeta.h || 720)}
                    r="4.5"
                    className="laptop-cursor-dot"
                  />
                </g>
              )}
              {ripple && (
                <circle
                  key={ripple.id}
                  cx={ripple.nx * (frameMeta.w || 1280)}
                  cy={ripple.ny * (frameMeta.h || 720)}
                  r="26"
                  className={`laptop-tap-ripple ${ripple.kind}`}
                />
              )}
            </svg>
          </div>
        ) : (
          <div className="laptop-stage-empty">
            {streamError ? (
              <span className="laptop-error-text">⚠️ {streamError}</span>
            ) : (
              <span>Connecting to laptop screen…</span>
            )}
          </div>
        )}
        {(laptopLocked || laptopAsleep || streamStatus === "error") && (
          <div className="laptop-lock-overlay">
            <div className="laptop-lock-card">
              <div className="laptop-lock-title">
                {laptopLocked ? "Laptop locked" : "Laptop screen sleep"}
              </div>
              <p className="laptop-lock-copy">
                {laptopLocked
                  ? "Mobile se Windows PIN daal kar lock kholo."
                  : "Wake dabao, laptop screen wapas on ho jayegi."}
              </p>
              <button type="button" className="laptop-lock-wake-btn" onClick={wakeLaptopScreen}>
                Wake laptop
              </button>
              {laptopLocked && (
                <form className="laptop-unlock-form" onSubmit={submitLaptopUnlock}>
                  <input
                    type="password"
                    inputMode="numeric"
                    autoComplete="one-time-code"
                    className="laptop-unlock-input"
                    placeholder="Windows PIN"
                    value={unlockPin}
                    onChange={(e) => setUnlockPin(e.target.value)}
                    disabled={unlockBusy}
                  />
                  <button
                    type="submit"
                    className="laptop-unlock-btn"
                    disabled={unlockBusy || !unlockPin.trim()}
                  >
                    {unlockBusy ? "Unlocking…" : "Unlock"}
                  </button>
                </form>
              )}
              {unlockError && <div className="laptop-lock-error">{unlockError}</div>}
            </div>
          </div>
        )}
        {mode === "control" && controlEnabled && frameUrl && (
          <div
            className="laptop-scroll-rail"
            onTouchStart={handleRailTouchStart}
            onTouchMove={handleRailTouchMove}
            onTouchEnd={handleRailTouchEnd}
          >
            <button
              type="button"
              className="laptop-scroll-btn"
              onClick={() => sendLaptopScroll(4)}
              title="Scroll up"
            >
              ▲
            </button>
            <div className="laptop-scroll-track" aria-hidden="true">
              <div className="laptop-scroll-thumb" />
            </div>
            <button
              type="button"
              className="laptop-scroll-btn"
              onClick={() => sendLaptopScroll(-4)}
              title="Scroll down"
            >
              ▼
            </button>
          </div>
        )}
      </div>

      {/* Direct Remote Control Bar (only in Control mode) */}
      {mode === "control" && controlEnabled && (
        <div className="laptop-control-bar">
          <input
            ref={remoteInputRef}
            type="text"
            className="laptop-live-type-capture"
            aria-label="Laptop direct typing"
            autoCapitalize="off"
            autoCorrect="off"
            autoComplete="off"
            inputMode="text"
            enterKeyHint="enter"
            onInput={handleLiveLaptopInput}
            onKeyDown={handleLiveLaptopKeyDown}
            onBeforeInput={handleLiveLaptopBeforeInput}
            onCompositionEnd={(e) => flushLiveLaptopInput(e.currentTarget)}
          />
          <div className="laptop-app-actions">
            <button type="button" className="laptop-key-btn armed" onClick={() => launchLaptopApp("chrome")}>
              Chrome
            </button>
            {APP_ACTIONS.filter((item) => item.name !== "chrome").map((item) => (
              <button
                key={item.name}
                type="button"
                className="laptop-key-btn"
                onClick={() => launchLaptopApp(item.name)}
              >
                {item.label}
              </button>
            ))}
            <button
              type="button"
              className="laptop-key-btn"
              onClick={() => {
                sendScreenCmd({ type: "hotkey", keys: ["ctrl", "l"] });
              }}
            >
              URL
            </button>
            <button
              type="button"
              className="laptop-key-btn"
              onClick={() => applyZoom(zoomRef.current > 1.2 ? 1 : 1.8)}
            >
              {zoom > 1.2 ? "Fit" : "Close-up"}
            </button>
            <button
              type="button"
              className={`laptop-key-btn ${dragMode ? "armed" : ""}`}
              onClick={() => setDragMode((v) => !v)}
            >
              Drag
            </button>
            <button type="button" className="laptop-key-btn" onClick={wakeLaptopScreen}>
              Wake
            </button>
          </div>
          <div className="laptop-quick-keys">
            <button
              type="button"
              className={`laptop-key-btn ${nextRightClick ? "armed" : ""}`}
              onClick={() => setNextRightClick((v) => !v)}
              title="Make next tap a right-click"
            >
              R-Click
            </button>
            <button
              type="button"
              className="laptop-key-btn"
              onClick={() => sendLaptopScroll(4)}
            >
              ↑
            </button>
            <button
              type="button"
              className="laptop-key-btn"
              onClick={() => sendLaptopScroll(-4)}
            >
              ↓
            </button>
            {QUICK_KEYS.map((item) => (
              <button
                key={item.label}
                type="button"
                className="laptop-key-btn"
                onClick={() => sendScreenCmd(item.payload)}
              >
                {item.label}
              </button>
            ))}
          </div>
        </div>
      )}

      {/* Split-screen Bottom Panel: Approvals, Emergency STOP, What Jessi Is Doing */}
      {!fullscreen ? (
        <div className="laptop-activity-pane">
          {pendingApproval && (
            <div className="laptop-approval-slot">
              <PermissionBox request={pendingApproval} onAnswer={onAnswer} />
            </div>
          )}

          {busy && (
            <div className="laptop-busy-bar">
              <div className="laptop-busy-info">
                <span className="working-now-dot" />
                <span className="laptop-busy-text">
                  {runningItem
                    ? `${assistantName}: ${runningItem.detail}`
                    : `${assistantName} is working…`}
                </span>
                <span className="laptop-busy-time">{formatTimer(elapsedSec)}</span>
              </div>
              <button type="button" className="btn btn-stop laptop-stop-btn" onClick={onStop}>
                ⏹ STOP
              </button>
            </div>
          )}

          {liveFeed.length > 0 ? (
            <div className="laptop-steps-list">
              {liveFeed.map((item) => (
                <div key={item.id} className={`laptop-step-item ${item.status}`}>
                  <span className="laptop-step-icon">
                    {STEP_STATUS_ICON[item.status] || "•"}
                  </span>
                  <div className="laptop-step-body">
                    <div className="laptop-step-detail">{item.detail}</div>
                    {item.output && <div className="laptop-step-output">{item.output}</div>}
                  </div>
                </div>
              ))}
            </div>
          ) : (
            <div className="laptop-idle-note">
              {latestReply?.text ? (
                <div className="laptop-last-reply">
                  <strong>{assistantName}:</strong> {latestReply.text}
                </div>
              ) : (
                <span>
                  Neeche prompt bhejo — {assistantName} jo bhi karegi yahan live screen aur steps me dikhega.
                </span>
              )}
            </div>
          )}
        </div>
      ) : (
        /* Floating Prompt & STOP bar in Fullscreen mode */
        <div className="laptop-fs-footer">
          {pendingApproval && (
            <div className="laptop-approval-slot">
              <PermissionBox request={pendingApproval} onAnswer={onAnswer} />
            </div>
          )}
          <form className="laptop-fs-prompt-bar" onSubmit={handleFullscreenPromptSubmit}>
            <input
              type="text"
              className="laptop-remote-input"
              placeholder={busy ? `${assistantName} is working…` : `Ask ${assistantName} to do something on laptop…`}
              value={fsPrompt}
              onChange={(e) => setFsPrompt(e.target.value)}
              disabled={busy}
            />
            {busy ? (
              <button type="button" className="btn btn-stop laptop-stop-btn" onClick={onStop}>
                ⏹ STOP
              </button>
            ) : (
              <button type="submit" className="laptop-fs-send-btn" disabled={!fsPrompt.trim()}>
                Send
              </button>
            )}
          </form>
        </div>
      )}
    </section>
  );
}
