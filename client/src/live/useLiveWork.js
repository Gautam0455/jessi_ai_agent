import { useCallback, useReducer } from "react";

export function formatBytes(bytes) {
  if (bytes === undefined || bytes === null || Number.isNaN(Number(bytes))) return "";
  const val = Number(bytes);
  if (val === 0) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  const idx = Math.min(units.length - 1, Math.floor(Math.log(val) / Math.log(1024)));
  const scaled = val / 1024 ** idx;
  return `${scaled >= 10 || idx === 0 ? Math.round(scaled) : scaled.toFixed(1)} ${units[idx]}`;
}

const initialState = {
  planId: null,
  currentPath: "",
  breadcrumb: [],
  drives: [],
  activeDrive: "",
  entries: [],
  cursorTarget: null,
  steps: [],
  pendingApproval: null,
  deletedPaths: [],
  toast: null,
  uiFrame: null,
  uiActions: [],
};

function reducer(state, action) {
  switch (action.type) {
    case "RESET":
      return initialState;

    case "CLEAR_APPROVAL":
      return { ...state, pendingApproval: null };

    case "CLEAR_TOAST":
      return { ...state, toast: null };

    case "LIVE_STEP": {
      const ev = action.payload;
      const isNewPlan = Boolean(ev.plan_id && state.planId && ev.plan_id !== state.planId);
      const base = isNewPlan
        ? {
            ...initialState,
            drives: state.drives,
          }
        : state;

      const idx = base.steps.findIndex((s) => s.step_index === ev.step_index);
      const stepItem = {
        step_index: ev.step_index,
        total_steps: ev.total_steps,
        action: ev.action,
        path: ev.path,
        status: ev.status,
        message: ev.message,
      };
      const nextSteps =
        idx >= 0
          ? base.steps.map((s, i) => (i === idx ? stepItem : s))
          : [...base.steps, stepItem].sort((a, b) => a.step_index - b.step_index);

      return {
        ...base,
        planId: ev.plan_id || base.planId,
        steps: nextSteps,
      };
    }

    case "LIVE_LISTING": {
      const ev = action.payload;
      return {
        ...state,
        currentPath: ev.path || state.currentPath,
        breadcrumb: Array.isArray(ev.breadcrumb) ? ev.breadcrumb : state.breadcrumb,
        drives: Array.isArray(ev.drives) ? ev.drives : state.drives,
        activeDrive: ev.active_drive || state.activeDrive,
        entries: Array.isArray(ev.entries) ? ev.entries : [],
      };
    }

    case "LIVE_CURSOR": {
      const ev = action.payload;
      const targetLower = (ev.target || "").toLowerCase();
      return {
        ...state,
        currentPath: ev.path || state.currentPath,
        cursorTarget: ev.target || null,
        entries: state.entries.map((entry) => ({
          ...entry,
          highlight: Boolean(targetLower && entry.name.toLowerCase() === targetLower),
        })),
      };
    }

    case "LIVE_DELETED": {
      const ev = action.payload;
      const deletedPath = ev.path || "";
      const deletedName = deletedPath.split(/[\\/]/).filter(Boolean).pop() || "";
      const toastText =
        ev.mode === "permanent" ? "Permanently deleted" : "Moved to Recycle Bin";
      return {
        ...state,
        deletedPaths: [...state.deletedPaths, { path: deletedPath, name: deletedName, mode: ev.mode }],
        toast: { text: `${toastText}: ${deletedName || deletedPath}`, mode: ev.mode },
        entries: state.entries.map((entry) =>
          deletedName && entry.name.toLowerCase() === deletedName.toLowerCase()
            ? { ...entry, deleting: true }
            : entry
        ),
      };
    }

    case "PERMISSION_REQUEST":
      return { ...state, pendingApproval: action.payload };

    case "UI_FRAME":
      return { ...state, uiFrame: action.payload };

    case "UI_ACTION": {
      const ev = action.payload;
      const idx = state.uiActions.findIndex((a) => a.step === ev.step);
      const next =
        idx >= 0
          ? state.uiActions.map((a, i) => (i === idx ? ev : a))
          : [...state.uiActions, ev].sort((a, b) => a.step - b.step);
      return { ...state, uiActions: next };
    }

    default:
      return state;
  }
}

export function useLiveWork() {
  const [live, dispatch] = useReducer(reducer, initialState);

  const handleLiveEvent = useCallback((data) => {
    if (!data || !data.type) return false;
    switch (data.type) {
      case "live_step":
        dispatch({ type: "LIVE_STEP", payload: data });
        return true;
      case "live_listing":
        dispatch({ type: "LIVE_LISTING", payload: data });
        return true;
      case "live_cursor":
        dispatch({ type: "LIVE_CURSOR", payload: data });
        return true;
      case "live_deleted":
        dispatch({ type: "LIVE_DELETED", payload: data });
        return true;
      case "permission_request":
        dispatch({ type: "PERMISSION_REQUEST", payload: data });
        return true;
      case "ui_frame":
        dispatch({ type: "UI_FRAME", payload: data });
        return true;
      case "ui_action":
        dispatch({ type: "UI_ACTION", payload: data });
        return true;
      default:
        return false;
    }
  }, []);

  const clearPendingApproval = useCallback(() => {
    dispatch({ type: "CLEAR_APPROVAL" });
  }, []);

  const clearToast = useCallback(() => {
    dispatch({ type: "CLEAR_TOAST" });
  }, []);

  const resetLive = useCallback(() => {
    dispatch({ type: "RESET" });
  }, []);

  return {
    live,
    handleLiveEvent,
    clearPendingApproval,
    clearToast,
    resetLive,
  };
}
