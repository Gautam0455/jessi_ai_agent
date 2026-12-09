const STEP_ICONS = {
  pending: "○",
  running: "⏳",
  waiting_approval: "🛡️",
  done: "✅",
  denied: "🚫",
  error: "❌",
};

export default function StepTimeline({ steps, title = "Completed Steps" }) {
  if (!steps || steps.length === 0) return null;

  return (
    <div className="step-timeline">
      <div className="step-timeline-title">{title}</div>
      <div className="step-timeline-list">
        {steps.map((step) => (
          <div key={step.step_index} className={`step-row ${step.status}`}>
            <span className={`step-icon ${step.status === "running" ? "spin" : ""}`}>
              {STEP_ICONS[step.status] || "•"}
            </span>
            <div className="step-content">
              <div className="step-action-line">
                <span className="step-badge">{step.action}</span>
                <span className="step-msg">{step.message}</span>
              </div>
              {step.path && <div className="step-path">{step.path}</div>}
            </div>
          </div>
        ))}
      </div>
    </div>
  );
}
