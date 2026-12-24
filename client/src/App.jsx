import { useCallback, useEffect, useRef, useState } from "react";
import LauncherOrb from "./live/LauncherOrb";
import LiveExplorer from "./live/LiveExplorer";
import LiveLaptopView from "./live/LiveLaptopView";
import PermissionBox from "./live/PermissionBox";
import PinLockScreen from "./live/PinLockScreen";
import ScreenView from "./live/ScreenView";
import { useLiveWork } from "./live/useLiveWork";

const BROWSER_LANG = { en: "en-IN", hi: "hi-IN", gu: "gu-IN" };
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

function mobilePreviewSrc(tick) {
  const dpr = Math.min(Math.max(window.devicePixelRatio || 2, 2), 3);
  const maxWidth = Math.min(1600, Math.max(1080, Math.round((window.innerWidth || 390) * dpr)));
  return `/screen/frame?max_width=${maxWidth}&quality=82&t=${tick}`;
}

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

function formatStepArgs(tool, args) {
  const a = args && typeof args === "object" ? args : {};
  if (tool === "ui_list_windows") return "List visible windows";
  if (tool === "ui_get_tree") return `Inspect UI tree (${a.window || "active window"})`;
  if (tool === "ui_find") {
    const q = a.name || a.automation_id || a.control_type || "control";
    return `Find "${q}"${a.window ? ` in "${a.window}"` : ""}`;
  }
  if (tool === "ui_read_text") return `Read text from ${a.element || a.window || "active window"}`;
  if (tool === "ui_screenshot_describe") return `Vision fallback (${a.window || "screen"})`;
  if (tool === "ui_open_app") return `Open app "${a.name || ""}"`;
  if (tool === "ui_focus_window") return `Focus window "${a.title_part || ""}"`;
  if (tool === "ui_click") {
    const rawTarget = a.target && typeof a.target === "object"
      ? (a.target.name || a.target.automation_id || `${a.target.x},${a.target.y}`)
      : a.target;
    const target = rawTarget || a.name || a.text || a.element_id || (a.x != null && a.y != null ? `(${a.x}, ${a.y})` : "element");
    const win = a.window || a.window_query;
    const dbl = a.double === true || a.double === "true" ? " (double)" : "";
    return `Click "${target}"${win ? ` in "${win}"` : ""}${dbl}`;
  }
  if (tool === "ui_type") return `Type "${a.text || ""}"${a.press_enter === "true" || a.press_enter === true ? " + Enter" : ""}`;
  if (tool === "ui_hotkey") {
    const keys = Array.isArray(a.keys) ? a.keys.join("+") : String(a.keys || "");
    return `Hotkey ${keys}`;
  }
  if (tool === "ui_press") return `Press key "${a.key || ""}"`;
  if (tool === "ui_scroll") return `Scroll ${a.amount ?? a.direction ?? ""}${a.at ? ` at ${a.at}` : ""}`;
  if (tool === "ui_drag") return `Drag ${a.from || ""} -> ${a.to || ""}`;
  if (tool === "ui_select_text") return a.all ? "Select all text" : `Select text ${a.start || ""} -> ${a.end || ""}`;
  if (tool === "ui_wait_for") return `Wait for "${a.condition || ""}"`;
  if (tool === "ui_wait") return `Wait ${a.ms || 500}ms`;
  if (tool === "run_shell") return `Command: ${a.command || ""}`;
  if (tool === "run_python") return "Run Python script";
  if (tool === "open_app") return `Open app "${a.name_or_path || ""}"`;
  if (tool === "ask_user") return `Ask you: "${a.question || ""}"`;
  if (tool === "speak_to_call") return `Speak into call: "${a.text || ""}"`;
  if (tool === "list_windows") return "List open windows";
  const pairs = Object.entries(a)
    .filter(([, v]) => v !== undefined && v !== null && v !== "")
    .map(([k, v]) => `${k}: ${typeof v === "string" ? v : JSON.stringify(v)}`);
  return pairs.join(", ");
}

function getStepBadge(tool) {
  const name = String(tool || "");
  if (name.startsWith("ui_")) return { label: "UI", kind: "ui" };
  if (name === "run_shell" || name === "run_python") return { label: "Background shell", kind: "shell" };
  return null;
}

function formatTimeHMS(dateObj) {
  const d = dateObj instanceof Date ? dateObj : new Date(dateObj);
  if (Number.isNaN(d.getTime())) return "";
  return d.toLocaleTimeString("en-GB", { hour12: false });
}

function formatTimeHM(dateObj) {
  const d = dateObj instanceof Date ? dateObj : new Date(dateObj);
  if (Number.isNaN(d.getTime())) return "";
  return d.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit", hour12: false });
}

function localDateKey(dateObj = new Date()) {
  const d = dateObj instanceof Date ? dateObj : new Date(dateObj);
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, "0");
  const day = String(d.getDate()).padStart(2, "0");
  return `${y}-${m}-${day}`;
}

function parseServerTs(ts) {
  if (!ts) return new Date();
  const iso = String(ts).includes("T") ? String(ts) : String(ts).replace(" ", "T");
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? new Date() : d;
}

function formatDayLabel(dateKey) {
  const todayKey = localDateKey(new Date());
  const yest = new Date();
  yest.setDate(yest.getDate() - 1);
  const yestKey = localDateKey(yest);
  if (dateKey === todayKey) return "Today";
  if (dateKey === yestKey) return "Yesterday";
  const d = new Date(`${dateKey}T12:00:00`);
  if (Number.isNaN(d.getTime())) return dateKey;
  return d.toLocaleDateString("en-GB", { weekday: "short", day: "numeric", month: "short" });
}

function formatFullDateLabel(dateKey) {
  const d = new Date(`${dateKey}T12:00:00`);
  if (Number.isNaN(d.getTime())) return dateKey;
  return d.toLocaleDateString("en-GB", {
    weekday: "long",
    day: "numeric",
    month: "long",
    year: "numeric",
  });
}

function formatElapsedMMSS(seconds) {
  const s = Math.max(0, Math.floor(seconds || 0));
  const mm = String(Math.floor(s / 60)).padStart(2, "0");
  const ss = String(s % 60).padStart(2, "0");
  return `${mm}:${ss}`;
}

function StepList({ steps }) {
  if (!steps || steps.length === 0) return null;
  return (
    <div className="step-timeline live-steps-card">
      <div className="completed-steps-title">Completed steps</div>
      <div className="live-step-list">
        {steps.map((s) => {
          const badge = getStepBadge(s.tool);
          return (
            <div key={s.id} className={`live-step-row ${s.status}`}>
              <span className="live-step-status" aria-label={s.status}>
                {s.status === "running" ? (
                  <span className="live-step-dot-running" />
                ) : s.status === "done" ? (
                  <span className="live-step-tick">✓</span>
                ) : (
                  <span className="live-step-err-icon">✕</span>
                )}
              </span>
              <div className="live-step-body">
                <div className="live-step-head">
                  <div className="live-step-head-left">
                    <span className="live-step-tool">{s.tool}</span>
                    {badge && (
                      <span className={`step-origin-badge ${badge.kind}`}>{badge.label}</span>
                    )}
                    {s.argsDesc && <span className="live-step-args">{s.argsDesc}</span>}
                  </div>
                  {s.timeStr && <span className="live-step-time">{s.timeStr}</span>}
                </div>
                <div className={`live-step-result ${s.status === "error" ? "error" : ""}`}>
                  {s.status === "running" ? "Running..." : s.result || "Done"}
                </div>
              </div>
            </div>
          );
        })}
      </div>
    </div>
  );
}

