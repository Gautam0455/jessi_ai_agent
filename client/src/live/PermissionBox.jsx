import { formatBytes } from "./useLiveWork";

export default function PermissionBox({ request, onAnswer }) {
  if (!request) return null;
  const info = request.input || {};
  const isFilePreview = request.tool === "fs_plan" || info.is_dir !== undefined;
  const isUiAction = String(request.tool || "").startsWith("ui_");

  return (
    <div className={`permission-box ${request.critical ? "critical" : ""}`}>
      <b>
        {request.critical
          ? `⚠️ Approval Required: ${request.tool}`
          : `Permission: ${request.tool}`}
      </b>
      {request.reason && <p className="permission-reason">{request.reason}</p>}

      {isFilePreview ? (
        <div className="permission-preview">
          <div>
            <span className="preview-label">Item:</span>{" "}
            <strong>
              {info.is_dir ? "📁" : "📄"} {info.name || info.path}
            </strong>
          </div>
          <div>
            <span className="preview-label">Type:</span>{" "}
            {info.is_dir ? "Folder" : "File"}
            {!info.is_dir && info.size !== undefined ? ` (${formatBytes(info.size)})` : ""}
          </div>
          {info.path && (
            <div>
              <span className="preview-label">Path:</span> <code>{info.path}</code>
            </div>
          )}
          {info.mode && (
            <div>
              <span className="preview-label">Delete mode:</span>{" "}
              <span className={`mode-pill ${info.mode}`}>
                {info.mode === "permanent" ? "Permanent (cannot undo)" : "Recycle Bin"}
              </span>
            </div>
          )}
        </div>
      ) : isUiAction ? (
        <div className="permission-preview">
          <div>
            <span className="preview-label">Action:</span>{" "}
            <code>{info.action || request.tool}</code>
          </div>
          {(info.target || info.name || info.text) && (
            <div>
              <span className="preview-label">Target:</span>{" "}
              <strong>{info.target || info.name || info.text}</strong>
              {info.control_type ? ` (${info.control_type})` : ""}
            </div>
          )}
          {info.window && (
            <div>
              <span className="preview-label">Window:</span> <strong>{info.window}</strong>
            </div>
          )}
        </div>
      ) : (
        <pre>{JSON.stringify(request.input, null, 2)}</pre>
      )}

      <div className="permission-actions">
        <button type="button" className="btn btn-approve" onClick={() => onAnswer(true)}>
          Approve
        </button>
        <button type="button" className="btn btn-deny" onClick={() => onAnswer(false)}>
          Deny
        </button>
      </div>
    </div>
  );
}
