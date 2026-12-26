import { useState } from "react";
import { useNavigate } from "react-router-dom";
import { Alert, IconButton, ListItemIcon, ListItemText, Menu, MenuItem, Snackbar } from "@mui/material";
import AccountCircleIcon from "@mui/icons-material/AccountCircle";
import { useT } from "../i18n";
import { safeLocalGet } from "../utils/safeLocalStorage";
import { authApi } from "../api/client";
import { clearSession } from "../api/auth";
import { useModelEditorStore } from "../store/useModelEditorStore";
import ChangePasswordDialog from "./ChangePasswordDialog";
import { useConfirm } from "./Confirm";

/**
 * The account button and menu of the app bar (access tokens,
 * welcome tour, log out). The app shell and the compact Model Builder header
 * both render this one component.
 *
 * "Log out" ends this browser session; the sign-in page reports a sign-out
 * the server has not confirmed. "Sign out everywhere" stays on the page until
 * the server answers: it leaves only once every session has ended, and
 * otherwise reports that the other sessions may still be open.
 */
export default function AccountMenuButton({ menuItem = false }: { menuItem?: boolean }) {
  const navigate = useNavigate();
  const t = useT();
  const confirm = useConfirm();
  const role = safeLocalGet("user_role", "");
  const isSystemAdmin = role === "system_admin";
  const [changing, setChanging] = useState(false);
  const [anchorEl, setAnchorEl] = useState<null | HTMLElement>(null);
  const [everywhere, setEverywhere] = useState<"idle" | "pending" | "failed">("idle");

  function handleMenuClose() {
    setAnchorEl(null);
  }

  async function mayLeave(): Promise<boolean> {
    handleMenuClose();
    if (!useModelEditorStore.getState().isDirty) return true;
    return confirm({
      title: t("unsavedChanges.leaveTitle"),
      message: t("unsavedChanges.leaveMessage"),
      confirmLabel: t("unsavedChanges.leaveLabel"),
      destructive: false,
    });
  }

  function leaveSession(state?: { signedOutEverywhere: true }) {
    clearSession();
    // Unmount protected observers before cache-removal notifications can render
    // them again with data retained by the previous session's observers.
    navigate("/login", { replace: true, flushSync: true, state });
  }

  async function handleLogout() {
    if (!(await mayLeave())) return;
    void authApi.logout();
    leaveSession();
  }

  async function handleLogoutAll() {
    if (!(await mayLeave())) return;
    setEverywhere("pending");
    try {
      await authApi.logoutAll();
    } catch {
      setEverywhere("failed");
      return;
    }
    leaveSession({ signedOutEverywhere: true });
  }

  return (
    <>
      {menuItem ? (
        <MenuItem
          aria-label={t("nav.aria.accountMenu")}
          aria-controls="menu-appbar"
          aria-haspopup="menu"
          aria-expanded={Boolean(anchorEl) ? "true" : "false"}
          onClick={(e) => setAnchorEl(e.currentTarget)}
        >
          <ListItemIcon><AccountCircleIcon fontSize="small" /></ListItemIcon>
          <ListItemText>{t("nav.aria.accountMenu")}</ListItemText>
        </MenuItem>
      ) : (
        <IconButton
          size="large"
          edge="end"
          aria-label={t("nav.aria.accountMenu")}
          aria-controls="menu-appbar"
          aria-haspopup="true"
          onClick={(e) => setAnchorEl(e.currentTarget)}
          color="inherit"
        >
          <AccountCircleIcon />
        </IconButton>
      )}
      <Menu
        id="menu-appbar"
        anchorEl={anchorEl}
        anchorOrigin={{
          vertical: "bottom",
          horizontal: "right",
        }}
        keepMounted
        transformOrigin={{
          vertical: "top",
          horizontal: "right",
        }}
        open={Boolean(anchorEl)}
        onClose={handleMenuClose}
      >
        {role === "tenant_admin" && (
          <MenuItem onClick={() => { handleMenuClose(); navigate("/admin/settings"); }}>
            {t("admin.tenantSettings")}
          </MenuItem>
        )}
        {!isSystemAdmin && (
          <MenuItem onClick={async () => { if (await mayLeave()) setChanging(true); }} disabled={everywhere === "pending"}>{t("passwordChange.title")}</MenuItem>
        )}
        {!isSystemAdmin && (
          <MenuItem
            onClick={() => { handleMenuClose(); navigate("/account/tokens"); }}
          >
            {t("nav.accessTokens")}
          </MenuItem>
        )}
        <MenuItem onClick={() => { handleMenuClose(); navigate("/welcome"); }}>
          {t("nav.welcomeTour")}
        </MenuItem>
        <MenuItem onClick={handleLogout} disabled={everywhere === "pending"}>{t("nav.logout")}</MenuItem>
        <MenuItem onClick={handleLogoutAll} disabled={everywhere === "pending"}>{t("nav.logoutAll")}</MenuItem>
      </Menu>
      <Snackbar open={everywhere !== "idle"} anchorOrigin={{ vertical: "bottom", horizontal: "center" }}>
        {everywhere === "failed" ? (
          <Alert severity="error" onClose={() => setEverywhere("idle")}>
            {t("nav.logoutAllFailed")}
          </Alert>
        ) : (
          <Alert severity="info">{t("nav.logoutAllPending")}</Alert>
        )}
      </Snackbar>
      {changing && <ChangePasswordDialog onClose={() => setChanging(false)} />}
    </>
  );
}
