import type { AxiosResponse } from "axios";

function blobText(blob: Blob): Promise<string> {
  if (typeof blob.text === "function") return blob.text();
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result ?? ""));
    reader.onerror = () => reject(reader.error);
    reader.readAsText(blob);
  });
}

/**
 * A download requested with `responseType: "blob"` also receives its error
 * body as a Blob, so the server's `detail` is unreadable to the screen that
 * shows the failure. Replace a JSON error body with the parsed object; any
 * other body is left as it is.
 */
export async function decodeBlobErrorBody(response: AxiosResponse | undefined): Promise<void> {
  if (!response || typeof Blob === "undefined" || !(response.data instanceof Blob)) return;
  try {
    response.data = JSON.parse(await blobText(response.data));
  } catch {
    // Not JSON (or unreadable): the screen falls back to its generic message.
  }
}
