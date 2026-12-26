import { useEffect } from "react";
import { useT } from "../../i18n";
import { useBlocker } from "react-router-dom";
import { useModelEditorStore } from "../../store/useModelEditorStore";
import { useConfirm } from "../Confirm";

/**
 * Mounts inside the Model Builder. While the draft holds edits that are not
 * in a saved version:
 *
 *   - Closing the browser tab fires the native confirm dialog
 *     (text controlled by the browser; modern browsers ignore custom
 *     strings for security reasons).
 *
 *   - Navigating to another React Router route opens the Tessallite
 *     ConfirmDialog. Applied edits remain in the shared server draft.
 *     This guard neither tracks nor submits pending edits in open editors.
 *
 * When the server draft is clean both guards are no-ops.
 */
export default function UnsavedChangesGuard() {
  const t = useT();
  const isDirty = useModelEditorStore((s) => s.isDirty);
  const confirm = useConfirm();

  // Native beforeunload — fires for tab close, browser back/forward to a
  // different origin, page refresh, etc.
  useEffect(() => {
    if (!isDirty) return;
    const handler = (e: BeforeUnloadEvent) => {
      // Read the store at unload time: a reload that cleared the editor in the
      // same tick runs before this effect is torn down.
      if (!useModelEditorStore.getState().isDirty) return;
      e.preventDefault();
      e.returnValue = t("unsavedChanges.nativeWarning");
      return t("unsavedChanges.nativeWarning");
    };
    window.addEventListener("beforeunload", handler);
    return () => window.removeEventListener("beforeunload", handler);
  }, [isDirty]);

  // React Router intra-app navigation — opens the Tessallite dialog.
  const blocker = useBlocker(({ currentLocation, nextLocation }) =>
    isDirty && currentLocation.pathname !== nextLocation.pathname,
  );

  useEffect(() => {
    if (blocker.state !== "blocked") return;
    let cancelled = false;
    void (async () => {
      const ok = await confirm({
        title: t("unsavedChanges.leaveTitle"),
        message: t("unsavedChanges.leaveMessage"),
        confirmLabel: t("unsavedChanges.leaveLabel"),
        destructive: false,
      });
      if (cancelled) return;
      if (ok) blocker.proceed?.();
      else blocker.reset?.();
    })();
    return () => {
      cancelled = true;
    };
  }, [blocker, confirm]);

  return null;
}
