import PermissionBox from "./PermissionBox";
import StepTimeline from "./StepTimeline";
import { formatBytes } from "./useLiveWork";

export default function LiveExplorer({
  live,
  busy,
  assistantName,
  isMini = false,
  onAnswer,
  onDismissToast,
}) {
  const {
    currentPath,
    breadcrumb,
    drives,
    activeDrive,
    entries,
    cursorTarget,
    steps,
    pendingApproval,
    deletedPaths,
    toast,
  } = live;

  const activeStep =
    steps.find((s) => s.status === "running" || s.status === "waiting_approval") ||
    steps[steps.length - 1];

  if (isMini) {
    return (
      <div className="live-mini-card">
        {breadcrumb.length > 0 && (
          <div className="live-breadcrumb mini">
            {breadcrumb.map((part, idx) => (
              <span key={`${part}-${idx}`} className="crumb-wrap">
                {idx > 0 && <span className="crumb-sep">›</span>}
                <span className="crumb-chip">{part}</span>
              </span>
            ))}
          </div>
        )}
        {activeStep && (
          <div className={`step-row ${activeStep.status}`}>
            <span className="step-badge">{activeStep.action}</span>
            <span className="step-msg">{activeStep.message}</span>
          </div>
        )}
        {toast && (
          <div className={`live-toast ${toast.mode}`} onClick={onDismissToast}>
            {toast.text}
          </div>
        )}
        <PermissionBox request={pendingApproval} onAnswer={onAnswer} />
      </div>
    );
  }

  return (
    <div className="live-explorer-shell">
      {toast && (
        <div className={`live-toast ${toast.mode}`} onClick={onDismissToast} role="status">
          <span>{toast.mode === "permanent" ? "🗑️" : "♻️"}</span>
          <span>{toast.text}</span>
        </div>
      )}

      <div className="live-explorer-header">
        <div className="live-breadcrumb" title={currentPath}>
          <span className="crumb-root-icon">🖥️</span>
          {breadcrumb.length === 0 ? (
            <span className="crumb-placeholder">Waiting for drive / folder command...</span>
          ) : (
            breadcrumb.map((part, idx) => (
              <span key={`${part}-${idx}`} className="crumb-wrap">
                {idx > 0 && <span className="crumb-sep">›</span>}
                <span className="crumb-chip">{part}</span>
              </span>
            ))
          )}
        </div>
        {cursorTarget && (
          <div className="cursor-pill">
            Target: <strong>{cursorTarget}</strong>
          </div>
        )}
      </div>

      <div className="live-explorer-body">
        <aside className="drives-sidebar" aria-label="Drives">
          <div className="sidebar-title">Drives</div>
          {drives.length === 0 ? (
            <div className="drive-empty">—</div>
          ) : (
            drives.map((drv) => {
              const isActive =
                activeDrive && drv.toLowerCase() === activeDrive.toLowerCase();
              return (
                <div key={drv} className={`drive-item ${isActive ? "active" : ""}`}>
                  <span>💾</span>
                  <span>{drv}</span>
                </div>
              );
            })
          )}
        </aside>

        <div className="explorer-stage">
          {entries.length === 0 ? (
            <div className="explorer-empty">
              {currentPath
                ? "This folder is empty."
                : `Send a file or folder command to watch ${assistantName} browse and execute live.`}
            </div>
          ) : (
            <div className="fm-grid">
              {entries.map((entry) => {
                const isTargeted =
                  entry.highlight ||
                  (cursorTarget &&
                    entry.name.toLowerCase() === cursorTarget.toLowerCase());
                const wasDeleted =
                  entry.deleting ||
                  deletedPaths.some(
                    (d) =>
                      d.name &&
                      d.name.toLowerCase() === entry.name.toLowerCase() &&
                      currentPath &&
                      d.path.toLowerCase().startsWith(currentPath.toLowerCase())
                  );
                return (
                  <div
                    key={entry.name}
                    className={`fm-entry ${isTargeted ? "cursor-focus" : ""} ${
                      wasDeleted ? "deleting" : ""
                    }`}
                  >
                    <div className="fm-entry-top">
                      <span className="fm-icon">{entry.is_dir ? "📁" : "📄"}</span>
                      <span className="fm-name" title={entry.name}>
                        {entry.name}
                      </span>
                      {isTargeted && !wasDeleted && (
                        <span className="fm-cursor-tag">SELECTED</span>
                      )}
                    </div>
                    <div className="fm-meta">
                      <span>{entry.is_dir ? "Folder" : formatBytes(entry.size)}</span>
                      {entry.modified && <span>{entry.modified.replace("T", " ")}</span>}
                    </div>
                  </div>
                );
              })}
            </div>
          )}

          {pendingApproval && (
            <div className="explorer-approval-overlay">
              <PermissionBox request={pendingApproval} onAnswer={onAnswer} />
            </div>
          )}
        </div>
      </div>

      <StepTimeline
        steps={steps}
        title={busy ? `${assistantName} • Working live...` : "Completed Steps"}
      />
    </div>
  );
}
