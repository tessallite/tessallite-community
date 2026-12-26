import { useState } from "react";
import { Alert } from "@mui/material";
import { useT } from "../i18n";

export function useLogExport() {
  const t = useT();
  const [notice, setNotice] = useState<"error" | "warning" | null>(null);
  const [pending, setPending] = useState(false);

  async function download(filename: string, fetchCsv: () => Promise<{ blob: Blob; truncated: boolean }>) {
    setPending(true);
    setNotice(null);
    try {
      const { blob, truncated } = await fetchCsv();
      const url = URL.createObjectURL(blob);
      try {
        const link = document.createElement("a");
        link.href = url;
        link.download = filename;
        link.click();
      } finally {
        URL.revokeObjectURL(url);
      }
      if (truncated) setNotice("warning");
    } catch {
      setNotice("error");
    } finally {
      setPending(false);
    }
  }

  return {
    download,
    pending,
    notice: notice && (
      <Alert severity={notice} onClose={() => setNotice(null)}>
        {t(notice === "error" ? "auditLog.exportFailed" : "auditLog.exportTruncated")}
      </Alert>
    ),
  };
}
