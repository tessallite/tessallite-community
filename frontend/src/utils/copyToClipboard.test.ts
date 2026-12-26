// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import { copyToClipboard } from "./copyToClipboard";

const originalClipboard = Object.getOwnPropertyDescriptor(navigator, "clipboard");
const originalExecCommand = Object.getOwnPropertyDescriptor(document, "execCommand");

function restoreClipboardApis() {
  if (originalClipboard) {
    Object.defineProperty(navigator, "clipboard", originalClipboard);
  } else {
    Reflect.deleteProperty(navigator, "clipboard");
  }
  if (originalExecCommand) {
    Object.defineProperty(document, "execCommand", originalExecCommand);
  } else {
    Reflect.deleteProperty(document, "execCommand");
  }
}

afterEach(() => {
  restoreClipboardApis();
  document.body.innerHTML = "";
  vi.restoreAllMocks();
});

describe("copyToClipboard", () => {
  it("uses navigator.clipboard.writeText when available in a secure context", async () => {
    const writeText = vi.fn<(text: string) => Promise<void>>().mockResolvedValue(undefined);
    const execCommand = vi.fn(() => true);
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: { writeText },
    });
    Object.defineProperty(document, "execCommand", {
      configurable: true,
      value: execCommand,
    });

    await expect(copyToClipboard("curl https://app.example.com/query-router/api/v1/execute")).resolves.toBe(
      true,
    );
    expect(writeText).toHaveBeenCalledWith(
      "curl https://app.example.com/query-router/api/v1/execute",
    );
    expect(execCommand).not.toHaveBeenCalled();
  });

  it("falls back to document.execCommand when navigator.clipboard is unavailable on HTTP origins", async () => {
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: undefined,
    });
    const trigger = document.createElement("button");
    document.body.appendChild(trigger);
    trigger.focus();

    let copiedText = "";
    const execCommand = vi.fn((command: string) => {
      expect(command).toBe("copy");
      const active = document.activeElement as HTMLTextAreaElement | null;
      expect(active?.tagName).toBe("TEXTAREA");
      copiedText = active?.value ?? "";
      return true;
    });
    Object.defineProperty(document, "execCommand", {
      configurable: true,
      value: execCommand,
    });

    const payload = '{"TESSALLITE_URL": "http://cleo:3000"}';
    await expect(copyToClipboard(payload)).resolves.toBe(true);
    expect(execCommand).toHaveBeenCalledOnce();
    expect(copiedText).toBe(payload);
    expect(document.querySelector("textarea")).toBeNull();
    expect(document.activeElement).toBe(trigger);
  });

  it("falls back to document.execCommand when navigator.clipboard.writeText rejects", async () => {
    const writeText = vi
      .fn<(text: string) => Promise<void>>()
      .mockRejectedValue(new Error("NotAllowedError"));
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: { writeText },
    });

    let copiedText = "";
    const execCommand = vi.fn(() => {
      copiedText = (document.activeElement as HTMLTextAreaElement | null)?.value ?? "";
      return true;
    });
    Object.defineProperty(document, "execCommand", {
      configurable: true,
      value: execCommand,
    });

    await expect(copyToClipboard("SELECT 1")).resolves.toBe(true);
    expect(writeText).toHaveBeenCalledWith("SELECT 1");
    expect(execCommand).toHaveBeenCalledWith("copy");
    expect(copiedText).toBe("SELECT 1");
    expect(document.querySelector("textarea")).toBeNull();
  });

  it("returns false and cleans up when both Clipboard API and execCommand fail or are absent", async () => {
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: undefined,
    });
    Object.defineProperty(document, "execCommand", {
      configurable: true,
      value: vi.fn(() => false),
    });

    await expect(copyToClipboard("SELECT 1")).resolves.toBe(false);
    expect(document.querySelector("textarea")).toBeNull();

    Object.defineProperty(document, "execCommand", {
      configurable: true,
      value: vi.fn(() => {
        throw new Error("blocked");
      }),
    });

    await expect(copyToClipboard("SELECT 1")).resolves.toBe(false);
    expect(document.querySelector("textarea")).toBeNull();

    Reflect.deleteProperty(document, "execCommand");
    await expect(copyToClipboard("SELECT 1")).resolves.toBe(false);
  });
});
