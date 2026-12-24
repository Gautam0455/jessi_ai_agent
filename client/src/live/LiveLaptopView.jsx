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
  return window.innerWidth <= 820 ? 2.2 : 1;
}

const QUICK_KEYS = [
  { label: "Esc", payload: { type: "key", key: "esc" } },
  { label: "Enter", payload: { type: "key", key: "enter" } },
  { label: "Tab", payload: { type: "key", key: "tab" } },
  { label: "⌫", payload: { type: "key", key: "backspace" } },
  { label: "Alt+Tab", payload: { type: "hotkey", keys: ["alt", "tab"] } },
  { label: "Win", payload: { type: "key", key: "win" } },
  { label: "Copy", payload: { type: "hotkey", keys: ["ctrl", "c"] } },
  { label: "Paste", payload: { type: "hotkey", keys: ["ctrl", "v"] } },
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
}) {
  const [streamStatus, setStreamStatus] = useState("connecting"); // connecting | live | paused | offline | error
  const [streamError, setStreamError] = useState("");
  const [monitors, setMonitors] = useState([]);
  const [monitorId, setMonitorId] = useState(1);
  const [qualityKey, setQualityKey] = useState(defaultQualityKey);
  const [paused, setPaused] = useState(false);
  const [controlEnabled, setControlEnabled] = useState(true);
  const [mode, setMode] = useState("watch"); // watch | control
  const [nextRightClick, setNextRightClick] = useState(false);
  const [showRemoteKeyboard, setShowRemoteKeyboard] = useState(false);
  const [remoteText, setRemoteText] = useState("");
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

  const wsRef = useRef(null);
  const imgRef = useRef(null);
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
    sock.send(JSON.stringify(payload));
    return true;
  }, []);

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
              if (msg.paused != null) {
                setPaused(Boolean(msg.paused));
                setStreamStatus(msg.paused ? "paused" : "live");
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
    return { nx: Math.max(0, Math.min(1, nx)), ny: Math.max(0, Math.min(1, ny)) };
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
    const zoomed = zoomRef.current > 1.01;
    if (e.touches.length === 2 && (mode !== "control" || zoomed)) {
      handleZoomTouchStart(e);
      return;
    }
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
      touchStartRef.current = { fingers: 1, x: t.clientX, y: t.clientY, pt, moved: false };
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
    if (handleZoomTouchMove(e)) return;
    if (mode !== "control" || !controlEnabled || !touchStartRef.current) return;

    if (e.touches.length === 2 && touchStartRef.current.fingers === 2) {
      e.preventDefault();
      const midY = (e.touches[0].clientY + e.touches[1].clientY) / 2;
      const midX = (e.touches[0].clientX + e.touches[1].clientX) / 2;
      const deltaY = midY - touchStartRef.current.lastY;
      if (Math.abs(deltaY) >= 24) {
        const pt = getNormalizedCoords(midX, midY);
        sendScreenCmd({
          type: "scroll",
          nx: pt?.nx,
          ny: pt?.ny,
          dx: 0,
          dy: deltaY > 0 ? 3 : -3,
        });
        touchStartRef.current.lastY = midY;
      }
      return;
    }

    if (e.touches.length === 1 && touchStartRef.current.fingers === 1) {
      const t = e.touches[0];
      const dist = Math.hypot(t.clientX - touchStartRef.current.x, t.clientY - touchStartRef.current.y);
      if (dist > 14) {
        touchStartRef.current.moved = true;
        clearTimeout(longPressTimerRef.current);
      }
    }
  };

  const handleTouchEnd = (e) => {
    handleZoomTouchEnd();
    if (mode !== "control" || !controlEnabled) return;
    clearTimeout(longPressTimerRef.current);
    const start = touchStartRef.current;
    touchStartRef.current = null;
    if (!start || start.fingers !== 1 || start.moved || longPressTriggeredRef.current) return;
    e.preventDefault();

    const pt = start.pt;
    if (!pt) return;

    if (nextRightClick) {
      setNextRightClick(false);
      sendScreenCmd({ type: "click", nx: pt.nx, ny: pt.ny, button: "right", double: false });
      showTapRipple(pt.nx, pt.ny, "right");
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

  const clampZoom = (value) => Math.max(1, Math.min(3.5, value));

  const applyZoom = (nextZoom, nextPan = panStateRef.current) => {
    const z = clampZoom(nextZoom);
    const panNext = z <= 1.01 ? { x: 0, y: 0 } : nextPan;
    zoomRef.current = z;
    panStateRef.current = panNext;
    setZoom(z);
    setPan(panNext);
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

  const handleSendRemoteText = (pressEnter = false) => {
    if (!remoteText && !pressEnter) return;
    sendScreenCmd({ type: "type", text: remoteText, press_enter: pressEnter });
    setRemoteText("");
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
              onClick={() => setMode("control")}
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
      <div className={`laptop-stage-wrap ${mode === "control" ? "control-active" : ""}`}>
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
              onTouchStart={handleTouchStart}
              onTouchMove={handleTouchMove}
              onTouchEnd={handleTouchEnd}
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
            {mode === "control" && (
              <div className="laptop-control-hint">
                {nextRightClick
                  ? "Next tap = Right Click"
                  : "Tap: Click · 2×Tap: Double · Hold: Right Click · 2-finger: Scroll"}
              </div>
            )}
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
      </div>

      {/* Direct Remote Control Bar (only in Control mode) */}
      {mode === "control" && controlEnabled && (
        <div className="laptop-control-bar">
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
              onClick={() => sendScreenCmd({ type: "scroll", dx: 0, dy: 4 })}
            >
              ↑
            </button>
            <button
              type="button"
              className="laptop-key-btn"
              onClick={() => sendScreenCmd({ type: "scroll", dx: 0, dy: -4 })}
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
            <button
              type="button"
              className={`laptop-key-btn ${showRemoteKeyboard ? "armed" : ""}`}
              onClick={() => setShowRemoteKeyboard((v) => !v)}
            >
              ⌨ Type
            </button>
          </div>

          {showRemoteKeyboard && (
            <div className="laptop-remote-type-row">
              <input
                type="text"
                className="laptop-remote-input"
                placeholder="Type directly into focused laptop app…"
                value={remoteText}
                onChange={(e) => setRemoteText(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter") {
                    e.preventDefault();
                    handleSendRemoteText(true);
                  }
                }}
              />
              <button
                type="button"
                className="laptop-key-btn"
                onClick={() => handleSendRemoteText(false)}
              >
                Type
              </button>
              <button
                type="button"
                className="laptop-key-btn armed"
                onClick={() => handleSendRemoteText(true)}
              >
                ↵ Enter
              </button>
            </div>
          )}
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
