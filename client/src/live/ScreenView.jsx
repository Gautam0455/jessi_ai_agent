import PermissionBox from "./PermissionBox";

const UI_STEP_ICONS = {
  running: "⏳",
  done: "✅",
  denied: "🚫",
  blocked: "⛔",
  error: "❌",
};

export default function ScreenView({
  uiFrame,
  uiActions,
  busy,
  assistantName,
  isMini = false,
  pendingApproval,
  onAnswer,
}) {
  const actions = Array.isArray(uiActions) ? uiActions : [];
  const showDebugPreview = Boolean(uiFrame?.debug_preview && uiFrame?.url);
  const pointer = uiFrame?.pointer || null;
  const imgW = uiFrame?.image_w || 1280;
  const imgH = uiFrame?.image_h || 720;

  if (isMini) {
    const recentActions = actions.slice(-4);
    return (
      <div className="screen-mini-card">
        {showDebugPreview && (
          <div className="screen-stage mini">
            <img src={uiFrame.url} alt="Debug UI preview" className="screen-img" />
            {pointer && pointer.x != null && pointer.y != null && (
              <svg
                className="screen-overlay"
                viewBox={`0 0 ${imgW} ${imgH}`}
                preserveAspectRatio="none"
              >
                <circle cx={pointer.x} cy={pointer.y} r="18" className="pointer-ring" />
                <circle cx={pointer.x} cy={pointer.y} r="5" className="pointer-dot" />
              </svg>
            )}
          </div>
        )}

        {recentActions.length > 0 && (
          <div className="step-timeline-list">
            {recentActions.map((act) => (
              <div key={act.step} className={`step-row ${act.status}`}>
                <span className={`step-icon ${act.status === "running" ? "spin" : ""}`}>
                  {UI_STEP_ICONS[act.status] || "•"}
                </span>
                <div className="step-content">
                  <div className="step-action-line">
                    <span className="step-badge">{act.action}</span>
                    <span className="step-msg">{act.message || act.target}</span>
                  </div>
                </div>
              </div>
            ))}
          </div>
        )}

        <PermissionBox request={pendingApproval} onAnswer={onAnswer} />
      </div>
    );
  }

  return (
    <div className="screen-view-shell">
      {showDebugPreview && (
        <div className="screen-stage">
          <img src={uiFrame.url} alt="Debug UI preview" className="screen-img" />
          {pointer && pointer.x != null && pointer.y != null && (
            <svg
              className="screen-overlay"
              viewBox={`0 0 ${imgW} ${imgH}`}
              preserveAspectRatio="none"
            >
              <circle cx={pointer.x} cy={pointer.y} r="22" className="pointer-ring" />
              <circle cx={pointer.x} cy={pointer.y} r="6" className="pointer-dot" />
            </svg>
          )}
        </div>
      )}

      {actions.length > 0 && (
        <div className="step-timeline">
          <div className="step-timeline-title">
            {busy ? `${assistantName} • Working live...` : "Desktop Steps"}
          </div>
          <div className="step-timeline-list">
            {actions.map((act) => (
              <div key={act.step} className={`step-row ${act.status}`}>
                <span className={`step-icon ${act.status === "running" ? "spin" : ""}`}>
                  {UI_STEP_ICONS[act.status] || "•"}
                </span>
                <div className="step-content">
                  <div className="step-action-line">
                    <span className="step-badge">{act.action}</span>
                    <span className="step-msg">{act.message || act.target}</span>
                  </div>
                </div>
              </div>
            ))}
          </div>
        </div>
      )}

      {pendingApproval && (
        <div className="explorer-approval-overlay">
          <PermissionBox request={pendingApproval} onAnswer={onAnswer} />
        </div>
      )}
    </div>
  );
}
