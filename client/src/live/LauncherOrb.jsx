import { useEffect, useRef, useState } from "react";

const STATUS_TITLES = {
  idle: "Jessi ready — click to open",
  working: "Jessi working...",
  approval: "Jessi needs your approval",
  error: "Jessi hit an error",
  offline: "Jessi offline — click to start",
};

export default function LauncherOrb() {
  const [status, setStatus] = useState("idle");
  const buildIdRef = useRef(null);
  const dragRef = useRef({ active: false, startY: 0, moved: false });

  useEffect(() => {
    document.title = "Jessi Launcher";

    const checkVersion = () => {
      fetch("/version")
        .then((r) => (r.ok ? r.json() : null))
        .then((data) => {
          if (data?.build && buildIdRef.current && data.build !== buildIdRef.current) {
            window.location.reload();
          } else if (data?.build) {
            buildIdRef.current = data.build;
          }
        })
        .catch(() => {});
    };

    checkVersion();
    const versionTimer = setInterval(checkVersion, 15000);

    let wsTimer;
    let socket;
    let stopped = false;

    const connect = () => {
      const scheme = location.protocol === "https:" ? "wss" : "ws";
      socket = new WebSocket(`${scheme}://${location.host}/ws?role=launcher`);
      socket.onopen = () => {
        setStatus("idle");
        checkVersion();
      };
      socket.onmessage = (e) => {
        try {
          const data = JSON.parse(e.data);
          if (data.type === "overlay_status" && data.status) {
            setStatus(data.status);
          }
        } catch {
          // Ignore malformed event
        }
      };
      socket.onclose = () => {
        setStatus("offline");
        if (!stopped) wsTimer = setTimeout(connect, 2500);
      };
    };

    connect();

    const onMouseMove = (e) => {
      if (!dragRef.current.active) return;
      const dy = e.screenY - dragRef.current.startY;
      if (Math.abs(dy) > 3) {
        dragRef.current.moved = true;
        dragRef.current.startY = e.screenY;
        window.pywebview?.api?.drag_launcher?.(dy);
      }
    };
    const onMouseUp = () => {
      dragRef.current.active = false;
    };

    window.addEventListener("mousemove", onMouseMove);
    window.addEventListener("mouseup", onMouseUp);

    return () => {
      stopped = true;
      clearInterval(versionTimer);
      clearTimeout(wsTimer);
      window.removeEventListener("mousemove", onMouseMove);
      window.removeEventListener("mouseup", onMouseUp);
      socket?.close();
    };
  }, []);

  const handleMouseDown = (e) => {
    if (e.button === 0) {
      dragRef.current = { active: true, startY: e.screenY, moved: false };
    }
  };

  const handleClick = () => {
    if (dragRef.current.moved) return;
    if (window.pywebview?.api?.toggle_panel) {
      window.pywebview.api.toggle_panel();
    } else {
      fetch("/overlay/toggle", { method: "POST" }).catch(() => {});
    }
  };

  const handleContextMenu = (e) => {
    e.preventDefault();
    window.pywebview?.api?.open_launcher_menu?.(e.screenX, e.screenY);
  };

  return (
    <div className="launcher-root">
      <button
        type="button"
        className={`launcher-orb ${status}`}
        title={STATUS_TITLES[status] || STATUS_TITLES.idle}
        onMouseDown={handleMouseDown}
        onClick={handleClick}
        onContextMenu={handleContextMenu}
      >
        <span className="launcher-letter">J</span>
        <span className={`launcher-dot ${status}`} />
      </button>
    </div>
  );
}
