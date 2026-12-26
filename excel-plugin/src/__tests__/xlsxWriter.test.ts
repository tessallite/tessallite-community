import { gzipSync } from "node:zlib";
import { describe, expect, it } from "vitest";
import { buildXlsx, WorkbookLimitError } from "../utils/xlsxWriter";

// Read the central directory as a ZIP consumer would, including its offsets
// and checksums. The workbook uses stored (uncompressed) XML parts.
function workbookParts(bytes: Uint8Array) {
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  const word = (offset: number) => view.getUint16(offset, true);
  const dword = (offset: number) => view.getUint32(offset, true);
  const decoder = new TextDecoder();
  const end = bytes.length - 22;
  const parts = new Map<string, Document>();
  let offset = dword(end + 16);
  for (let i = 0; i < word(end + 10); i++) {
    const nameLength = word(offset + 28);
    const name = decoder.decode(bytes.subarray(offset + 46, offset + 46 + nameLength));
    const local = dword(offset + 42);
    const start = local + 30 + word(local + 26) + word(local + 28);
    const content = bytes.slice(start, start + dword(offset + 24));
    // The gzip trailer provides an independent CRC even on Node 20.
    const gzip = gzipSync(content);
    expect(gzip.readUInt32LE(gzip.length - 8)).toBe(dword(offset + 16));
    const xml = new DOMParser().parseFromString(decoder.decode(content), "application/xml");
    expect(xml.querySelector("parsererror")).toBeNull();
    parts.set(name, xml);
    offset += 46 + nameLength + word(offset + 30) + word(offset + 32);
  }
  return parts;
}

describe("Save as Excel", () => {
  it("keeps NULL absent and empty text present, with readable cells and a valid tab name", () => {
    const parts = workbookParts(buildXlsx(["member", "value"], [
      { member: null, value: 0 }, { member: "", value: false }, { member: "A\uFFFF&\uFFFEB" },
    ], { sheetName: "'Revenue for 'Acme'?" }));
    expect(parts.get("xl/workbook.xml")?.querySelector("sheet")?.getAttribute("name")).toBe("Revenue for 'Acme");
    const sheet = parts.get("xl/worksheets/sheet1.xml")!;
    expect(sheet.querySelector('[r="A2"]')).toBeNull();
    expect(sheet.querySelector('[r="A3"][t="inlineStr"] t')?.textContent).toBe("");
    expect(sheet.querySelector('[r="A4"] t')?.textContent).toBe("A&B");
    expect(sheet.querySelector('[r="B2"] v')?.textContent).toBe("0");
    expect(sheet.querySelector('[r="B3"][t="b"] v')?.textContent).toBe("0");
  });

  it("avoids reserved sheet names and refuses oversized values without truncating them", () => {
    const value = "x".repeat(32_767);
    const parts = workbookParts(buildXlsx(["text"], [{ text: value }], { sheetName: "hIsToRy" }));
    expect(parts.get("xl/workbook.xml")?.querySelector("sheet")?.getAttribute("name")).toBe("Data");
    expect(parts.get("xl/worksheets/sheet1.xml")?.querySelector('[r="A2"] t')?.textContent).toBe(value);
    expect(() => buildXlsx(["text"], [{ text: value + "x" }])).toThrow(WorkbookLimitError);
  });
});
