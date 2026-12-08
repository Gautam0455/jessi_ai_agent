import { useEffect, useRef, useState } from "react";

const BROWSER_LANG = { en: "en-IN", hi: "hi-IN", gu: "gu-IN" };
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

export default function App() {
  const [assistantName, setAssistantName] = useState("Jessi");
  const [messages, setMessages] = useState([]);
  const [text, setText] = useState("");
  const [request, setRequest] = useState(null);
  const [online, setOnline] = useState(false);
  const [busy, setBusy] = useState(false);
  const [recording, setRecording] = useState(false);
  const [transcribing, setTranscribing] = useState(false);
  const [voiceReply, setVoiceReply] = useState(true);

  const ws = useRef(null);
  const mediaRecorder = useRef(null);
  const recognitionRef = useRef(null);
  const audioRef = useRef(null);
  const audioUrlRef = useRef(null);
  const chunks = useRef([]);
  const lastLang = useRef("en");
  const voiceReplyRef = useRef(true);
  const speakNextReplyRef = useRef(false);
  const assistantNameRef = useRef("Jessi");
  const startRecordingRef = useRef(null);
  const endRef = useRef(null);

  useEffect(() => {
    voiceReplyRef.current = voiceReply;
  }, [voiceReply]);

  useEffect(() => {
    assistantNameRef.current = assistantName;
    document.title = `${assistantName} AI`;
  }, [assistantName]);

  useEffect(() => {
    endRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages, request, busy, transcribing]);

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
  }, []);

  useEffect(() => {
    let timer;
    let stopped = false;
    const connect = () => {
      const scheme = location.protocol === "https:" ? "wss" : "ws";
      const socket = new WebSocket(`${scheme}://${location.host}/ws`);
      ws.current = socket;
      socket.onopen = () => setOnline(true);
      socket.onmessage = (e) => {
        const data = JSON.parse(e.data);
        if (data.type === "permission_request") {
          setRequest(data);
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
        setMessages((m) => [...m, { who: assistantNameRef.current, text: data.text }]);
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
        if (!stopped) timer = setTimeout(connect, 3000);
      };
    };
    connect();
    return () => {
      stopped = true;
      clearTimeout(timer);
      ws.current?.close();
    };
  }, []);

  const sendMessage = (content, fromVoice = false) => {
    const trimmed = content.trim();
    if (!trimmed || !online || busy) return;
    speakNextReplyRef.current = fromVoice;
    ws.current.send(JSON.stringify({ text: trimmed }));
    setMessages((m) => [...m, { who: "You", text: trimmed }]);
    setBusy(true);
  };

  const send = () => {
    sendMessage(text, false);
    setText("");
  };

  const answer = (approved) => {
    ws.current.send(JSON.stringify({ approved }));
    setRequest(null);
  };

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
        recognition.continuous = false;

        let latestTranscript = "";
        let fellBack = false;

        recognition.onresult = (event) => {
          let combined = "";
          for (let i = 0; i < event.results.length; i++) {
            combined += event.results[i][0].transcript;
          }
          latestTranscript = combined.trim();
          setText(latestTranscript);
        };

        recognition.onerror = (event) => {
          if (event.error === "network" || event.error === "service-not-allowed") {
            fellBack = true;
            recognitionRef.current = null;
            setRecording(false);
            startMediaRecorder();
          }
        };

        recognition.onend = () => {
          if (fellBack) return;
          recognitionRef.current = null;
          setRecording(false);
          if (latestTranscript) {
            setText("");
            sendMessage(latestTranscript, true);
          }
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

  return (
    <main className="app">
      <audio ref={audioRef} hidden />
      <header className="header">
        <h2>
          {assistantName} {online ? "🟢" : "🔴"}
        </h2>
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
          🔊 Voice reply
        </label>
      </header>

      <section className="messages">
        {messages.map((m, i) => (
          <div key={i} className={`msg ${m.who === "You" ? "you" : "jessi"}`}>
            <div className="msg-who">{m.who === "You" ? "You" : assistantName}</div>
            {m.text && <div>{m.text}</div>}
            {m.image && <img src={m.image} alt="Laptop screenshot" />}
          </div>
        ))}

        {request && (
          <div className="permission-box">
            <b>Permission: {request.tool}</b>
            <pre>{JSON.stringify(request.input, null, 2)}</pre>
            <div className="permission-actions">
              <button className="btn btn-approve" onClick={() => answer(true)}>
                Approve
              </button>
              <button className="btn btn-deny" onClick={() => answer(false)}>
                Deny
              </button>
            </div>
          </div>
        )}

        {recording && <p className="status-note">Listening...</p>}
        {transcribing && <p className="status-note">Transcribing...</p>}
        {busy && !request && <p className="status-note">Thinking...</p>}
        <div ref={endRef} />
      </section>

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