function ThinkingBox({ label = "Thinking…" }) {
  return (
    <div className="thinking-box" role="status" aria-live="polite">
      <span className="thinking-spinner" />
      <span className="thinking-text">{label}</span>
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
  const [steps, setSteps] = useState([]);
  const [historySteps, setHistorySteps] = useState([]);
  const [historySearch, setHistorySearch] = useState("");
  const [historyFilter, setHistoryFilter] = useState("all");
  const [todayKey] = useState(() => localDateKey(new Date()));
  const [selectedDay, setSelectedDay] = useState(() => localDateKey(new Date()));
  const [elapsedSec, setElapsedSec] = useState(0);
  const [locationInfo, setLocationInfo] = useState(null);
  const [view, setView] = useState("chat");
  const [text, setText] = useState("");
  const [request, setRequest] = useState(null);
  const [pendingQuestion, setPendingQuestion] = useState(null);
  const [online, setOnline] = useState(false);
  const [busy, setBusy] = useState(false);
  const [recording, setRecording] = useState(false);
  const [transcribing, setTranscribing] = useState(false);
  const [speaking, setSpeaking] = useState(false);
  const [voiceMode, setVoiceMode] = useState(false);
  const [voiceTranscript, setVoiceTranscript] = useState("");
  const [voiceNotice, setVoiceNotice] = useState("");
  const [voiceReply, setVoiceReply] = useState(true);
  const [authState, setAuthState] = useState({
    checked: false,
    pinEnabled: false,
    authenticated: true,
    isLocal: true,
  });
  const { live, handleLiveEvent, clearPendingApproval, clearToast, resetLive } = useLiveWork();

  const ws = useRef(null);
  const mediaRecorder = useRef(null);
  const recognitionRef = useRef(null);
  const stopSpeechRef = useRef(null);
  const voiceDraftRef = useRef(false);
  const audioRef = useRef(null);
  const audioUrlRef = useRef(null);
  const chunks = useRef([]);
  const lastLang = useRef("en");
  const voiceReplyRef = useRef(true);
  const prevVoiceReplyRef = useRef(true);
  const voiceModeRef = useRef(false);
  const pendingQuestionRef = useRef(null);
  const busyRef = useRef(false);
  const onlineRef = useRef(false);
  const recordingRef = useRef(false);
  const transcribingRef = useRef(false);
  const speakingRef = useRef(false);
  const ttsTokenRef = useRef(0);
  const ttsDoneRef = useRef(null);
  const silenceTimerRef = useRef(null);
  const voiceRestartTimerRef = useRef(null);
  const autoListenCleanupRef = useRef(null);
  const autoListenSessionRef = useRef(0);
  const startAutoListenRef = useRef(null);
  const sendMessageRef = useRef(null);
  const stopVoiceModeRef = useRef(null);
  const speakNextReplyRef = useRef(false);
  const initiatedTurnRef = useRef(false);
  const hasConnectedOnceRef = useRef(false);
  const assistantNameRef = useRef("Jessi");
  const activitiesRef = useRef([]);
  const buildIdRef = useRef(null);
  const startRecordingRef = useRef(null);
  const escTimerRef = useRef(null);
  const inputRef = useRef(null);
  const endRef = useRef(null);
  const viewRef = useRef("chat");
  const isLocalRef = useRef(true);
  const showLiveSurfaceRef = useRef(() => {});
  const [isNarrow, setIsNarrow] = useState(() => window.innerWidth <= 820);
  const [sidebarOpen, setSidebarOpen] = useState(() => window.innerWidth > 820);
  const isNarrowRef = useRef(window.innerWidth <= 820);
  const [previewTick, setPreviewTick] = useState(0);
  const [previewFailed, setPreviewFailed] = useState(false);
  const previewLoadingRef = useRef(false);

  useEffect(() => {
    viewRef.current = view;
  }, [view]);

  useEffect(() => {
    isLocalRef.current = authState.isLocal;
  }, [authState.isLocal]);

  useEffect(() => {
    const onResize = () => {
      const narrow = window.innerWidth <= 820;
      if (narrow === isNarrowRef.current) return;
      isNarrowRef.current = narrow;
      setIsNarrow(narrow);
      setSidebarOpen(!narrow);
    };
    window.addEventListener("resize", onResize);
    return () => window.removeEventListener("resize", onResize);
  }, []);

  useEffect(() => {
    if (!sidebarOpen) return undefined;
    const onKey = (e) => {
      if (e.key === "Escape") setSidebarOpen(false);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [sidebarOpen]);

  const wantsLaptopSurface = !isMini && (!authState.isLocal || isNarrow);

  showLiveSurfaceRef.current = () => {
    if (isMini) return;
    if (viewRef.current === "laptop") return;
    const mobile = !isLocalRef.current || window.innerWidth <= 820;
    setView(mobile ? "laptop" : "work");
  };

  useEffect(() => {
    if (!wantsLaptopSurface || view === "laptop" || !authState.authenticated) return undefined;
    setPreviewFailed(false);
    previewLoadingRef.current = true;
    setPreviewTick(Date.now());
    const timer = setInterval(() => {
      if (previewLoadingRef.current) return;
      previewLoadingRef.current = true;
      setPreviewTick(Date.now());
    }, 2000);
    return () => clearInterval(timer);
  }, [wantsLaptopSurface, view, authState.authenticated]);

  useEffect(() => {
    voiceReplyRef.current = voiceReply;
  }, [voiceReply]);

  useEffect(() => {
    voiceModeRef.current = voiceMode;
  }, [voiceMode]);

  useEffect(() => {
    pendingQuestionRef.current = pendingQuestion;
  }, [pendingQuestion]);

  useEffect(() => {
    busyRef.current = busy;
  }, [busy]);

  useEffect(() => {
    onlineRef.current = online;
  }, [online]);

  useEffect(() => {
    recordingRef.current = recording;
  }, [recording]);

  useEffect(() => {
    transcribingRef.current = transcribing;
  }, [transcribing]);

  useEffect(() => {
    speakingRef.current = speaking;
  }, [speaking]);

  useEffect(() => {
    assistantNameRef.current = assistantName;
    document.title = isMini ? `${assistantName} Side` : `${assistantName} AI`;
  }, [assistantName]);

  useEffect(() => {
    endRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages, activities, steps, locationInfo, live, view, request, pendingQuestion, busy, transcribing, voiceNotice]);

  const clearSilenceTimer = () => {
    if (silenceTimerRef.current) {
      clearTimeout(silenceTimerRef.current);
      silenceTimerRef.current = null;
    }
  };

  const clearVoiceRestartTimer = () => {
    if (voiceRestartTimerRef.current) {
      clearTimeout(voiceRestartTimerRef.current);
      voiceRestartTimerRef.current = null;
    }
  };

  const cancelAutoListen = () => {
    autoListenSessionRef.current += 1;
    clearSilenceTimer();
    clearVoiceRestartTimer();
    const cleanup = autoListenCleanupRef.current;
    autoListenCleanupRef.current = null;
    if (cleanup) {
      try {
        cleanup();
      } catch {
        // Ignore cleanup errors
      }
    }
    recordingRef.current = false;
    setRecording(false);
    setVoiceTranscript("");
  };

  const scheduleAutoListen = (delayMs = 400) => {
    clearVoiceRestartTimer();
    const waitingAnswer = Boolean(pendingQuestionRef.current);
    if (!voiceModeRef.current && !waitingAnswer) return;
    voiceRestartTimerRef.current = setTimeout(() => {
      voiceRestartTimerRef.current = null;
      const canWaitAnswer = Boolean(pendingQuestionRef.current);
      if (
        (voiceModeRef.current || canWaitAnswer) &&
        onlineRef.current &&
        (!busyRef.current || canWaitAnswer) &&
        !speakingRef.current &&
        !transcribingRef.current &&
        !recordingRef.current
      ) {
        startAutoListenRef.current?.();
      }
    }, delayMs);
  };

  const stopAudio = () => {
    ttsTokenRef.current += 1;
    const resolvePrev = ttsDoneRef.current;
    ttsDoneRef.current = null;
    if (resolvePrev) resolvePrev(false);
    if (audioRef.current) {
      audioRef.current.onended = null;
      audioRef.current.onerror = null;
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
    speakingRef.current = false;
    setSpeaking(false);
  };

  const speakWithBrowser = (cleanText, lang, token) =>
    new Promise((resolve) => {
      if (!("speechSynthesis" in window) || token !== ttsTokenRef.current) {
        resolve(false);
        return;
      }
      let settled = false;
      const finish = (completed) => {
        if (settled) return;
        settled = true;
        if (ttsDoneRef.current === finish) ttsDoneRef.current = null;
        if (token === ttsTokenRef.current) {
          speakingRef.current = false;
          setSpeaking(false);
        }
        resolve(completed);
      };
      ttsDoneRef.current = finish;
      const targetLang = BROWSER_LANG[lang] || "en-IN";
      const utter = new SpeechSynthesisUtterance(cleanText);
      utter.lang = targetLang;
      utter.pitch = 1.08;
      const female = pickFemaleVoice(window.speechSynthesis.getVoices(), targetLang);
      if (female) utter.voice = female;
      utter.onend = () => finish(true);
      utter.onerror = () => finish(false);
      speakingRef.current = true;
      setSpeaking(true);
      try {
        window.speechSynthesis.speak(utter);
      } catch {
        finish(false);
      }
    });

  const speakReply = async (replyText, fallbackLang) => {
    const cleanText = cleanForSpeech(replyText || "");
    if (!cleanText) return false;
    const lang = detectLang(cleanText, fallbackLang);
    stopAudio();
    const token = ttsTokenRef.current;
    speakingRef.current = true;
    setSpeaking(true);
    try {
      const res = await fetch("/tts", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text: cleanText, lang }),
      });
      if (token !== ttsTokenRef.current) return false;
      if (!res.ok) throw new Error("TTS failed");
      const blob = await res.blob();
      if (token !== ttsTokenRef.current) return false;
      const url = URL.createObjectURL(blob);
      audioUrlRef.current = url;
      const el = audioRef.current || new Audio();
      return await new Promise((resolve) => {
        let settled = false;
        const finish = (completed) => {
          if (settled) return;
          settled = true;
          if (ttsDoneRef.current === finish) ttsDoneRef.current = null;
          el.onended = null;
          el.onerror = null;
          if (audioUrlRef.current === url) {
            URL.revokeObjectURL(url);
            audioUrlRef.current = null;
          }
          if (token === ttsTokenRef.current) {
            speakingRef.current = false;
            setSpeaking(false);
          }
          resolve(completed);
        };
        ttsDoneRef.current = finish;
        el.src = url;
        el.onended = () => finish(true);
        el.onerror = () => {
          if (token !== ttsTokenRef.current) {
            finish(false);
            return;
          }
          if (audioUrlRef.current === url) {
            URL.revokeObjectURL(url);
            audioUrlRef.current = null;
          }
          speakWithBrowser(cleanText, lang, token).then((ok) => {
            if (!settled) {
              settled = true;
              resolve(ok);
            }
          });
        };
        el.play().catch(() => {
          if (token !== ttsTokenRef.current) {
            finish(false);
            return;
          }
          if (audioUrlRef.current === url) {
            URL.revokeObjectURL(url);
            audioUrlRef.current = null;
          }
          speakWithBrowser(cleanText, lang, token).then((ok) => {
            if (!settled) {
              settled = true;
              resolve(ok);
            }
          });
        });
      });
    } catch {
      if (token !== ttsTokenRef.current) return false;
      return await speakWithBrowser(cleanText, lang, token);
    }
  };

  const syncHistory = useCallback(() => {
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

    fetch("/work-history")
      .then((r) => (r.ok ? r.json() : { steps: [] }))
      .then((data) => {
        if (Array.isArray(data.steps)) {
          setHistorySteps(
            data.steps.map((item) => {
              let parsedArgs = {};
              try {
                parsedArgs = JSON.parse(item.args_json || "{}");
              } catch {
                parsedArgs = {};
              }
              const dt = parseServerTs(item.ts);
              return {
                id: `db-${item.id}`,
                tool: item.tool,
                args: parsedArgs,
                argsDesc: formatStepArgs(item.tool, parsedArgs),
                status: item.status || "done",
                result: item.result || "",
                dateKey: localDateKey(dt),
                timeStr: formatTimeHMS(dt),
                shortTime: formatTimeHM(dt),
              };
            })
          );
        }
      })
      .catch(() => {});
  }, []);

  useEffect(() => {
    if (!busy) return undefined;
    const start = Date.now();
    const timer = setInterval(() => {
      setElapsedSec(Math.floor((Date.now() - start) / 1000));
    }, 1000);
    return () => clearInterval(timer);
  }, [busy]);

  useEffect(() => {
    let active = true;
    fetch("/auth/status")
      .then((r) => (r.ok ? r.json() : null))
      .then((data) => {
        if (!active) return;
        if (data) {
          setAuthState({
            checked: true,
            pinEnabled: Boolean(data.pin_enabled),
            authenticated: Boolean(data.authenticated),
            isLocal: Boolean(data.is_local),
          });
        } else {
          setAuthState({ checked: true, pinEnabled: false, authenticated: true, isLocal: true });
        }
      })
      .catch(() => {
        if (active) {
          setAuthState({ checked: true, pinEnabled: false, authenticated: true, isLocal: true });
        }
      });
    return () => {
      active = false;
    };
  }, []);

  useEffect(() => {
    if (!authState.checked || !authState.authenticated) return undefined;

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

    syncHistory();

    window.__focusJessiInput = () => {
      inputRef.current?.focus();
    };
    window.__startJessiVoice = () => {
      if (voiceModeRef.current) {
        if (!recordingRef.current && !busyRef.current && !speakingRef.current && !transcribingRef.current) {
          startAutoListenRef.current?.();
        }
        return;
      }
      startRecordingRef.current?.();
    };

    return () => {
      clearInterval(versionTimer);
      delete window.__focusJessiInput;
      delete window.__startJessiVoice;
    };
  }, [authState.authenticated, authState.checked, syncHistory]);

  useEffect(() => {
    if (!authState.checked || !authState.authenticated) return undefined;
    let timer;
    let stopped = false;
    const connect = () => {
      const scheme = location.protocol === "https:" ? "wss" : "ws";
      const socket = new WebSocket(`${scheme}://${location.host}/ws`);
      ws.current = socket;
      socket.onopen = () => {
        onlineRef.current = true;
        setOnline(true);
        if (hasConnectedOnceRef.current) {
          syncHistory();
        }
        hasConnectedOnceRef.current = true;
        if (
          voiceModeRef.current &&
          !busyRef.current &&
          !speakingRef.current &&
          !transcribingRef.current &&
          !recordingRef.current
        ) {
          scheduleAutoListen(450);
        }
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
        if (data.type === "user_message") {
          if (voiceModeRef.current) cancelAutoListen();
          initiatedTurnRef.current = false;
          speakNextReplyRef.current = false;
          activitiesRef.current = [];
          setActivities([]);
          setWorkActivities([]);
          setSteps([]);
          setLocationInfo(null);
          resetLive();
          setMessages((m) => [...m, { who: "You", text: data.text }]);
          busyRef.current = true;
          setBusy(true);
          setElapsedSec(0);
          setSelectedDay(localDateKey(new Date()));
          return;
        }
        if (data.type === "step") {
          const now = new Date();
          const nowDateKey = localDateKey(now);
          const nowHMS = formatTimeHMS(now);
          const nowHM = formatTimeHM(now);
          setSteps((prev) => {
            if (data.status === "running") {
              const argsDesc = formatStepArgs(data.tool, data.args);
              return [
                ...prev,
                {
                  id: `live-${Date.now()}-${prev.length}`,
                  tool: data.tool,
                  args: data.args || {},
                  argsDesc,
                  status: "running",
                  result: "",
                  dateKey: nowDateKey,
                  timeStr: nowHMS,
                  shortTime: nowHM,
                },
              ];
            }
            let targetIdx = -1;
            for (let i = prev.length - 1; i >= 0; i -= 1) {
              if (prev[i].status === "running" && prev[i].tool === data.tool) {
                targetIdx = i;
                break;
              }
            }
            if (targetIdx >= 0) {
              return prev.map((item, i) =>
                i === targetIdx
                  ? { ...item, status: data.status, result: data.result ?? "" }
                  : item
              );
            }
            return [
              ...prev,
              {
                id: `live-${Date.now()}-${prev.length}`,
                tool: data.tool,
                args: data.args || {},
                argsDesc: formatStepArgs(data.tool, data.args),
                status: data.status,
                result: data.result ?? "",
                dateKey: nowDateKey,
                timeStr: nowHMS,
                shortTime: nowHM,
              },
            ];
          });
          setHistorySteps((prev) => {
            if (data.status === "running") {
              const argsDesc = formatStepArgs(data.tool, data.args);
              return [
                ...prev,
                {
                  id: `live-h-${Date.now()}-${prev.length}`,
                  tool: data.tool,
                  args: data.args || {},
                  argsDesc,
                  status: "running",
                  result: "",
                  dateKey: nowDateKey,
                  timeStr: nowHMS,
                  shortTime: nowHM,
                },
              ];
            }
            let targetIdx = -1;
            for (let i = prev.length - 1; i >= 0; i -= 1) {
              if (prev[i].status === "running" && prev[i].tool === data.tool) {
                targetIdx = i;
                break;
              }
            }
            if (targetIdx >= 0) {
              return prev.map((item, i) =>
                i === targetIdx
                  ? { ...item, status: data.status, result: data.result ?? "" }
                  : item
              );
            }
            return [
              ...prev,
              {
                id: `live-h-${Date.now()}-${prev.length}`,
                tool: data.tool,
                args: data.args || {},
                argsDesc: formatStepArgs(data.tool, data.args),
                status: data.status,
                result: data.result ?? "",
                dateKey: nowDateKey,
                timeStr: nowHMS,
                shortTime: nowHM,
              },
            ];
          });
          setSelectedDay(nowDateKey);
          showLiveSurfaceRef.current();
          return;
        }
        if (data.type === "permission_resolved") {
          setRequest(null);
          clearPendingApproval();
          return;
        }
        if (data.type === "user_question_resolved") {
          pendingQuestionRef.current = null;
          setPendingQuestion(null);
          if (!voiceModeRef.current) {
            cancelAutoListen();
          }
          return;
        }
        if (data.type === "user_answer_echo") {
          const echoText = String(data.text || "").trim();
          if (echoText) {
            setMessages((m) => [...m, { who: "You", text: echoText }]);
          }
          return;
        }
        if (data.type === "user_question") {
          const qText = String(data.question || "").trim() || "Sir, please tell me how to proceed.";
          const qOpts = Array.isArray(data.options)
            ? data.options.map((o) => String(o || "").trim()).filter(Boolean)
            : [];
          const qObj = { question: qText, options: qOpts };
          pendingQuestionRef.current = qObj;
          setPendingQuestion(qObj);
          const displayQ = qOpts.length > 0 ? `${qText}\nOptions: ${qOpts.join(", ")}` : qText;
          setMessages((m) => [...m, { who: assistantNameRef.current, text: displayQ }]);
          cancelAutoListen();
          const lowQ = qText.toLowerCase();
          const missingOpts = qOpts.filter((opt) => !lowQ.includes(opt.toLowerCase()));
          const spokenPrompt =
            missingOpts.length > 0 && missingOpts.length <= 6
              ? `${qText} Options are: ${missingOpts.join(", ")}.`
              : qText;
          speakReply(spokenPrompt, lastLang.current).then(() => {
            if (pendingQuestionRef.current && (voiceModeRef.current || voiceReplyRef.current)) {
              scheduleAutoListen(350);
            }
          });
          return;
        }
        if (data.type === "permission_request") {
          setRequest(data);
          handleLiveEvent(data);
          showLiveSurfaceRef.current();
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
            data.type === "live_step" ||
            data.type === "ui_action" ||
            data.type === "ui_frame"
          ) {
            showLiveSurfaceRef.current();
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
          showLiveSurfaceRef.current();
          return;
        }
        if (data.type === "location") {
          setLocationInfo(data);
          showLiveSurfaceRef.current();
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
        busyRef.current = false;
        setRequest(null);
        pendingQuestionRef.current = null;
        setPendingQuestion(null);
        clearPendingApproval();
        const shouldSpeak =
          voiceModeRef.current ||
          (voiceReplyRef.current && initiatedTurnRef.current) ||
          speakNextReplyRef.current;
        initiatedTurnRef.current = false;
        speakNextReplyRef.current = false;
        if (shouldSpeak) {
          speakReply(data.text, lastLang.current).then(() => {
            if (voiceModeRef.current) {
              scheduleAutoListen(450);
            }
          });
        } else if (voiceModeRef.current) {
          scheduleAutoListen(450);
        }
      };
      socket.onclose = (ev) => {
        onlineRef.current = false;
        busyRef.current = false;
        pendingQuestionRef.current = null;
        setOnline(false);
        setBusy(false);
        setRequest(null);
        setPendingQuestion(null);
        clearPendingApproval();
        if (voiceModeRef.current) cancelAutoListen();
        activitiesRef.current = [];
        setActivities([]);
        if (ev?.code === 4401) {
          stopped = true;
          setAuthState((prev) => ({ ...prev, checked: true, pinEnabled: true, authenticated: false }));
          return;
        }
        if (!stopped) timer = setTimeout(connect, 3000);
      };
    };
    connect();
    return () => {
      stopped = true;
      clearTimeout(timer);
      cancelAutoListen();
      stopAudio();
      try {
        recognitionRef.current?.abort?.();
      } catch {
        // Ignore cleanup errors
      }
      ws.current?.close();
    };
  }, [authState.authenticated, authState.checked, clearPendingApproval, handleLiveEvent, resetLive, syncHistory]);

  const handleAuthExpired = useCallback(() => {
    setAuthState((prev) => ({ ...prev, checked: true, pinEnabled: true, authenticated: false }));
  }, []);

  const handleLogout = async () => {
    try {
      await fetch("/auth/logout", { method: "POST" });
    } catch {
      // Ignore network errors
    }
    ws.current?.close();
    setAuthState((prev) => ({ ...prev, authenticated: false }));
  };

  const sendAnswer = (answerText) => {
    const trimmed = String(answerText || "").trim();
    if (!trimmed) return;
    if (!ws.current || ws.current.readyState !== WebSocket.OPEN) return;
    cancelAutoListen();
    stopAudio();
    setVoiceNotice("");
    pendingQuestionRef.current = null;
    setPendingQuestion(null);
    ws.current.send(JSON.stringify({ type: "user_answer", answer: trimmed }));
    setMessages((m) => [...m, { who: "You", text: trimmed }]);
  };

  const sendMessage = (content, fromVoice = false) => {
    const trimmed = content.trim();
    if (!trimmed) return;
    if (pendingQuestionRef.current) {
      sendAnswer(trimmed);
      return;
    }
    if (!onlineRef.current || busyRef.current || !ws.current || ws.current.readyState !== WebSocket.OPEN) {
      if (fromVoice) {
        setVoiceNotice("Could not send voice command (Jessi is busy or reconnecting).");
      }
      return;
    }
    if (voiceModeRef.current) cancelAutoListen();
    setVoiceNotice("");
    initiatedTurnRef.current = true;
    speakNextReplyRef.current = fromVoice;
    activitiesRef.current = [];
    setActivities([]);
    setWorkActivities([]);
    setSteps([]);
    setLocationInfo(null);
    resetLive();
    ws.current.send(JSON.stringify({ text: trimmed }));
    setMessages((m) => [...m, { who: "You", text: trimmed }]);
    busyRef.current = true;
    setBusy(true);
    setElapsedSec(0);
    setSelectedDay(localDateKey(new Date()));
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
    if (voiceModeRef.current) {
      cancelAutoListen();
    } else if (recording) {
      stopRecording();
    }
    const toSend = text.trim();
    if (!toSend) return;
    const fromVoice = voiceDraftRef.current;
    voiceDraftRef.current = false;
    sendMessage(toSend, fromVoice);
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
    pendingQuestionRef.current = null;
    setPendingQuestion(null);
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
    if (!navigator.mediaDevices?.getUserMedia) {
      setVoiceNotice("Microphone recording is not supported in this browser.");
      return;
    }
    setVoiceNotice("");
    try {
      const stream = await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
      });
      const recorder = new MediaRecorder(stream);
      chunks.current = [];
      recorder.ondataavailable = (e) => {
        if (e.data.size > 0) chunks.current.push(e.data);
      };
      recorder.onstop = async () => {
        stream.getTracks().forEach((t) => t.stop());
        const blob = new Blob(chunks.current, { type: recorder.mimeType || "audio/webm" });
        if (blob.size < 256) {
          setVoiceNotice("No audio captured — tap mic, speak clearly, then tap stop.");
          return;
        }
        const form = new FormData();
        form.append("file", blob, "voice.webm");
        setTranscribing(true);
        const controller = new AbortController();
        const timeoutId = setTimeout(() => controller.abort(), 35000);
        try {
          const res = await fetch("/transcribe", {
            method: "POST",
            body: form,
            signal: controller.signal,
          });
          if (res.ok) {
            const data = await res.json();
            if (data.language) lastLang.current = data.language;
            const spoken = String(data.text || "").trim();
            if (spoken) {
              voiceDraftRef.current = true;
              setText((prev) => [prev.trim(), spoken].filter(Boolean).join(" "));
              requestAnimationFrame(() => inputRef.current?.focus());
            } else {
              setVoiceNotice("Could not hear speech clearly — please speak again or type.");
            }
          } else {
            setVoiceNotice("Voice transcription failed — please try again.");
          }
        } catch (err) {
          if (err?.name === "AbortError") {
            setVoiceNotice("Transcription timed out — please try a shorter voice command.");
          } else {
            setVoiceNotice("Voice upload failed — please check connection and retry.");
          }
        } finally {
          clearTimeout(timeoutId);
          setTranscribing(false);
        }
      };
      mediaRecorder.current = recorder;
      recorder.start(250);
      setRecording(true);
    } catch {
      setVoiceNotice("Microphone unavailable or permission denied.");
      setRecording(false);
    }
  };

  const startRecording = async () => {
    if (recording || transcribing || busy || !online) return;
    stopAudio();
    setVoiceNotice("");

    const SpeechRecognition = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (SpeechRecognition) {
      try {
        const recognition = new SpeechRecognition();
        recognition.lang = BROWSER_LANG[lastLang.current] || "en-IN";
        recognition.interimResults = true;
        recognition.continuous = true;

        const initialDraft = text.trim();
        let committedText = "";
        let sessionText = "";
        let latestTranscript = "";
        let fellBack = false;
        let shouldStop = false;

        const finalize = () => {
          recognitionRef.current = null;
          stopSpeechRef.current = null;
          setRecording(false);
          const fullText = [initialDraft, latestTranscript].filter(Boolean).join(" ").trim();
          if (latestTranscript) {
            voiceDraftRef.current = true;
            setText(fullText);
            latestTranscript = "";
            requestAnimationFrame(() => inputRef.current?.focus());
          } else {
            setVoiceNotice("Didn't catch speech — tap mic and speak clearly.");
          }
        };

        const finishSpeech = () => {
          shouldStop = true;
          try {
            recognition.stop();
          } catch {
            finalize();
          }
        };

        stopSpeechRef.current = finishSpeech;

        recognition.onresult = (event) => {
          let combined = "";
          for (let i = 0; i < event.results.length; i++) {
            combined += event.results[i][0].transcript;
          }
          sessionText = combined.trim();
          latestTranscript = [committedText, sessionText].filter(Boolean).join(" ").trim();
          const draft = [initialDraft, latestTranscript].filter(Boolean).join(" ").trim();
          setText(draft);
        };

        recognition.onerror = (event) => {
          if (event.error === "network" || event.error === "service-not-allowed") {
            fellBack = true;
            shouldStop = true;
            recognitionRef.current = null;
            stopSpeechRef.current = null;
            setRecording(false);
            startMediaRecorder();
            return;
          }
          if (event.error === "not-allowed" || event.error === "audio-capture") {
            shouldStop = true;
            setVoiceNotice("Microphone permission denied or no mic detected.");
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

  const stopVoiceMode = () => {
    voiceModeRef.current = false;
    setVoiceMode(false);
    cancelAutoListen();
    stopAudio();
    setVoiceNotice("");
    const restored = prevVoiceReplyRef.current;
    voiceReplyRef.current = restored;
    setVoiceReply(restored);
  };

  const startAutoMediaRecorder = async (sessionId) => {
    if (sessionId !== autoListenSessionRef.current || (!voiceModeRef.current && !pendingQuestionRef.current)) return;
    if (!navigator.mediaDevices?.getUserMedia) {
      setVoiceNotice("Microphone recording is not supported in this browser.");
      if (voiceModeRef.current) stopVoiceMode();
      return;
    }
    try {
      const stream = await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
      });
      if (sessionId !== autoListenSessionRef.current || (!voiceModeRef.current && !pendingQuestionRef.current)) {
        stream.getTracks().forEach((t) => t.stop());
        return;
      }

      const recorder = new MediaRecorder(stream);
      const localChunks = [];
      let audioCtx = null;
      let vadTimer = null;
      let discardOnStop = false;
      let hasSpoken = false;
      let speechMs = 0;
      let silenceMs = 0;
      let noiseSum = 0;
      let noiseCount = 0;
      let noiseFloor = 0.01;
      const startedAt = Date.now();

      const releaseResources = () => {
        if (vadTimer) {
          clearInterval(vadTimer);
          vadTimer = null;
        }
        if (audioCtx) {
          audioCtx.close().catch(() => {});
          audioCtx = null;
        }
        stream.getTracks().forEach((t) => t.stop());
      };

      const cleanup = () => {
        discardOnStop = true;
        releaseResources();
        if (recorder.state !== "inactive") {
          try {
            recorder.stop();
          } catch {
            // Ignore stop error
          }
        }
      };

      autoListenCleanupRef.current = cleanup;

      recorder.ondataavailable = (e) => {
        if (e.data.size > 0) localChunks.push(e.data);
      };

      recorder.onstop = async () => {
        if (autoListenCleanupRef.current === cleanup) {
          autoListenCleanupRef.current = null;
        }
        releaseResources();
        recordingRef.current = false;
        setRecording(false);

        if (discardOnStop || sessionId !== autoListenSessionRef.current || (!voiceModeRef.current && !pendingQuestionRef.current)) {
          setVoiceTranscript("");
          return;
        }
        if (!hasSpoken) {
          setVoiceTranscript("");
          scheduleAutoListen(250);
          return;
        }

        const blob = new Blob(localChunks, { type: recorder.mimeType || "audio/webm" });
        if (blob.size < 256) {
          setVoiceTranscript("");
          scheduleAutoListen(300);
          return;
        }

        setVoiceTranscript("");
        transcribingRef.current = true;
        setTranscribing(true);
        const form = new FormData();
        form.append("file", blob, "voice.webm");
        const controller = new AbortController();
        const timeoutId = setTimeout(() => controller.abort(), 35000);
        let retryDelay = 400;
        try {
          const res = await fetch("/transcribe", {
            method: "POST",
            body: form,
            signal: controller.signal,
          });
          if (sessionId !== autoListenSessionRef.current || (!voiceModeRef.current && !pendingQuestionRef.current)) {
            return;
          }
          if (res.ok) {
            const data = await res.json();
            if (data.language) lastLang.current = data.language;
            const spoken = String(data.text || "").trim();
            if (spoken && (!busyRef.current || pendingQuestionRef.current) && onlineRef.current) {
              setVoiceNotice("");
              sendMessageRef.current?.(spoken, true);
              return;
            }
          } else {
            setVoiceNotice("Voice transcription failed — listening again...");
            retryDelay = 1200;
          }
        } catch (err) {
          if (sessionId !== autoListenSessionRef.current || (!voiceModeRef.current && !pendingQuestionRef.current)) {
            return;
          }
          setVoiceNotice(
            err?.name === "AbortError"
              ? "Transcription timed out — listening again..."
              : "Voice upload failed — listening again..."
          );
          retryDelay = 1200;
        } finally {
          clearTimeout(timeoutId);
          transcribingRef.current = false;
          setTranscribing(false);
        }

        if ((voiceModeRef.current || pendingQuestionRef.current) && (!busyRef.current || pendingQuestionRef.current) && !speakingRef.current && onlineRef.current) {
          scheduleAutoListen(retryDelay);
        }
      };

      try {
        const AudioCtx = window.AudioContext || window.webkitAudioContext;
        if (AudioCtx) {
          audioCtx = new AudioCtx();
          const source = audioCtx.createMediaStreamSource(stream);
          const analyser = audioCtx.createAnalyser();
          analyser.fftSize = 512;
          source.connect(analyser);
          const samples = new Uint8Array(analyser.fftSize);

          vadTimer = setInterval(() => {
            if (sessionId !== autoListenSessionRef.current || (!voiceModeRef.current && !pendingQuestionRef.current) || recorder.state === "inactive") {
              clearInterval(vadTimer);
              vadTimer = null;
              return;
            }
            analyser.getByteTimeDomainData(samples);
            let sumSq = 0;
            for (let i = 0; i < samples.length; i += 1) {
              const v = (samples[i] - 128) / 128;
              sumSq += v * v;
            }
            const rms = Math.sqrt(sumSq / samples.length);
            const elapsed = Date.now() - startedAt;

            if (elapsed < 320) {
              noiseSum += rms;
              noiseCount += 1;
              noiseFloor = noiseSum / noiseCount;
              return;
            }

            const threshold = Math.min(0.08, Math.max(0.025, noiseFloor * 2.4));

            if (!hasSpoken) {
              if (rms > threshold) {
                speechMs += 80;
                if (speechMs >= 160) {
                  hasSpoken = true;
                  silenceMs = 0;
                  setVoiceTranscript("Hearing speech...");
                }
              } else {
                speechMs = Math.max(0, speechMs - 40);
              }
              if (elapsed >= 15000 && !hasSpoken && recorder.state !== "inactive") {
                recorder.stop();
              }
            } else {
              if (rms < threshold * 0.85) {
                silenceMs += 80;
              } else {
                silenceMs = 0;
              }
              if ((silenceMs >= 1300 || elapsed >= 20000) && recorder.state !== "inactive") {
                recorder.stop();
              }
            }
          }, 80);
        }
      } catch {
        // Fallback safety stop if AudioContext is unavailable
        vadTimer = setTimeout(() => {
          if (recorder.state !== "inactive") {
            hasSpoken = true;
            recorder.stop();
          }
        }, 6000);
      }

      recorder.start(250);
      recordingRef.current = true;
      setRecording(true);
    } catch {
      if (sessionId !== autoListenSessionRef.current || (!voiceModeRef.current && !pendingQuestionRef.current)) return;
      setVoiceNotice("Microphone unavailable or permission denied.");
      if (voiceModeRef.current) stopVoiceMode();
    }
  };

  const startAutoListen = async () => {
    const waitingAnswer = Boolean(pendingQuestionRef.current);
    if (
      (!voiceModeRef.current && !waitingAnswer) ||
      !onlineRef.current ||
      (busyRef.current && !waitingAnswer) ||
      speakingRef.current ||
      transcribingRef.current ||
      recordingRef.current
    ) {
      return;
    }

    clearVoiceRestartTimer();
    clearSilenceTimer();
    setVoiceNotice("");
    setVoiceTranscript("");
    const sessionId = ++autoListenSessionRef.current;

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
        let cancelled = false;
        let submitted = false;
        let fellBack = false;

        const submitCaptured = () => {
          if (cancelled || submitted || sessionId !== autoListenSessionRef.current) return;
          const spoken = latestTranscript.trim();
          if (!spoken) return;
          submitted = true;
          clearSilenceTimer();
          if (autoListenCleanupRef.current === cleanup) {
            autoListenCleanupRef.current = null;
          }
          if (recognitionRef.current === recognition) {
            recognitionRef.current = null;
          }
          recordingRef.current = false;
          setRecording(false);
          setVoiceTranscript("");
          try {
            recognition.stop();
          } catch {
            // Ignore stop error
          }
          sendMessageRef.current?.(spoken, true);
        };

        const cleanup = () => {
          cancelled = true;
          clearSilenceTimer();
          if (recognitionRef.current === recognition) {
            recognitionRef.current = null;
          }
          try {
            recognition.abort();
          } catch {
            // Ignore abort error
          }
        };

        autoListenCleanupRef.current = cleanup;

        recognition.onresult = (event) => {
          if (cancelled || submitted || sessionId !== autoListenSessionRef.current) return;
          let combined = "";
          for (let i = 0; i < event.results.length; i += 1) {
            combined += event.results[i][0].transcript;
          }
          sessionText = combined.trim();
          latestTranscript = [committedText, sessionText].filter(Boolean).join(" ").trim();
          setVoiceTranscript(latestTranscript);
          if (latestTranscript) {
            clearSilenceTimer();
            silenceTimerRef.current = setTimeout(submitCaptured, 1400);
          }
        };

        recognition.onerror = (event) => {
          if (cancelled || submitted || sessionId !== autoListenSessionRef.current) return;
          if (event.error === "network" || event.error === "service-not-allowed") {
            fellBack = true;
            clearSilenceTimer();
            if (autoListenCleanupRef.current === cleanup) {
              autoListenCleanupRef.current = null;
            }
            if (recognitionRef.current === recognition) {
              recognitionRef.current = null;
            }
            recordingRef.current = false;
            setRecording(false);
            setVoiceTranscript("");
            startAutoMediaRecorder(sessionId);
            return;
          }
          if (event.error === "not-allowed" || event.error === "audio-capture") {
            cancelled = true;
            setVoiceNotice("Microphone permission denied or no mic detected.");
            if (voiceModeRef.current) stopVoiceModeRef.current?.();
          }
        };

        recognition.onend = () => {
          if (cancelled || fellBack || submitted || sessionId !== autoListenSessionRef.current) return;
          if (sessionText) {
            committedText = [committedText, sessionText].filter(Boolean).join(" ").trim();
            sessionText = "";
          }
          if (latestTranscript.trim()) {
            submitCaptured();
            return;
          }
          if (autoListenCleanupRef.current === cleanup) {
            autoListenCleanupRef.current = null;
          }
          if (recognitionRef.current === recognition) {
            recognitionRef.current = null;
          }
          recordingRef.current = false;
          setRecording(false);
          setVoiceTranscript("");
          const canWaitAnswer = Boolean(pendingQuestionRef.current);
          if (
            (voiceModeRef.current || canWaitAnswer) &&
            onlineRef.current &&
            (!busyRef.current || canWaitAnswer) &&
            !speakingRef.current
          ) {
            scheduleAutoListen(350);
          }
        };

        recognitionRef.current = recognition;
        recognition.start();
        recordingRef.current = true;
        setRecording(true);
        return;
      } catch {
        // Fall back to VAD-enabled MediaRecorder below
      }
    }

    await startAutoMediaRecorder(sessionId);
  };

  const toggleVoiceMode = () => {
    if (voiceModeRef.current) {
      stopVoiceMode();
      return;
    }
    if (recordingRef.current) {
      if (stopSpeechRef.current) {
        try {
          recognitionRef.current?.abort?.();
        } catch {
          // Ignore abort error
        }
        recognitionRef.current = null;
        stopSpeechRef.current = null;
      } else if (mediaRecorder.current && mediaRecorder.current.state !== "inactive") {
        mediaRecorder.current.onstop = null;
        try {
          mediaRecorder.current.stop();
        } catch {
          // Ignore stop error
        }
        mediaRecorder.current.stream?.getTracks().forEach((t) => t.stop());
      }
      recordingRef.current = false;
      setRecording(false);
    }
    prevVoiceReplyRef.current = voiceReplyRef.current;
    voiceReplyRef.current = true;
    setVoiceReply(true);
    voiceModeRef.current = true;
    setVoiceMode(true);
    setVoiceNotice("");
    setVoiceTranscript("");
    if (
      onlineRef.current &&
      !busyRef.current &&
      !speakingRef.current &&
      !transcribingRef.current
    ) {
      startAutoListen();
    }
  };

  useEffect(() => {
    startRecordingRef.current = startRecording;
    startAutoListenRef.current = startAutoListen;
    sendMessageRef.current = sendMessage;
    stopVoiceModeRef.current = stopVoiceMode;
  });

  const toggleMic = () => {
    if (pendingQuestionRef.current && !voiceModeRef.current) {
      if (recordingRef.current) {
        cancelAutoListen();
      } else {
        stopAudio();
        startAutoListen();
      }
      return;
    }
    if (voiceModeRef.current) {
      stopVoiceMode();
      return;
    }
    if (recording) stopRecording();
    else startRecording();
  };

  const hasLiveManager = live.steps.length > 0 || Boolean(live.currentPath);
  const hasLiveScreen = live.uiActions.length > 0 || Boolean(live.uiFrame?.debug_preview);
  const explorerTargetPath = live.currentPath || locationInfo?.target || "";
  const visibleLiveActivities = hasLiveScreen
    ? activities.filter((item) => !String(item.tool || "").startsWith("ui_"))
    : activities;

  const allCombinedSteps = historySteps.length > 0 ? historySteps : steps;
  const searchLower = historySearch.trim().toLowerCase();
  const matchesFilter = (s) => {
    if (historyFilter === "running" && s.status !== "running") return false;
    if (historyFilter === "failed" && s.status !== "error") return false;
    if (searchLower) {
      const hay = `${s.tool} ${s.argsDesc} ${s.result}`.toLowerCase();
      if (!hay.includes(searchLower)) return false;
    }
    return true;
  };
  const dayBucketsMap = new Map();
  for (const s of allCombinedSteps) {
    if (!matchesFilter(s)) continue;
    const dk = s.dateKey || todayKey;
    if (!dayBucketsMap.has(dk)) dayBucketsMap.set(dk, []);
    dayBucketsMap.get(dk).push(s);
  }
  if (!dayBucketsMap.has(todayKey) && historyFilter === "all" && !searchLower) {
    dayBucketsMap.set(todayKey, []);
  }
  const daySummaries = Array.from(dayBucketsMap.entries())
    .sort((a, b) => b[0].localeCompare(a[0]))
    .map(([dk, list]) => {
      const hasRunning = list.some((x) => x.status === "running");
      const hasFailed = list.some((x) => x.status === "error");
      const lastItem = list[list.length - 1];
      return {
        dateKey: dk,
        label: formatDayLabel(dk),
        count: list.length,
        lastTime: lastItem?.shortTime || "--:--",
        dotStatus: hasRunning ? "running" : hasFailed ? "error" : "done",
        items: list,
      };
    });

  const activeDayKey = dayBucketsMap.has(selectedDay) ? selectedDay : (daySummaries[0]?.dateKey || todayKey);
  const displayedWorkSteps =
    activeDayKey === todayKey && steps.length > 0
      ? (historySteps.filter((s) => (s.dateKey || todayKey) === todayKey && matchesFilter(s)).length > 0
          ? historySteps.filter((s) => (s.dateKey || todayKey) === todayKey && matchesFilter(s))
          : steps.filter(matchesFilter))
      : (dayBucketsMap.get(activeDayKey) || []);
  const runningStep = displayedWorkSteps.find((s) => s.status === "running") || steps.find((s) => s.status === "running");

  if (authState.checked && authState.pinEnabled && !authState.authenticated) {
    return (
      <PinLockScreen
        assistantName={assistantName}
        onUnlocked={() => setAuthState((prev) => ({ ...prev, authenticated: true }))}
      />
    );
  }

  return (
    <div className={`shell-layout ${isMini ? "mini" : ""} ${sidebarOpen ? "sidebar-open" : "sidebar-closed"}`}>
      {!isMini && sidebarOpen && isNarrow && (
        <button
          type="button"
          className="sidebar-backdrop"
          aria-label="Close sidebar menu"
          onClick={() => setSidebarOpen(false)}
        />
      )}
      {!isMini && (
        <aside className={`history-sidebar ${sidebarOpen ? "open" : "closed"}`} aria-hidden={!sidebarOpen}>
          <div className="sidebar-brand">
            <span className={`brand-dot ${online ? "online" : "offline"}`} />
            <span>{assistantName} history</span>
            <button
              type="button"
              className="sidebar-dots-btn"
              onClick={() => setSidebarOpen((open) => !open)}
              aria-label="Close sidebar menu"
              aria-expanded={true}
              title="Sidebar menu"
            >
              <span />
              <span />
              <span />
            </button>
          </div>
          <input
            type="search"
            className="sidebar-search"
            value={historySearch}
            onChange={(e) => setHistorySearch(e.target.value)}
            placeholder="Search history"
          />
          <div className="sidebar-filters">
            {[
              ["all", "All"],
              ["running", "Running"],
              ["failed", "Failed"],
            ].map(([val, lbl]) => (
              <button
                key={val}
                type="button"
                className={`filter-pill ${historyFilter === val ? "active" : ""}`}
                onClick={() => setHistoryFilter(val)}
              >
                {lbl}
              </button>
            ))}
          </div>
          <div className="sidebar-days">
            {daySummaries.map((d) => (
              <button
                key={d.dateKey}
                type="button"
                className={`history-day-card ${activeDayKey === d.dateKey ? "active" : ""}`}
                onClick={() => {
                  setSelectedDay(d.dateKey);
                  setView("work");
                }}
              >
                <div className="history-day-title">{d.label}</div>
                <div className="history-day-meta">
                  <span className={`day-status-dot ${d.dotStatus}`} />
                  <span>
                    {d.count} {d.count === 1 ? "command" : "commands"} · last at {d.lastTime}
                  </span>
                </div>
              </button>
            ))}
          </div>
        </aside>
      )}
    <main className={`app ${isMini ? "mini" : (view === "work" || view === "laptop") ? "work-wide" : ""}`}>
      <audio ref={audioRef} hidden />
      <header className="header">
        <div className="header-title-row">
          {!isMini && !sidebarOpen && (
            <button
              type="button"
              className="sidebar-dots-btn"
              onClick={() => setSidebarOpen(true)}
              aria-label="Open sidebar menu"
              aria-expanded={false}
              title="Sidebar menu"
            >
              <span />
              <span />
              <span />
            </button>
          )}
          <h2>
            {assistantName} {online ? "🟢" : "🔴"}
          </h2>
        </div>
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
                  📍 Live Work{(steps.length > 0 || activities.length > 0 || locationInfo || hasLiveManager || hasLiveScreen) ? " •" : ""}
                </button>
                <button
                  type="button"
                  className={`tab-btn laptop-tab-btn ${view === "laptop" ? "active" : ""}`}
                  onClick={() => setView("laptop")}
                  title="Live Laptop View + Remote Control"
                >
                  🖥️ Laptop
                </button>
              </div>
              <button
                type="button"
                className="tab-btn side-pop-btn desktop-only-btn"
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
          <button
            type="button"
            className={`tab-btn voice-mode-btn ${voiceMode ? "active" : ""}`}
            onClick={toggleVoiceMode}
            aria-pressed={voiceMode}
            title={
              voiceMode
                ? "Turn off Voice Mode (return to normal typing mode)"
                : "Turn on hands-free Voice Mode (auto-listen, auto-send, auto-speak)"
            }
          >
            <span className={`voice-mode-dot ${voiceMode ? "on" : ""}`} />
            {isMini
              ? (voiceMode ? "Voice ON" : "Voice")
              : (voiceMode ? "Voice Mode ON" : "Voice Mode")}
          </button>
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
          {authState.pinEnabled && !authState.isLocal && (
            <button
              type="button"
              className="tab-btn side-pop-btn"
              onClick={handleLogout}
              title="Lock remote session"
            >
              🔒 Lock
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

      {wantsLaptopSurface && view !== "laptop" && (
        <button
          type="button"
          className="mobile-live-preview"
          onClick={() => setView("laptop")}
          title="Open live laptop screen"
        >
          {!previewFailed ? (
            <img
              src={mobilePreviewSrc(previewTick)}
              alt="Live laptop screen"
              onError={() => {
                previewLoadingRef.current = false;
                setPreviewFailed(true);
              }}
              onLoad={() => {
                previewLoadingRef.current = false;
                setPreviewFailed(false);
              }}
            />
          ) : (
            <div className="mobile-live-preview-fallback">Laptop screen loading… tap to open</div>
          )}
          <span className="mobile-live-preview-label">Laptop live · tap to open full view</span>
        </button>
      )}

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

          {view === "laptop" ? (
        <LiveLaptopView
          assistantName={assistantName}
          busy={busy}
          elapsedSec={elapsedSec}
          steps={steps}
          activities={workActivities}
          uiActions={live.uiActions}
          latestReply={[...messages].reverse().find((m) => m.who !== "You") || null}
          pendingApproval={live.pendingApproval || request}
          onAnswer={answer}
          onStop={stopJessi}
          onSendPrompt={(promptText) => sendMessage(promptText, false)}
          onAuthExpired={handleAuthExpired}
          sidebarOpen={sidebarOpen}
          onToggleSidebar={() => setSidebarOpen((open) => !open)}
        />
      ) : view === "work" ? (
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

          <div className="work-date-header">
            <h3>{formatDayLabel(activeDayKey)}</h3>
            <span className="work-full-date">{formatFullDateLabel(activeDayKey)}</span>
          </div>

          {(busy || runningStep) && activeDayKey === todayKey && (
            <div className="working-now-card">
              <div className="working-now-left">
                <span className="working-now-dot" />
                <div>
                  <div className="working-now-title">Working now</div>
                  <div className="working-now-sub">
                    {runningStep
                      ? `${runningStep.tool}: ${runningStep.argsDesc || "Running..."}`
                      : "Waiting for response..."}
                  </div>
                </div>
              </div>
              <span className="working-now-timer">{formatElapsedMMSS(elapsedSec)}</span>
            </div>
          )}

          {displayedWorkSteps.length > 0 && (
            <StepList steps={displayedWorkSteps} />
          )}

          {hasLiveScreen && displayedWorkSteps.length === 0 && (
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
          ) : (displayedWorkSteps.length === 0 && !hasLiveScreen) ? (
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
              ) : !(busy || runningStep) ? (
                <p className="status-note">
                  No active folder/command work yet. Send a command to see {assistantName} work live here.
                </p>
              ) : null}

              <PermissionBox request={request} onAnswer={answer} />
            </>
          ) : (
            <PermissionBox request={request} onAnswer={answer} />
          )}

          {!busy && messages.length > 0 && messages[messages.length - 1].who !== "You" && (
            <div className="msg jessi">
              <div className="msg-who">{assistantName}</div>
              {messages[messages.length - 1].text && <div>{messages[messages.length - 1].text}</div>}
              {messages[messages.length - 1].image && (
                <img src={messages[messages.length - 1].image} alt="Laptop screenshot" />
              )}
            </div>
          )}

          {!voiceMode && recording && <p className="status-note">Listening... (tap ⏹ when done, then click Send)</p>}
          {!voiceMode && transcribing && <p className="status-note">Transcribing...</p>}
          {!recording && !transcribing && voiceNotice && <p className="status-note">{voiceNotice}</p>}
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

        {!voiceMode && recording && <p className="status-note">Listening... (tap ⏹ when done, then click Send)</p>}
        {!voiceMode && transcribing && <p className="status-note">Transcribing...</p>}
        {!recording && !transcribing && voiceNotice && <p className="status-note">{voiceNotice}</p>}
        {busy && !request && !pendingQuestion && <ThinkingBox label="Thinking…" />}
        <div ref={endRef} />
      </section>
      )}

      {pendingQuestion && (
        <div className="question-box" role="dialog" aria-live="assertive">
          <div className="question-box-head">
            <span className="question-box-dot" />
            <span className="question-box-label">
              {assistantName} is asking you
            </span>
          </div>
          <div className="question-box-text">{pendingQuestion.question}</div>
          {pendingQuestion.options?.length > 0 && (
            <div className="question-options">
              {pendingQuestion.options.map((opt) => (
                <button
                  key={opt}
                  type="button"
                  className="question-option-btn"
                  onClick={() => sendAnswer(opt)}
                >
                  {opt}
                </button>
              ))}
            </div>
          )}
          <div className="question-box-actions">
            <button
              type="button"
              className={`question-voice-btn ${recording ? "listening" : ""}`}
              onClick={() => {
                if (recording) {
                  cancelAutoListen();
                } else {
                  stopAudio();
                  startAutoListen();
                }
              }}
            >
              {recording ? "Listening... speak your answer" : "🎤 Answer by voice"}
            </button>
            {voiceTranscript && (
              <span className="question-transcript">“{voiceTranscript}”</span>
            )}
          </div>
        </div>
      )}

      {voiceMode && !pendingQuestion && (
        <div
          className={`voice-mode-bar ${
            !online
              ? "offline"
              : speaking
                ? "speaking"
                : busy
                  ? "thinking"
                  : transcribing
                    ? "transcribing"
                    : "listening"
          }`}
          role="status"
          aria-live="polite"
        >
          <div className="voice-mode-bar-left">
            <span
              className={`voice-wave-dot ${
                !online
                  ? "offline"
                  : speaking
                    ? "speaking"
                    : busy
                      ? "thinking"
                      : transcribing
                        ? "transcribing"
                        : "listening"
              }`}
            />
            <div className="voice-mode-bar-text">
              <span className="voice-mode-bar-title">
                {!online
                  ? "Voice Mode ON — Waiting to reconnect..."
                  : speaking
                    ? `${assistantName} is speaking...`
                    : busy
                      ? "Thinking..."
                      : transcribing
                        ? "Transcribing your voice..."
                        : recording
                          ? "Listening — speak now..."
                          : "Ready — listening shortly..."}
              </span>
              {voiceTranscript && (
                <span className="voice-mode-bar-transcript">“{voiceTranscript}”</span>
              )}
            </div>
          </div>
          <div className="voice-mode-bar-actions">
            {speaking && (
              <button
                type="button"
                className="voice-bar-action-btn"
                onClick={() => {
                  stopAudio();
                  scheduleAutoListen(250);
                }}
                title="Stop speaking and listen now"
              >
                Skip
              </button>
            )}
            <button
              type="button"
              className="voice-bar-action-btn off"
              onClick={stopVoiceMode}
              title="Turn off Voice Mode"
            >
              Off
            </button>
          </div>
        </div>
      )}

      <div className="composer">
        <button
          type="button"
          className={`btn btn-mic ${recording ? "recording" : ""}`}
          onClick={toggleMic}
          disabled={voiceMode || pendingQuestion ? false : (!online || busy || transcribing)}
          title={
            pendingQuestion
              ? (recording ? "Stop listening" : "Speak your answer")
              : voiceMode
                ? "Voice Mode is ON — click to turn off"
                : recording
                  ? "Stop recording"
                  : "Speak"
          }
        >
          {recording ? "⏹" : "🎤"}
        </button>
        <input
          ref={inputRef}
          value={text}
          onChange={(e) => setText(e.target.value)}
          onKeyDown={(e) => e.key === "Enter" && send()}
          placeholder={
            pendingQuestion
              ? "Speak or type your answer..."
              : voiceMode
                ? "Voice Mode ON — just speak (or type)..."
                : "Type a message..."
          }
        />
        <button
          type="button"
          className="btn btn-send"
          onClick={send}
          disabled={!online || (busy && !pendingQuestion) || transcribing}
        >
          {pendingQuestion ? "Reply" : "Send"}
        </button>
      </div>
    </main>
    </div>
  );
}
