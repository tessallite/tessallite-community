// Router state stays in the current history entry. Only an identity-provider
// round trip needs to carry the destination across a document navigation.
const ssoReturnKey = "ssoReturn";

export type SignInReturn = { path: string; tenant: string | null };

export function destination(target: SignInReturn | null, tenant: string | null) {
  const path = target?.path;
  return target?.tenant === tenant && typeof path === "string" && /^\/(?![\/\\])/.test(path)
    && !/[\r\n\t]/.test(path) ? path : "/";
}

export function saveSsoReturn(target: SignInReturn | null) {
  try {
    if (target) sessionStorage.setItem(ssoReturnKey, JSON.stringify(target));
    else sessionStorage.removeItem(ssoReturnKey);
  } catch {
    // Storage restrictions must not prevent authentication.
  }
}

export function readSsoReturn(): SignInReturn | null {
  try {
    return JSON.parse(sessionStorage.getItem(ssoReturnKey) ?? "null");
  } catch {
    return null;
  }
}
