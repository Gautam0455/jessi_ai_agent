import { useEffect, useRef, useState } from "react";
import "./trading.css";

const MODE_LABELS = {
  paper: "Paper",
  manual_live: "Manual Live",
  auto: "Auto",
};

function wsUrl(path) {
  const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
  return `${proto}//${window.location.host}${path}`;
}

export default function TradingTab() {
  const [subTab, setSubTab] = useState("chat");
  const [status, setStatus] = useState({
    mode: "paper",
    kill_switch: false,
    kill_reason: "",
    watchlist: ["NIFTY"],
    max_watchlist: 10,
    feed_status: "disconnected",
    broker: "angel_one",
    instrument_focus: "NIFTY 50 Options",
    step_limit: 5,
    stage: "step1_shell",
  });
  const [messages, setMessages] = useState([]);
  const [steps, setSteps] = useState([]);
  const [alerts, setAlerts] = useState([]);
  const [livePrices, setLivePrices] = useState({});
  const [marketOpen, setMarketOpen] = useState(null);
  const [reports, setReports] = useState([]);
  const [newsItems, setNewsItems] = useState([]);
  const [newsLoading, setNewsLoading] = useState(false);
  const [netInfo, setNetInfo] = useState(null);
  const [scannerInfo, setScannerInfo] = useState(null);
  const [scanning, setScanning] = useState(false);
  const [analysisCard, setAnalysisCard] = useState(null);
  const [analyzeTf, setAnalyzeTf] = useState("15m");
  const [analyzing, setAnalyzing] = useState(false);
  const [journalData, setJournalData] = useState({ funds: null, trades: [], review: null });
  const [btStrategy, setBtStrategy] = useState("sma_crossover");
  const [btTf, setBtTf] = useState("1d");
  const [btResult, setBtResult] = useState(null);
  const [btLoading, setBtLoading] = useState(false);
  const [input, setInput] = useState("");
  const [wsOnline, setWsOnline] = useState(false);
  const [liveOnline, setLiveOnline] = useState(false);
  const [busy, setBusy] = useState(false);
  const [pendingApproval, setPendingApproval] = useState(null);
  const [modeConfirm, setModeConfirm] = useState(null);
  const [resetConfirm, setResetConfirm] = useState(false);
  const [notice, setNotice] = useState("");
  const chatWsRef = useRef(null);
  const liveWsRef = useRef(null);
  const endRef = useRef(null);

  useEffect(() => {
    endRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages, steps, pendingApproval, subTab]);

  useEffect(() => {
    fetch("/trading/status")
      .then((r) => (r.ok ? r.json() : null))
      .then((d) => d && setStatus((s) => ({ ...s, ...d })))
      .catch(() => {});
    fetch("/trading/history?limit=40")
      .then((r) => (r.ok ? r.json() : null))
      .then((d) => {
        if (d?.messages) {
          setMessages(
            d.messages.map((m) => ({
              who: m.role === "user" ? "You" : "Trading",
              text: m.content,
            }))
          );
        }
      })
      .catch(() => {});
  }, []);

  useEffect(() => {
    let closed = false;
    let timer = null;
    const connect = () => {
      if (closed) return;
      const ws = new WebSocket(wsUrl("/ws/trading"));
      chatWsRef.current = ws;
      ws.onopen = () => setWsOnline(true);
      ws.onclose = () => {
        setWsOnline(false);
        setBusy(false);
        if (!closed) timer = setTimeout(connect, 2000);
      };
      ws.onmessage = (ev) => {
        let data;
        try {
          data = JSON.parse(ev.data);
        } catch {
          return;
        }
        if (data.type === "status" || data.type === "kill_switch") {
          const { type: _t, ...rest } = data;
          setStatus((s) => ({ ...s, ...rest }));
          return;
        }
        if (data.type === "turn_start") {
          setBusy(true);
          setSteps([]);
          return;
        }
        if (data.type === "user_message") {
          setMessages((m) => [...m, { who: "You", text: data.text }]);
          return;
        }
        if (data.type === "step") {
          setSteps((prev) => [...prev.slice(-14), data]);
          return;
        }
        if (data.type === "chart_analysis") {
          setAnalysisCard(data);
          return;
        }
        if (data.type === "permission_request") {
          setPendingApproval(data);
          return;
        }
        if (data.type === "approval_resolved") {
          setPendingApproval(null);
          return;
        }
        if (data.type === "message") {
          setBusy(false);
          setPendingApproval(null);
          setMessages((m) => [...m, { who: "Trading", text: data.text }]);
        }
      };
    };
    connect();
    return () => {
      closed = true;
      if (timer) clearTimeout(timer);
      chatWsRef.current?.close();
    };
  }, []);

  useEffect(() => {
    let closed = false;
    let timer = null;
    const connectLive = () => {
      if (closed) return;
      const ws = new WebSocket(wsUrl("/ws/live"));
      liveWsRef.current = ws;
      ws.onopen = () => setLiveOnline(true);
      ws.onclose = () => {
        setLiveOnline(false);
        if (!closed) timer = setTimeout(connectLive, 2500);
      };
      ws.onmessage = (ev) => {
        let data;
        try {
          data = JSON.parse(ev.data);
        } catch {
          return;
        }
        if (data.type === "status" || data.type === "kill_switch") {
          const { type: _t, ...rest } = data;
          setStatus((s) => ({ ...s, ...rest }));
          if (typeof data.market_open === "boolean") setMarketOpen(data.market_open);
          if (data.last_prices) setLivePrices((p) => ({ ...p, ...data.last_prices }));
          return;
        }
        if (data.type === "tick" && data.symbol) {
          setLivePrices((p) => ({ ...p, [data.symbol]: data.ltp }));
          setStatus((s) => ({ ...s, feed_status: "connected" }));
          return;
        }
        if (data.type === "alert") {
          setAlerts((prev) => [data, ...prev].slice(0, 30));
          return;
        }
        if (data.type === "report_card") {
          setReports((prev) => [data, ...prev].slice(0, 20));
          return;
        }
        if (data.type === "chart_analysis") {
          setAnalysisCard(data);
        }
      };
    };
    connectLive();
    return () => {
      closed = true;
      if (timer) clearTimeout(timer);
      liveWsRef.current?.close();
    };
  }, []);

  const sendMessage = () => {
    const clean = input.trim();
    if (!clean || !chatWsRef.current || chatWsRef.current.readyState !== 1) return;
    setMessages((m) => [...m, { who: "You", text: clean }]);
    chatWsRef.current.send(JSON.stringify({ text: clean }));
    setInput("");
  };

  const answerApproval = (approved) => {
    if (!chatWsRef.current || chatWsRef.current.readyState !== 1) return;
    chatWsRef.current.send(JSON.stringify({ approved }));
    setPendingApproval(null);
  };

  const requestModeChange = async (targetMode, confirmed = false) => {
    setNotice("");
    if ((targetMode === "manual_live" || targetMode === "auto") && !confirmed) {
      setModeConfirm(targetMode);
      return;
    }
    try {
      const res = await fetch("/trading/mode", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ mode: targetMode, confirmed }),
      });
      const data = await res.json();
      if (!res.ok) {
        setNotice(data.detail || "Mode change failed");
      } else if (data.status) {
        setStatus((s) => ({ ...s, ...data.status }));
        setNotice(data.message || `Mode: ${targetMode}`);
      }
    } catch {
      setNotice("Server unreachable.");
    } finally {
      setModeConfirm(null);
    }
  };

  const triggerKill = async () => {
    setNotice("");
    try {
      const res = await fetch("/kill", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ reason: "Manual kill switch button" }),
      });
      const data = await res.json();
      if (data.status) setStatus((s) => ({ ...s, ...data.status }));
      setNotice("KILL SWITCH ACTIVATED — Auto stopped, mode reset to Paper.");
    } catch {
      setNotice("Kill switch request failed!");
    }
  };

  const resetKill = async () => {
    try {
      const res = await fetch("/trading/kill/reset", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ confirmed: true }),
      });
      const data = await res.json();
      if (res.ok && data.status) {
        setStatus((s) => ({ ...s, ...data.status }));
        setNotice("Kill switch cleared (mode stays Paper).");
      } else {
        setNotice(data.detail || "Reset failed.");
      }
    } catch {
      setNotice("Reset request failed.");
    } finally {
      setResetConfirm(false);
    }
  };

  const checkNetworkIp = async () => {
    try {
      const r = await fetch("/trading/network/ip");
      if (r.ok) {
        const d = await r.json();
        setNetInfo(d);
      }
    } catch {
      setNotice("Could not check current public IP.");
    }
  };

  useEffect(() => {
    checkNetworkIp();
  }, []);

  const copyOrderTicket = async (setup) => {
    if (!setup) return;
    const ticket = [
      `SYMBOL: ${setup.symbol} (${setup.timeframe})`,
      `BIAS: ${setup.direction || setup.trend}`,
      `ENTRY: ${setup.entry}`,
      `STOP-LOSS: ${setup.stop_loss}`,
      `TARGET: ${setup.target}`,
      `R:R: ${setup.risk_reward}`,
      `QTY (1% risk): ${setup.qty_at_1pct_risk}`,
      `WHY: ${setup.why}`,
    ].join("\n");
    try {
      await navigator.clipboard.writeText(ticket);
      setNotice(`Copied ${setup.symbol} ticket — paste/place manually in Angel One app!`);
    } catch {
      setNotice("Copy failed — read values directly from the card.");
    }
  };

  const logOptionATrade = async (setup) => {
    if (!setup) return;
    const side = String(setup.direction || "").toUpperCase().includes("SHORT") ? "SELL" : "BUY";
    try {
      const r = await fetch("/trading/manual/log", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          symbol: setup.symbol,
          side,
          entry: Number(setup.entry),
          stop_loss: Number(setup.stop_loss),
          target: setup.target ? Number(setup.target) : null,
          qty: Number(setup.qty_at_1pct_risk || 1),
          strategy: "manual_option_a",
          reason: String(setup.setup_idea || "").slice(0, 200),
        }),
      });
      const d = await r.json();
      if (!r.ok) setNotice(d.detail || "Manual log failed.");
      else setNotice(`Logged Option A trade #${d.trade_id} in live_trades journal!`);
    } catch {
      setNotice("Manual log request failed.");
    }
  };

  const loadNews = async () => {
    try {
      const r = await fetch("/trading/news?limit=20");
      if (r.ok) {
        const d = await r.json();
        setNewsItems(d.news || []);
        if (d.scanner) setScannerInfo(d.scanner);
      }
    } catch {
      setNotice("Could not load market news.");
    }
  };

  const refreshNewsNow = async () => {
    setNewsLoading(true);
    setNotice("");
    try {
      const r = await fetch("/trading/news/refresh", { method: "POST" });
      const d = await r.json();
      if (d.news) setNewsItems(d.news);
      setNotice(`News updated: +${d.added || 0} new (${d.high_impact_added || 0} HIGH impact).`);
    } catch {
      setNotice("News refresh failed.");
    } finally {
      setNewsLoading(false);
    }
  };

  const loadReports = async () => {
    try {
      const r = await fetch("/trading/reports?limit=20");
      if (r.ok) {
        const d = await r.json();
        setReports(d.reports || []);
        setScannerInfo(d.scanner || null);
      }
    } catch {
      setNotice("Could not load reports.");
    }
  };

  useEffect(() => {
    if (subTab === "alerts") {
      loadNews();
      loadReports();
    }
  }, [subTab]);

  const runScanNow = async () => {
    setScanning(true);
    setNotice("");
    try {
      const r = await fetch("/trading/scan?timeframe=1d&use_llm=true", { method: "POST" });
      const d = await r.json();
      if (!r.ok) setNotice(d.detail || "Scan failed.");
      else {
        setNotice(`Scan done: ${d.count} report(s) saved.`);
        loadReports();
      }
    } catch {
      setNotice("Scan request failed.");
    } finally {
      setScanning(false);
    }
  };

  const loadJournal = async () => {
    try {
      const [jr, rv] = await Promise.all([
        fetch("/trading/journal?mode=paper&limit=30").then((r) => (r.ok ? r.json() : null)),
        fetch("/trading/journal/review?mode=paper&days=7").then((r) => (r.ok ? r.json() : null)),
      ]);
      setJournalData({
        funds: jr?.funds || null,
        trades: jr?.trades || [],
        review: rv || null,
      });
    } catch {
      setNotice("Could not load paper journal.");
    }
  };

  useEffect(() => {
    if (subTab === "journal") {
      loadJournal();
    }
  }, [subTab]);

  const closePaperTrade = async (tradeId) => {
    try {
      const res = await fetch("/trading/paper/close", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ trade_id: tradeId }),
      });
      const data = await res.json();
      if (!res.ok) setNotice(data.detail || "Close failed.");
      else {
        setNotice(`Closed paper trade #${tradeId}.`);
        loadJournal();
      }
    } catch {
      setNotice("Close request failed.");
    }
  };

  const runBacktestUI = async () => {
    setBtLoading(true);
    setNotice("");
    try {
      const sym = status.watchlist[0] || "NIFTY";
      const res = await fetch(
        `/trading/backtest?symbol=${encodeURIComponent(sym)}&strategy=${encodeURIComponent(btStrategy)}&timeframe=${encodeURIComponent(btTf)}`
      );
      const data = await res.json();
      setBtResult(data);
    } catch {
      setNotice("Backtest request failed.");
    } finally {
      setBtLoading(false);
    }
  };

  const toggleLiveFeed = async () => {
    const endpoint = status.feed_status === "connected" || status.feed_status === "connecting"
      ? "/trading/live/stop"
      : "/trading/live/start";
    try {
      const r = await fetch(endpoint, { method: "POST" });
      const d = await r.json();
      if (d.status) {
        setStatus((s) => ({ ...s, feed_status: d.status.feed_status }));
        if (typeof d.status.market_open === "boolean") setMarketOpen(d.status.market_open);
      }
      if (d.message) setNotice(d.message);
    } catch {
      setNotice("Live feed toggle failed.");
    }
  };

  const runAnalyze = async (symbol = "NIFTY", tf = analyzeTf) => {
    setAnalyzing(true);
    setNotice("");
    try {
      const res = await fetch(
        `/trading/analyze?symbol=${encodeURIComponent(symbol)}&timeframe=${encodeURIComponent(tf)}&chart=true`
      );
      const data = await res.json();
      if (!res.ok) {
        setNotice(data.detail || "Analysis failed.");
      } else {
        setAnalysisCard(data);
        setSubTab("watchlist");
      }
    } catch {
      setNotice("Analysis request failed.");
    } finally {
      setAnalyzing(false);
    }
  };

  const feedBadgeClass =
    status.feed_status === "connected"
      ? "ok"
      : status.feed_status === "stale"
        ? "stale"
        : "";

  return (
    <section className="trading-shell">
      <button
        type="button"
        className={`trading-kill-btn ${status.kill_switch ? "killed" : ""}`}
        onClick={() => (status.kill_switch ? setResetConfirm(true) : triggerKill())}
      >
        {status.kill_switch
          ? "⛔ KILL SWITCH ACTIVE — TAP TO RE-ENABLE"
          : "🛑 KILL SWITCH (STOP ALL)"}
      </button>

      <div className="trading-topbar">
        <div className="trading-brand">
          <span>📈 NIFTY 50 Options</span>
          <span className={`trading-badge ${wsOnline ? "ok" : ""}`}>
            WS {wsOnline ? "ON" : "OFF"}
          </span>
          <span className={`trading-badge ${liveOnline ? "ok" : ""}`}>
            LIVE {liveOnline ? "ON" : "OFF"}
          </span>
        </div>
        <div style={{ display: "flex", gap: 6, alignItems: "center", flexWrap: "wrap" }}>
          <span className="trading-badge ok" title="Analysis, Charts, Alerts & Manual Order Tickets always work on any Wi-Fi">
            OPT-A READY
          </span>
          <button
            type="button"
            className={`trading-badge ${netInfo?.ip_match && netInfo?.option_b_creds_ready ? "ok" : "stale"}`}
            style={{ border: "none", cursor: "pointer" }}
            onClick={checkNetworkIp}
            title={netInfo?.advice || "Tap to check current public IPv4 for Angel One SmartAPI"}
          >
            {netInfo?.ip_match && netInfo?.option_b_creds_ready
              ? `OPT-B IP OK`
              : netInfo?.current_ip && netInfo?.whitelisted_ip && !netInfo?.ip_match
                ? `IP CHANGED`
                : `OPT-B SETUP`}
          </button>
          {marketOpen !== null && (
            <span className={`trading-badge ${marketOpen ? "ok" : ""}`}>
              {marketOpen ? "NSE OPEN" : "NSE CLOSED"}
            </span>
          )}
          <span className={`trading-badge ${feedBadgeClass}`}>
            {status.feed_status === "stale"
              ? "FEED STALE"
              : status.feed_status === "connected"
                ? "FEED LIVE"
                : status.feed_status === "connecting"
                  ? "CONNECTING"
                  : "FEED IDLE"}
          </span>
        </div>
      </div>
      {netInfo?.advice && (netInfo?.whitelisted_ip || !netInfo?.option_b_creds_ready) && (
        <p className="trading-note">
          {netInfo.current_ip ? `IP: ${netInfo.current_ip} · ` : ""}
          {netInfo.advice}
        </p>
      )}

      <div className="trading-mode-row">
        {["paper", "manual_live", "auto"].map((m) => (
          <button
            key={m}
            type="button"
            className={`trading-mode-btn ${m} ${status.mode === m ? "active" : ""}`}
            onClick={() => requestModeChange(m, false)}
          >
            {MODE_LABELS[m]}
          </button>
        ))}
      </div>

      {resetConfirm && (
        <div className="trading-card danger">
          <strong>Re-enable after Kill Switch?</strong>
          <p className="trading-note">
            Mode will stay <b>Paper</b>. You must confirm again before Live/Auto.
          </p>
          <div className="trading-card-actions">
            <button type="button" className="trading-btn-ok" onClick={resetKill}>
              Confirm Re-enable
            </button>
            <button
              type="button"
              className="trading-btn-cancel"
              onClick={() => setResetConfirm(false)}
            >
              Cancel
            </button>
          </div>
        </div>
      )}

      {modeConfirm && (
        <div className="trading-card warn">
          <strong>Switch mode to {MODE_LABELS[modeConfirm]}?</strong>
          <p className="trading-note">
            Broker: Angel One SmartAPI · Scope: {status.instrument_focus} · Restart always resets to Paper.
          </p>
          {status.risk_limits && (
            <p className="trading-note" style={{ marginTop: 6, color: "#fde68a" }}>
              Active <code>risk.py</code> limits: Max Amt <b>₹{status.risk_limits.max_amount_per_trade}</b> ·
              Max Qty <b>{status.risk_limits.max_qty}</b> · Daily Loss <b>₹{status.risk_limits.max_loss_per_day}</b> ·
              Orders/day <b>{status.risk_limits.max_orders_per_day}</b> · Positions <b>{status.risk_limits.max_open_positions}</b> ·
              F&O Options <b>{status.risk_limits.allow_options_fno ? "ON" : "OFF"}</b> ·
              Market Hours Only <b>{status.risk_limits.market_hours_only ? "ON" : "OFF"}</b> ·
              Mandatory SL <b>ON</b>
            </p>
          )}
          <div className="trading-card-actions">
            <button
              type="button"
              className="trading-btn-ok"
              onClick={() => requestModeChange(modeConfirm, true)}
            >
              Confirm {MODE_LABELS[modeConfirm]}
            </button>
            <button
              type="button"
              className="trading-btn-cancel"
              onClick={() => setModeConfirm(null)}
            >
              Cancel
            </button>
          </div>
        </div>
      )}

      {notice && <p className="trading-note">{notice}</p>}

      <div className="trading-subtabs">
        {[
          ["chat", "Chat"],
          ["watchlist", "Watchlist"],
          ["alerts", "Alerts"],
          ["journal", "Journal"],
        ].map(([id, label]) => (
          <button
            key={id}
            type="button"
            className={`trading-subtab ${subTab === id ? "active" : ""}`}
            onClick={() => setSubTab(id)}
          >
            {label}
          </button>
        ))}
      </div>

      <div className="trading-body">
        {subTab === "chat" && (
          <>
            {messages.length === 0 && (
              <p className="trading-note">
                Isolated Trading chat (own history, own <code>trading_chat</code> memory,
                step limit {status.step_limit}). Markets are uncertain — nothing is guaranteed.
              </p>
            )}
            {messages.map((m, idx) => (
              <div
                key={idx}
                className={`trading-msg ${m.who === "You" ? "user" : "assistant"}`}
              >
                <div className="trading-msg-who">{m.who}</div>
                <div>{m.text}</div>
              </div>
            ))}
            {steps.map((s, idx) => (
              <div key={idx} className="trading-step-chip">
                {s.status === "done" ? "✅" : s.status === "denied" ? "🚫" : s.status === "error" ? "❌" : "⏳"}{" "}
                <b>{s.tool}</b>: {s.result || "running..."}
              </div>
            ))}
            {pendingApproval && (
              <div className={`trading-card ${pendingApproval.tool === "live_order" ? "danger" : "warn"}`}>
                <strong>
                  {pendingApproval.tool === "live_order"
                    ? "⚠️ LIVE ORDER APPROVAL (Angel One)"
                    : `Approval needed: ${pendingApproval.tool}`}
                </strong>
                {pendingApproval.tool === "live_order" ? (
                  <p className="trading-note" style={{ marginTop: 6, color: "#fee2e2" }}>
                    <b>{pendingApproval.input?.side} {pendingApproval.input?.qty} {pendingApproval.input?.symbol}</b>{" "}
                    ({pendingApproval.input?.exchange} · {pendingApproval.input?.order_type})<br />
                    Price: <b>{pendingApproval.input?.price ?? "MARKET"}</b> · Approx: <b>₹{pendingApproval.input?.approx_amount}</b><br />
                    Stop-loss: <b>{pendingApproval.input?.stop_loss}</b> · Target: <b>{pendingApproval.input?.target ?? "—"}</b><br />
                    Est. Charges: <b>₹{pendingApproval.input?.est_charges}</b>
                  </p>
                ) : (
                  <pre style={{ margin: "6px 0 0", whiteSpace: "pre-wrap", fontSize: 12 }}>
                    {JSON.stringify(pendingApproval.input, null, 2)}
                  </pre>
                )}
                <div className="trading-card-actions">
                  <button
                    type="button"
                    className="trading-btn-ok"
                    onClick={() => answerApproval(true)}
                  >
                    {pendingApproval.tool === "live_order" ? "Approve LIVE Order" : "Approve"}
                  </button>
                  <button
                    type="button"
                    className="trading-btn-cancel"
                    onClick={() => answerApproval(false)}
                  >
                    Deny
                  </button>
                </div>
              </div>
            )}
            {busy && !pendingApproval && <p className="trading-note">Thinking...</p>}
            <div ref={endRef} />
          </>
        )}

        {subTab === "watchlist" && (
          <>
            <div className="trading-card">
              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
                <strong>Watchlist ({status.watchlist.length}/{status.max_watchlist})</strong>
                <div style={{ display: "flex", gap: 6 }}>
                  {["5m", "15m", "1h", "1d"].map((tf) => (
                    <button
                      key={tf}
                      type="button"
                      className={`trading-subtab ${analyzeTf === tf ? "active" : ""}`}
                      style={{ padding: "4px 8px" }}
                      onClick={() => setAnalyzeTf(tf)}
                    >
                      {tf}
                    </button>
                  ))}
                </div>
              </div>
              <p className="trading-note">
                Tap a symbol to load delayed OHLCV indicators, patterns & candlestick chart PNG.
              </p>
              <div className="trading-wl-list">
                {status.watchlist.map((sym) => (
                  <button
                    key={sym}
                    type="button"
                    className="trading-wl-pill"
                    style={{ cursor: "pointer" }}
                    onClick={() => runAnalyze(sym, analyzeTf)}
                    disabled={analyzing}
                  >
                    📊 {sym}
                    {livePrices[sym] !== undefined ? ` · ${livePrices[sym]}` : ""}
                  </button>
                ))}
              </div>
              <div style={{ marginTop: 8 }}>
                <button
                  type="button"
                  className="trading-subtab"
                  style={{ padding: "5px 10px" }}
                  onClick={toggleLiveFeed}
                >
                  {status.feed_status === "connected" || status.feed_status === "connecting"
                    ? "Stop Live Feed"
                    : "Start Angel One Feed"}
                </button>
              </div>
              {analyzing && <p className="trading-note" style={{ marginTop: 8 }}>Analyzing & rendering chart...</p>}
            </div>

            {analysisCard && (
              <div className="trading-card">
                <strong>
                  {analysisCard.symbol} · {analysisCard.timeframe} · {String(analysisCard.trend || "").toUpperCase()}
                </strong>
                <p className="trading-note" style={{ marginTop: 4 }}>
                  Close: <b>{analysisCard.last_close}</b> · RSI(14): <b>{analysisCard.rsi_14 ?? "—"}</b> ·
                  ATR(14): <b>{analysisCard.atr_14 ?? "—"}</b> ·
                  EMA20: <b>{analysisCard.ema?.["20"] ?? "—"}</b>
                </p>
                <p className="trading-note" style={{ marginTop: 4 }}>
                  S: {(analysisCard.levels?.support || []).join(", ") || "—"} | R:{" "}
                  {(analysisCard.levels?.resistance || []).join(", ") || "—"}
                </p>
                {analysisCard.breakout?.signal && analysisCard.breakout.signal !== "none" && (
                  <p className="trading-note" style={{ marginTop: 4, color: "#fbbf24" }}>
                    Breakout: {analysisCard.breakout.signal} @ {analysisCard.breakout.level} (vol_confirmed:{" "}
                    {String(analysisCard.breakout.volume_confirmed)})
                  </p>
                )}
                {((analysisCard.patterns?.candlestick?.length || 0) + (analysisCard.patterns?.chart?.length || 0)) > 0 && (
                  <p className="trading-note" style={{ marginTop: 4 }}>
                    Patterns:{" "}
                    {[
                      ...(analysisCard.patterns?.candlestick || []).map((p) => `${p.name} (${p.bias})`),
                      ...(analysisCard.patterns?.chart || []).map((p) => `${p.name} (${p.bias})`),
                    ].join(", ")}
                  </p>
                )}
                {analysisCard.chart_url && (
                  <img
                    src={analysisCard.chart_url}
                    alt={`${analysisCard.symbol} chart`}
                    style={{ width: "100%", borderRadius: 10, marginTop: 10, border: "1px solid #334155" }}
                  />
                )}
                <p className="trading-note" style={{ marginTop: 6 }}>
                  Source: {analysisCard.data_source || "delayed"} · Markets are uncertain; nothing is guaranteed.
                </p>
              </div>
            )}
          </>
        )}

        {subTab === "alerts" && (
          <>
            <div className="trading-card">
              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
                <strong>📰 Daily Big Market News</strong>
                <button
                  type="button"
                  className="trading-send-btn"
                  style={{ padding: "5px 10px", fontSize: 12 }}
                  onClick={refreshNewsNow}
                  disabled={newsLoading}
                >
                  {newsLoading ? "Checking..." : "Refresh News"}
                </button>
              </div>
              <p className="trading-note" style={{ marginTop: 4 }}>
                Auto-check: {scannerInfo?.news_schedule || "08:45 IST Mon-Fri"} (runs first on startup too)
                {scannerInfo?.news_next_run ? ` · Next: ${scannerInfo.news_next_run.slice(0, 16)}` : ""}
              </p>
              {newsItems.length === 0 ? (
                <p className="trading-note" style={{ marginTop: 6 }}>
                  No news cached yet. Tap <b>Refresh News</b> to pull latest NIFTY/RBI/SEBI/macro headlines.
                </p>
              ) : (
                <div style={{ display: "flex", flexDirection: "column", gap: 6, marginTop: 8 }}>
                  {newsItems.slice(0, 8).map((n) => (
                    <div
                      key={n.id}
                      style={{
                        borderTop: "1px solid #1e293b",
                        paddingTop: 6,
                        display: "flex",
                        flexDirection: "column",
                        gap: 2,
                      }}
                    >
                      <div style={{ display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap" }}>
                        <span className={`trading-badge ${n.impact === "HIGH" ? "stale" : n.impact === "MEDIUM" ? "ok" : ""}`}>
                          {n.impact}
                        </span>
                        <span className="trading-note" style={{ fontSize: 11 }}>{n.source}</span>
                      </div>
                      {n.link ? (
                        <a
                          href={n.link}
                          target="_blank"
                          rel="noreferrer"
                          style={{ color: "#e2e8f0", fontSize: 12, textDecoration: "none" }}
                        >
                          {n.title}
                        </a>
                      ) : (
                        <span style={{ color: "#e2e8f0", fontSize: 12 }}>{n.title}</span>
                      )}
                    </div>
                  ))}
                </div>
              )}
            </div>

            <div className="trading-card">
              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
                <strong>Alerts & Daily Reports</strong>
                <button
                  type="button"
                  className="trading-send-btn"
                  style={{ padding: "6px 12px", fontSize: 12 }}
                  onClick={runScanNow}
                  disabled={scanning}
                >
                  {scanning ? "Scanning..." : "Scan Watchlist Now"}
                </button>
              </div>
              <p className="trading-note" style={{ marginTop: 4 }}>
                Scheduler: {scannerInfo?.schedule || "15:45 IST Mon-Fri"} ·{" "}
                {scannerInfo?.running ? "ACTIVE" : "IDLE"}
                {scannerInfo?.next_run ? ` · Next: ${scannerInfo.next_run.slice(0, 16)}` : ""}
              </p>
            </div>

            {alerts.map((a, i) => (
              <div key={`a-${i}`} className="trading-card warn">
                <strong>⚡ {a.title || "Live Alert"}</strong>
                <p className="trading-note">{a.message || JSON.stringify(a)}</p>
              </div>
            ))}

            {reports.length === 0 ? (
              <div className="trading-card">
                <p className="trading-note">
                  No stored reports yet. Tap <b>Scan Watchlist Now</b> to generate a daily report card with chart.
                </p>
              </div>
            ) : (
              reports.map((rep, idx) => (
                <div key={rep.id || idx} className="trading-card">
                  <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8 }}>
                    <strong>
                      {rep.symbol} · {rep.timeframe} · {String(rep.trend || "").toUpperCase()}
                    </strong>
                    <span className={`trading-badge ${rep.llm_used ? "ok" : ""}`}>
                      {rep.llm_used ? "LLM EXPLAINED" : "CODE-ONLY"}
                    </span>
                  </div>
                  {rep.chart_url && (
                    <img
                      src={rep.chart_url}
                      alt={`${rep.symbol} report chart`}
                      style={{ width: "100%", borderRadius: 10, marginTop: 8, border: "1px solid #334155" }}
                    />
                  )}
                  <pre style={{ margin: "8px 0 0", whiteSpace: "pre-wrap", fontSize: 12, lineHeight: 1.45, color: "#e2e8f0" }}>
                    {rep.report_text}
                  </pre>
                  {rep.setup && (
                    <div className="trading-card-actions">
                      <button
                        type="button"
                        className="trading-btn-cancel"
                        onClick={() => copyOrderTicket(rep.setup)}
                      >
                        📋 Copy Ticket (Option A)
                      </button>
                      <button
                        type="button"
                        className="trading-btn-ok"
                        onClick={() => logOptionATrade(rep.setup)}
                      >
                        ✅ Log Placed Manually
                      </button>
                    </div>
                  )}
                  {rep.created_at && (
                    <p className="trading-note" style={{ marginTop: 6 }}>{rep.created_at}</p>
                  )}
                </div>
              ))
            )}
          </>
        )}

        {subTab === "journal" && (
          <>
            {journalData.funds && (
              <div className="trading-card">
                <strong>Paper Funds</strong>
                <p className="trading-note" style={{ marginTop: 4 }}>
                  Equity: <b>₹{journalData.funds.equity}</b> · Available:{" "}
                  <b>₹{journalData.funds.available_capital}</b> · Realized PnL:{" "}
                  <b>₹{journalData.funds.realized_pnl}</b> · Open: <b>{journalData.funds.open_count}</b>
                </p>
              </div>
            )}

            {journalData.review && (
              <div className="trading-card">
                <strong>Weekly Review ({journalData.review.days}d · Paper)</strong>
                <p className="trading-note" style={{ marginTop: 4 }}>
                  Trades: <b>{journalData.review.total_trades}</b> (Closed: {journalData.review.closed_trades}) ·
                  Win Rate: <b>{journalData.review.win_rate_pct}%</b> ·
                  Avg R: <b>{journalData.review.avg_r}</b> ·
                  Charges: <b>₹{journalData.review.total_charges}</b>
                </p>
                {(journalData.review.mistakes || []).length > 0 && (
                  <p className="trading-note" style={{ marginTop: 4, color: "#fbbf24" }}>
                    Flags: {journalData.review.mistakes.join(" | ")}
                  </p>
                )}
              </div>
            )}

            <div className="trading-card">
              <strong>Backtest Runner ({status.watchlist[0] || "NIFTY"})</strong>
              <div style={{ display: "flex", gap: 6, marginTop: 8, flexWrap: "wrap" }}>
                {["sma_crossover", "rsi_mean_reversion", "range_breakout"].map((s) => (
                  <button
                    key={s}
                    type="button"
                    className={`trading-subtab ${btStrategy === s ? "active" : ""}`}
                    onClick={() => setBtStrategy(s)}
                  >
                    {s}
                  </button>
                ))}
                {["15m", "1h", "1d"].map((tf) => (
                  <button
                    key={tf}
                    type="button"
                    className={`trading-subtab ${btTf === tf ? "active" : ""}`}
                    style={{ padding: "4px 8px" }}
                    onClick={() => setBtTf(tf)}
                  >
                    {tf}
                  </button>
                ))}
                <button
                  type="button"
                  className="trading-send-btn"
                  style={{ padding: "6px 12px", fontSize: 12 }}
                  onClick={runBacktestUI}
                  disabled={btLoading}
                >
                  {btLoading ? "Running..." : "Run Backtest"}
                </button>
              </div>
              {btResult && !btResult.error && (
                <div style={{ marginTop: 8 }}>
                  <span className={`trading-badge ${btResult.approved_for_auto ? "ok" : "stale"}`}>
                    {btResult.approved_for_auto ? "APPROVED FOR AUTO" : "NOT APPROVED FOR AUTO"}
                  </span>
                  <p className="trading-note" style={{ marginTop: 4 }}>
                    Full: {btResult.full.trades_count} trades · WR {btResult.full.win_rate_pct}% ·
                    Avg R {btResult.full.avg_r} · MaxDD {btResult.full.max_drawdown_pct}% ·
                    CAGR {btResult.full.cagr_pct}% · B&H {btResult.full.buy_and_hold_pct}%
                  </p>
                  <p className="trading-note" style={{ marginTop: 2 }}>
                    OOS: {btResult.out_of_sample.trades_count} trades · Avg R {btResult.out_of_sample.avg_r} ·
                    MaxDD {btResult.out_of_sample.max_drawdown_pct}%
                  </p>
                  <p className="trading-note" style={{ marginTop: 2 }}>{btResult.approval_notes}</p>
                </div>
              )}
              {btResult?.error && <p className="trading-note" style={{ marginTop: 6 }}>{btResult.error}</p>}
            </div>

            <div className="trading-card">
              <strong>Paper Trades ({journalData.trades.length})</strong>
              {journalData.trades.length === 0 ? (
                <p className="trading-note" style={{ marginTop: 4 }}>
                  No paper trades yet. Ask Trading chat to place a simulated paper order (e.g. "Paper BUY 1 NIFTY stop_loss ...").
                </p>
              ) : (
                <div style={{ display: "flex", flexDirection: "column", gap: 6, marginTop: 8 }}>
                  {journalData.trades.map((t) => (
                    <div
                      key={t.id}
                      style={{
                        display: "flex",
                        justifyContent: "space-between",
                        alignItems: "center",
                        gap: 8,
                        borderTop: "1px solid #1e293b",
                        paddingTop: 6,
                      }}
                    >
                      <div className="trading-note">
                        <b>#{t.id} {t.side} {t.qty} {t.symbol}</b> @ {t.entry} (SL {t.stop}) ·{" "}
                        {t.status}
                        {t.status === "CLOSED" ? ` · Exit ${t.exit_price} · PnL ₹${t.result_pnl} (${t.result_r}R)` : ""}
                      </div>
                      {t.status === "OPEN" && (
                        <button
                          type="button"
                          className="trading-btn-cancel"
                          style={{ flex: "0 0 auto", padding: "4px 10px", fontSize: 11 }}
                          onClick={() => closePaperTrade(t.id)}
                        >
                          Close
                        </button>
                      )}
                    </div>
                  ))}
                </div>
              )}
            </div>
          </>
        )}
      </div>

      {subTab === "chat" && (
        <div className="trading-input-row">
          <input
            value={input}
            onChange={(e) => setInput(e.target.value)}
            onKeyDown={(e) => e.key === "Enter" && sendMessage()}
            placeholder="Ask Trading (e.g. status check, watchlist, yaad rakh...)"
          />
          <button
            type="button"
            className="trading-send-btn"
            onClick={sendMessage}
            disabled={!wsOnline || busy}
          >
            Send
          </button>
        </div>
      )}
    </section>
  );
}
