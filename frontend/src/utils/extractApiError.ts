type AxiosLikeError = {
  isAxiosError?: boolean;
  response?: {
    status?: number;
    data?: {
      detail?:
        | string
        | Array<{ msg?: string; loc?: unknown[] }>
        | { message?: string; error?: string; code?: string; errors?: unknown };
    };
  };
  message?: string;
};

export function extractApiError(err: unknown, fallback: string): string {
  const e = err as AxiosLikeError;
  const detail = e?.response?.data?.detail;
  if (typeof detail === "string" && detail.trim()) return detail;
  if (Array.isArray(detail)) {
    const messages = detail.map((item) => item?.msg).filter((msg) => typeof msg === "string" && msg.trim());
    if (messages.length) return messages.join("; ");
  } else if (detail && typeof detail === "object" && typeof detail.message === "string" && detail.message.trim()) {
    return detail.message;
  }
  // Ecosystem importers (dbt, Cube, AtScale) refuse a file with
  // {"detail": {"errors": ["<file>.<field> ..."]}}: keep each diagnostic, in
  // server order. An explicit detail.message above takes precedence.
  if (detail && typeof detail === "object" && "errors" in detail && Array.isArray(detail.errors)) {
    const messages = detail.errors.filter(
      (value): value is string => typeof value === "string" && value.trim().length > 0,
    );
    if (messages.length > 0) return messages.join("; ");
  }
  if (e?.response || e?.isAxiosError) {
    const status = e.response?.status;
    return status ? `${fallback} (${status})` : fallback;
  }
  return typeof e?.message === "string" && e.message.trim() && e.message !== "Network Error"
    ? e.message : fallback;
}

export function extractApiErrorCode(err: unknown): string | undefined {
  const detail = (err as AxiosLikeError)?.response?.data?.detail;
  if (detail && typeof detail === "object" && "code" in detail && typeof detail.code === "string") {
    return detail.code;
  }
  return undefined;
}
