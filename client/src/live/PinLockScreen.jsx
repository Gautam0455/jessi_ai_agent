import { useState } from "react";

export default function PinLockScreen({ assistantName = "Jessi", onUnlocked }) {
  const [pin, setPin] = useState("");
  const [error, setError] = useState("");
  const [submitting, setSubmitting] = useState(false);

  const handleSubmit = async (e) => {
    e.preventDefault();
    const trimmed = pin.trim();
    if (!trimmed || submitting) return;
    setSubmitting(true);
    setError("");
    try {
      const res = await fetch("/auth/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ pin: trimmed }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        setError(data.detail || "Invalid PIN. Please try again.");
        setPin("");
        return;
      }
      setPin("");
      onUnlocked?.();
    } catch {
      setError("Could not reach server. Check your Tailscale connection.");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="pin-lock-screen">
      <form className="pin-lock-card" onSubmit={handleSubmit}>
        <div className="pin-lock-badge">🔒</div>
        <h2 className="pin-lock-title">{assistantName} Remote Access</h2>
        <p className="pin-lock-subtitle">
          Enter your Mobile Access PIN to unlock laptop control.
        </p>
        <input
          type="password"
          inputMode="numeric"
          autoComplete="one-time-code"
          autoFocus
          className="pin-lock-input"
          placeholder="Enter PIN"
          value={pin}
          onChange={(e) => setPin(e.target.value)}
          disabled={submitting}
        />
        {error && <div className="pin-lock-error">{error}</div>}
        <button
          type="submit"
          className="pin-lock-btn"
          disabled={submitting || !pin.trim()}
        >
          {submitting ? "Verifying..." : "Unlock"}
        </button>
      </form>
    </div>
  );
}
