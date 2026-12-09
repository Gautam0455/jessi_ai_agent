import { useEffect, useRef, useState } from "react";
import LauncherOrb from "./live/LauncherOrb";
import LiveExplorer from "./live/LiveExplorer";
import PermissionBox from "./live/PermissionBox";
import ScreenView from "./live/ScreenView";
import { useLiveWork } from "./live/useLiveWork";

const BROWSER_LANG = { en: "en-IN", hi: "hi-IN", gu: "gu-IN" };
const SPEECH_SILENCE_MS = 2500;
const MODE_PARAM = new URLSearchParams(window.location.search).get("mode");
const isMini = MODE_PARAM === "mini";
const isLauncher = MODE_PARAM === "launcher";
const FEMALE_VOICE_HINTS = [
  "neerja",
  "swara",
  "dhwani",
  "heera",
  "zira",
  "samantha",
  "victoria",
  "karen",
  "veena",
  "lekha",
  "kalpana",
  "female",
];

function detectLang(text, fallback = "en") {
  if (/[\u0900-\u097F]/.test(text)) return "hi";
  if (/[\u0A80-\u0AFF]/.test(text)) return "gu";
  return fallback || "en";
}

function cleanForSpeech(text) {
  return text
    .replace(/```[\s\S]*?```/g, " code snippet ")
    .replace(/[*_`#>]/g, "")
    .replace(/\s+/g, " ")
    .trim();
}

function pickFemaleVoice(voices, targetLang) {
  const prefix = targetLang.split("-")[0].toLowerCase();
  const sameLang = voices.filter((v) => v.lang.toLowerCase().startsWith(prefix));
  const pool = sameLang.length > 0 ? sameLang : voices;
  return (
    pool.find((v) => FEMALE_VOICE_HINTS.some((h) => v.name.toLowerCase().includes(h))) ||
    pool[0] ||
    null
  );
}

const ACTIVITY_ICONS = {
  running: "⏳",
  done: "✅",
  blocked: "⛔",
  denied: "🚫",
  error: "❌",
};

function ActivityList({ items }) {
  if (!items || items.length === 0) return null;
  return (
    <div className="activity-list">
      {items.map((item) => (
        <div key={item.id} className={`activity-item ${item.status}`}>
          <span className="activity-icon">{ACTIVITY_ICONS[item.status] || "•"}</span>
          <div className="activity-body">
            <div className="activity-detail">{item.detail}</div>
            {item.output && <div className="activity-output">{item.output}</div>}
          </div>
        </div>
      ))}
    </div>
  );
}

export default function App() {
  if (isLauncher) {
    return <LauncherOrb />;
  }
  return <JessiMain />;
}

function JessiMain() {
  const [assistantName, setAssistantName] = useState("Jessi");
  const [messages, setMessages] = useState([]);
  const [activities, setActivities] = useState([]);
  const [workActivities, setWorkActivities] = useState([]);
  const [locationInfo, setLocationInfo] = useState(null);
  const [view, setView] = useState("chat");
  const [text, setText] = useState("");
  const [request, setRequest] = useState(null);
  const [online, setOnline] = useState(false);
  const [busy, setBusy] = useState(false);
  const [recording, setRecording] = useState(false);
  const [transcribing, setTranscribing] = useState(false);
  const [voiceReply, setVoiceReply] = useState(true);
  const { live, handleLiveEvent, clearPendingApproval, clearToast, resetLive } = useLiveWork();

  const ws = useRef(null);
  const mediaRecorder = useRef(null);
  const recognitionRef = useRef(null);
  const stopSpeechRef = useRef(null);
  const silenceTimerRef = useRef(null);
  const audioRef = useRef(null);
  const audioUrlRef = useRef(null);
  const chunks = useRef([]);
  const lastLang = useRef("en");
  const voiceReplyRef = useRef(true);
  const speakNextReplyRef = useRef(false);
  const assistantNameRef = useRef("Jessi");
  const activitiesRef = useRef([]);
  const buildIdRef = useRef(null);
  const startRecordingRef = useRef(null);
  const escTimerRef = useRef(null);
  const inputRef = useRef(null);
  const endRef = useRef(null);

  useEffect(() => {
    voiceReplyRef.current = voiceReply;
  }, [voiceReply]);

  useEffect(() => {
    assistantNameRef.current = assistantName;
    document.title = isMini ? `${assistantName} Side` : `${assistantName} AI`;
  }, [assistantName]);

  useEffect(() => {
    endRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages, activities, locationInfo, live, view, request, busy, transcribing]);

  const stopAudio = () => {
    if (audioRef.current) {
      audioRef.current.pause();
      audioRef.current.removeAttribute("src");
    }
    if (audioUrlRef.current) {
      URL.revokeObjectURL(audioUrlRef.current);
      audioUrlRef.current = null;
    }
    if ("speechSynthesis" in window) {
      window.speechSynthesis.cancel();
    }
  };

  const speakWithBrowser = (cleanText, lang) => {
    if (!("speechSynthesis" in window)) return;
    const targetLang = BROWSER_LANG[lang] || "en-IN";
    const utter = new SpeechSynthesisUtterance(cleanText);
    utter.lang = targetLang;
    utter.pitch = 1.08;
    const female = pickFemaleVoice(window.speechSynthesis.getVoices(), targetLang);
    if (female) utter.voice = female;
    window.speechSynthesis.speak(utter);
  };

  const speakReply = async (replyText, fallbackLang) => {
    const cleanText = cleanForSpeech(replyText || "");
    if (!cleanText) return;
    const lang = detectLang(cleanText, fallbackLang);
    stopAudio();
    try {
      const res = await fetch("/tts", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text: cleanText, lang }),
      });
      if (!res.ok) throw new Error("TTS failed");
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      audioUrlRef.current = url;
      const el = audioRef.current || new Audio();
      el.src = url;
      el.onended = () => {
        if (audioUrlRef.current === url) {
          URL.revokeObjectURL(url);
          audioUrlRef.current = null;
        }
      };
      await el.play();
    } catch {
      speakWithBrowser(cleanText, lang);
    }
  };

  useEffect(() => {
    fetch("/config")
      .then((r) => (r.ok ? r.json() : null))
      .then((data) => {
        if (data?.name) setAssistantName(data.name);
      })
      .catch(() => {});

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

    fetch("/history")
      .then((r) => (r.ok ? r.json() : { messages: [] }))
      .then((data) => {
        if (Array.isArray(data.messages) && data.messages.length > 0) {
          setMessages(
            data.messages.map((m) => ({
              who: m.role === "user" ? "You" : assistantNameRef.current,
              text: m.content,
            }))
          );
        }
      })
      .catch(() => {});

    window.__focusJessiInput = () => {
      inputRef.current?.focus();
    };
    window.__startJessiVoice = () => {
      startRecordingRef.current?.();
    };

    return () => {
      clearInterval(versionTimer);
      delete window.__focusJessiInput;
      delete window.__startJessiVoice;
    };
  }, []);

  useEffect(() => {
    let timer;
    let stopped = false;
    const connect = () => {
      const scheme = location.protocol === "https:" ? "wss" : "ws";
      const socket = new WebSocket(`${scheme}://${location.host}/ws`);
      ws.current = socket;
      socket.onopen = () => {
        setOnline(true);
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
      socket.onmessage = (e) => {
        const data = JSON.parse(e.data);
        if (data.type === "permission_request") {
          setRequest(data);
          handleLiveEvent(data);
          return;
        }
        if (
          data.type === "live_step" ||
          data.type === "live_listing" ||
          data.type === "live_cursor" ||
          data.type === "live_deleted" ||
          data.type === "ui_action" ||
          data.type === "ui_frame"
        ) {
          handleLiveEvent(data);
          if (
            !isMini &&
            (data.type === "live_step" ||
              data.type === "ui_action" ||
              data.type === "ui_frame")
          ) {
            setView("work");
          }
          return;
        }
        if (data.type === "activity") {
          setActivities((prev) => {
            const idx = prev.findIndex((item) => item.id === data.id);
            const next =
              idx >= 0
                ? prev.map((item, i) => (i === idx ? data : item))
                : [...prev, data];
            activitiesRef.current = next;
            setWorkActivities(next);
            return next;
          });
          if (!isMini) setView("work");
          return;
        }
        if (data.type === "location") {
          setLocationInfo(data);
          if (!isMini) setView("work");
          return;
        }
        if (data.type === "screenshot") {
          setMessages((m) => [...m, { who: assistantNameRef.current, image: data.url }]);
          return;
        }
        if (data.type === "wake_word") {
          startRecordingRef.current?.();
          return;
        }
        if (data.type !== "message") return;
        const turnActivities = activitiesRef.current;
        activitiesRef.current = [];
        setActivities([]);
        if (turnActivities.length > 0) {
          setWorkActivities(turnActivities);
        }
        setMessages((m) => [
          ...m,
          { who: assistantNameRef.current, text: data.text, activities: turnActivities },
        ]);
        setBusy(false);
        const shouldSpeak = voiceReplyRef.current || speakNextReplyRef.current;
        speakNextReplyRef.current = false;
        if (shouldSpeak) {
          speakReply(data.text, lastLang.current);
        }
      };
      socket.onclose = () => {
        setOnline(false);
        setBusy(false);
        setRequest(null);
        clearPendingApproval();
        activitiesRef.current = [];
        setActivities([]);
        if (!stopped) timer = setTimeout(connect, 3000);
      };
    };
    connect();
    return () => {
      stopped = true;
      clearTimeout(timer);
      if (silenceTimerRef.current) {
        clearTimeout(silenceTimerRef.current);
        silenceTimerRef.current = null;
      }
      try {
        recognitionRef.current?.abort?.();
      } catch {
        // Ignore cleanup errors
      }
      ws.current?.close();
    };
  }, [clearPendingApproval, handleLiveEvent]);

  const sendMessage = (content, fromVoice = false) => {
    const trimmed = content.trim();
    if (!trimmed || !online || busy) return;
    speakNextReplyRef.current = fromVoice;
    activitiesRef.current = [];
    setActivities([]);
    setWorkActivities([]);
    setLocationInfo(null);
    resetLive();
    ws.current.send(JSON.stringify({ text: trimmed }));
    setMessages((m) => [...m, { who: "You", text: trimmed }]);
    setBusy(true);
  };

  const openInExplorer = async (targetPath) => {
    if (!targetPath) return;
    try {
      await fetch("/open-folder", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ path: targetPath }),
      });
    } catch {
      // Ignore transient errors
    }
  };

  const openSideMode = async () => {
    try {
      await fetch("/side-mode", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ app_query: "" }),
      });
    } catch {
      // Ignore transient errors
    }
  };

  const send = () => {
    sendMessage(text, false);
    setText("");
  };

  const answer = (approved) => {
    ws.current.send(JSON.stringify({ approved }));
    setRequest(null);
    clearPendingApproval();
  };

  const stopJessi = () => {
    if (!ws.current || ws.current.readyState !== WebSocket.OPEN) return;
    ws.current.send(JSON.stringify({ type: "stop" }));
    setRequest(null);
    clearPendingApproval();
  };

  const closeOverlayPanel = () => {
    if (window.pywebview?.api?.close_panel) {
      window.pywebview.api.close_panel();
    } else {
      fetch("/overlay/close", { method: "POST" }).catch(() => {});
    }
  };

  useEffect(() => {
    const onKeyDown = (e) => {
      if (!busy) {
        if (isMini && e.key === "Escape") {
          e.preventDefault();
          closeOverlayPanel();
        }
        return;
      }
      if (e.ctrlKey && e.altKey && e.key.toLowerCase() === "j") {
        e.preventDefault();
        if (ws.current?.readyState === WebSocket.OPEN) {
          ws.current.send(JSON.stringify({ type: "stop" }));
        }
        return;
      }
      if (e.key === "Escape" && !escTimerRef.current) {
        escTimerRef.current = setTimeout(() => {
          escTimerRef.current = null;
          if (ws.current?.readyState === WebSocket.OPEN) {
            ws.current.send(JSON.stringify({ type: "stop" }));
          }
        }, 350);
      }
    };
    const onKeyUp = (e) => {
      if (e.key === "Escape" && escTimerRef.current) {
        clearTimeout(escTimerRef.current);
        escTimerRef.current = null;
      }
    };
    window.addEventListener("keydown", onKeyDown);
    window.addEventListener("keyup", onKeyUp);
    return () => {
      window.removeEventListener("keydown", onKeyDown);
      window.removeEventListener("keyup", onKeyUp);
      if (escTimerRef.current) {
        clearTimeout(escTimerRef.current);
        escTimerRef.current = null;
      }
    };
  }, [busy]);

  const startMediaRecorder = async () => {
    if (!navigator.mediaDevices?.getUserMedia) return;
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      const recorder = new MediaRecorder(stream);
      chunks.current = [];
      recorder.ondataavailable = (e) => {
        if (e.data.size > 0) chunks.current.push(e.data);
      };
      recorder.onstop = async () => {
        stream.getTracks().forEach((t) => t.stop());
        const blob = new Blob(chunks.current, { type: recorder.mimeType || "audio/webm" });
        const form = new FormData();
        form.append("file", blob, "voice.webm");
        setTranscribing(true);
        try {
          const res = await fetch("/transcribe", { method: "POST", body: form });
          if (res.ok) {
            const data = await res.json();
            if (data.language) lastLang.current = data.language;
            if (data.text) sendMessage(data.text, true);
          }
        } catch {
          // Ignore transient upload errors
        } finally {
          setTranscribing(false);
        }
      };
      mediaRecorder.current = recorder;
      recorder.start();
      setRecording(true);
    } catch {
      setRecording(false);
    }
  };

  const startRecording = async () => {
    if (recording || transcribing || busy || !online) return;
    stopAudio();

    const SpeechRecognition = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (SpeechRecognition) {
      try {
        const recognition = new SpeechRecognition();
        recognition.lang = BROWSER_LANG[lastLang.current] || "en-IN";
        recognition.interimResults = true;
        recognition.continuous = true;

        let committedText = "";
        let sessionText = "";
        let latestTranscript = "";
        let fellBack = false;
        let shouldStop = false;

        const clearSilenceTimer = () => {
          if (silenceTimerRef.current) {
            clearTimeout(silenceTimerRef.current);
            silenceTimerRef.current = null;
          }
        };

        const finalize = () => {
          clearSilenceTimer();
          recognitionRef.current = null;
          stopSpeechRef.current = null;
          setRecording(false);
          if (latestTranscript) {
            const toSend = latestTranscript;
            latestTranscript = "";
            setText("");
            sendMessage(toSend, true);
          }
        };

        const finishSpeech = () => {
          shouldStop = true;
          clearSilenceTimer();
          try {
            recognition.stop();
          } catch {
            finalize();
          }
        };

        const scheduleSilenceSubmit = () => {
          clearSilenceTimer();
          if (!latestTranscript) return;
          silenceTimerRef.current = setTimeout(() => {
            finishSpeech();
          }, SPEECH_SILENCE_MS);
        };

        stopSpeechRef.current = finishSpeech;

        recognition.onresult = (event) => {
          let combined = "";
          for (let i = 0; i < event.results.length; i++) {
            combined += event.results[i][0].transcript;
          }
          sessionText = combined.trim();
          latestTranscript = [committedText, sessionText].filter(Boolean).join(" ").trim();
          setText(latestTranscript);
          if (latestTranscript) {
            scheduleSilenceSubmit();
          }
        };

        recognition.onerror = (event) => {
          if (event.error === "network" || event.error === "service-not-allowed") {
            fellBack = true;
            shouldStop = true;
            clearSilenceTimer();
            recognitionRef.current = null;
            stopSpeechRef.current = null;
            setRecording(false);
            startMediaRecorder();
            return;
          }
          if (event.error === "not-allowed" || event.error === "audio-capture") {
            shouldStop = true;
            clearSilenceTimer();
          }
        };

        recognition.onend = () => {
          if (fellBack) return;
          if (!shouldStop) {
            if (sessionText) {
              committedText = [committedText, sessionText].filter(Boolean).join(" ").trim();
              sessionText = "";
            }
            try {
              recognition.start();
              return;
            } catch {
              // Fall through to finalize captured transcript
            }
          }
          finalize();
        };

        recognitionRef.current = recognition;
        recognition.start();
        setRecording(true);
        return;
      } catch {
        // Fall back to MediaRecorder + /transcribe below
      }
    }

    await startMediaRecorder();
  };

  const stopRecording = () => {
    if (stopSpeechRef.current) {
      stopSpeechRef.current();
      return;
    }
    if (recognitionRef.current) {
      recognitionRef.current.stop();
      return;
    }
    if (mediaRecorder.current && mediaRecorder.current.state !== "inactive") {
      mediaRecorder.current.stop();
    }
    setRecording(false);
  };

  useEffect(() => {
    startRecordingRef.current = startRecording;
  });

  const toggleMic = () => {
    if (recording) stopRecording();
    else startRecording();
  };

  const hasLiveManager = live.steps.length > 0 || Boolean(live.currentPath);
  const hasLiveScreen = live.uiActions.length > 0 || Boolean(live.uiFrame?.debug_preview);
  const explorerTargetPath = live.currentPath || locationInfo?.target || "";
  const visibleLiveActivities = hasLiveScreen
    ? activities.filter((item) => !String(item.tool || "").startsWith("ui_"))
    : activities;

  return (
    <main className={`app ${isMini ? "mini" : view === "work" ? "work-wide" : ""}`}>
      <audio ref={audioRef} hidden />
      <header className="header">
        <h2>
          {assistantName} {online ? "🟢" : "🔴"}
        </h2>
        <div className="header-controls">
          {!isMini ? (
            <>
              <div className="view-tabs">
                <button
                  type="button"
                  className={`tab-btn ${view === "chat" ? "active" : ""}`}
                  onClick={() => setView("chat")}
                >
                  💬 Chat
                </button>
                <button
                  type="button"
                  className={`tab-btn ${view === "work" ? "active" : ""}`}
                  onClick={() => setView("work")}
                >
                  📍 Live Work{(activities.length > 0 || locationInfo || hasLiveManager || hasLiveScreen) ? " •" : ""}
                </button>
              </div>
              <button
                type="button"
                className="tab-btn side-pop-btn"
                onClick={openSideMode}
                title="Open compact side command screen next to your apps"
              >
                📌 Side
              </button>
            </>
          ) : (
            <>
              <button
                type="button"
                className="tab-btn side-pop-btn"
                onClick={() => {
                  if (window.pywebview?.api?.open_full_view) {
                    window.pywebview.api.open_full_view();
                  } else {
                    window.open("/", "_blank");
                  }
                }}
                title="Open full view"
              >
                ↗ Full
              </button>
              <button
                type="button"
                className="tab-btn side-pop-btn"
                onClick={closeOverlayPanel}
                title="Hide panel (Esc or Ctrl+Alt+J)"
              >
                ✕
              </button>
            </>
          )}
          {busy && (
            <button
              type="button"
              className="btn btn-stop btn-stop-header"
              onClick={stopJessi}
              title="Stop Jessi immediately (Esc hold or Ctrl+Alt+J)"
            >
              ⏹ Stop Jessi
            </button>
          )}
          <label className="voice-toggle">
            <input
              type="checkbox"
              checked={voiceReply}
              onChange={(e) => {
                const checked = e.target.checked;
                setVoiceReply(checked);
                if (!checked) stopAudio();
              }}
            />
            🔊
          </label>
        </div>
      </header>

      {isMini && hasLiveScreen ? (
        <ScreenView
          uiFrame={live.uiFrame}
          uiActions={live.uiActions}
          busy={busy}
          assistantName={assistantName}
          isMini={true}
          pendingApproval={live.pendingApproval || request}
          onAnswer={answer}
        />
      ) : isMini && hasLiveManager ? (
        <LiveExplorer
          live={live}
          busy={busy}
          assistantName={assistantName}
          isMini={true}
          onAnswer={answer}
          onDismissToast={clearToast}
        />
      ) : (
        isMini &&
        locationInfo && (
          <div className="mini-location-bar">
            <span>📂 {locationInfo.target}</span>
            <button
              type="button"
              className="mini-open-btn"
              onClick={() => openInExplorer(locationInfo.target)}
            >
              Open
            </button>
          </div>
        )
      )}

      {view === "work" ? (
        <section className="messages work-panel">
          <div className="work-topbar">
            <button type="button" className="btn btn-back" onClick={() => setView("chat")}>
              ← Back to Chat
            </button>
            {explorerTargetPath && (
              <button
                type="button"
                className="btn btn-explorer"
                onClick={() => openInExplorer(explorerTargetPath)}
              >
                📂 Open in Windows Explorer
              </button>
            )}
          </div>

          {hasLiveScreen && (
            <ScreenView
              uiFrame={live.uiFrame}
              uiActions={live.uiActions}
              busy={busy}
              assistantName={assistantName}
              isMini={false}
              pendingApproval={hasLiveManager ? null : (live.pendingApproval || request)}
              onAnswer={answer}
            />
          )}

          {hasLiveManager ? (
            <LiveExplorer
              live={live}
              busy={busy}
              assistantName={assistantName}
              isMini={false}
              onAnswer={answer}
              onDismissToast={clearToast}
            />
          ) : !hasLiveScreen ? (
            <>
              {locationInfo && (
                <div className="explorer-card">
                  <div className="explorer-head">
                    <span className="explorer-label">Where {assistantName} is working</span>
                    <code className="explorer-target">{locationInfo.target}</code>
                  </div>
                  <div className="explorer-folder">Folder view: {locationInfo.folder}</div>
                  <div className="explorer-entries">
                    {locationInfo.entries.length === 0 ? (
                      <p className="status-note">Empty folder</p>
                    ) : (
                      locationInfo.entries.map((entry) => (
                        <div
                          key={entry.name}
                          className={`explorer-entry ${entry.highlight ? "highlight" : ""}`}
                        >
                          <span>{entry.is_dir ? "📁" : "📄"}</span>
                          <span className="explorer-name">{entry.name}</span>
                          {entry.highlight && <span className="explorer-badge">ACTIVE</span>}
                        </div>
                      ))
                    )}
                  </div>
                </div>
              )}

              {workActivities.length > 0 ? (
                <div className="msg jessi activity-live work-steps-card">
                  <div className="msg-who">
                    {assistantName} • {busy ? "Working live..." : "Completed Steps"}
                  </div>
                  <ActivityList items={workActivities} />
                </div>
              ) : (
                <p className="status-note">
                  No active folder/command work yet. Send a command to see {assistantName} work live here.
                </p>
              )}

              <PermissionBox request={request} onAnswer={answer} />
            </>
          ) : null}

          {!busy && messages.length > 0 && messages[messages.length - 1].who !== "You" && (
            <div className="msg jessi">
              <div className="msg-who">{assistantName}</div>
              {messages[messages.length - 1].text && <div>{messages[messages.length - 1].text}</div>}
              {messages[messages.length - 1].image && (
                <img src={messages[messages.length - 1].image} alt="Laptop screenshot" />
              )}
            </div>
          )}

          {recording && <p className="status-note">Listening... (tap ⏹ to send now)</p>}
          {transcribing && <p className="status-note">Transcribing...</p>}
          {busy && !request && <p className="status-note">Working...</p>}
          <div ref={endRef} />
        </section>
      ) : (
      <section className="messages">
        {messages.map((m, i) => (
          <div key={i} className={`msg ${m.who === "You" ? "you" : "jessi"}`}>
            <div className="msg-who">{m.who === "You" ? "You" : assistantName}</div>
            <ActivityList items={m.activities} />
            {m.text && <div>{m.text}</div>}
            {m.image && <img src={m.image} alt="Laptop screenshot" />}
          </div>
        ))}

        {visibleLiveActivities.length > 0 && (
          <div className="msg jessi activity-live">
            <div className="msg-who">{assistantName} • Working</div>
            <ActivityList items={visibleLiveActivities} />
          </div>
        )}

        {(!isMini || (!hasLiveManager && !hasLiveScreen)) && (
          <PermissionBox request={request} onAnswer={answer} />
        )}

        {recording && <p className="status-note">Listening... (tap ⏹ to send now)</p>}
        {transcribing && <p className="status-note">Transcribing...</p>}
        {busy && !request && <p className="status-note">Thinking...</p>}
        <div ref={endRef} />
      </section>
      )}

      <div className="composer">
        <button
          type="button"
          className={`btn btn-mic ${recording ? "recording" : ""}`}
          onClick={toggleMic}
          disabled={!online || busy || transcribing}
          title={recording ? "Stop recording" : "Speak"}
        >
          {recording ? "⏹" : "🎤"}
        </button>
        <input
          ref={inputRef}
          value={text}
          onChange={(e) => setText(e.target.value)}
          onKeyDown={(e) => e.key === "Enter" && send()}
          placeholder="Type a message..."
        />
        <button
          type="button"
          className="btn btn-send"
          onClick={send}
          disabled={!online || busy || transcribing}
        >
          Send
        </button>
      </div>
    </main>
  );
}
