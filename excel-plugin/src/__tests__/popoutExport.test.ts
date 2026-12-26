import { Blob } from "node:buffer";
import { afterEach, describe, expect, it, vi } from "vitest";
import { spreadsheetMemberRows } from "@tessallite/shared-ui/utils/spreadsheetLiteral";
import { excelDateText } from "../utils/excelDates";
import { copyTableToClipboard, serialiseSvg, toCsv, toTsv } from "../utils/popoutExport";

describe("chart picture export", () => {
  afterEach(() => vi.restoreAllMocks());

  it("Bug-19490: breaks the source line between words and cuts only a word wider than the picture", () => {
    vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue({
      measureText: (text: string) => ({ width: text.length * 7 }),
    } as unknown as CanvasRenderingContext2D);
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    vi.spyOn(svg, "getBoundingClientRect").mockReturnValue({ width: 156, height: 80 } as DOMRect);

    const picture = new DOMParser().parseFromString(
      serialiseSvg(svg, "Filters: calendar_month = 3, region = West\nabcdefghijklmnopqrstuvwxyz"), "image/svg+xml",
    );

    expect([...picture.querySelectorAll("text")].map(line => line.textContent)).toEqual([
      "Filters:", "calendar_month = 3,", "region = West", "abcdefghijklmnopqrst", "uvwxyz",
    ]);
  });
});

describe("answer table exports", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("saves UTF-8 CSV with regional list and decimal separators", () => {
    const bytes = new TextEncoder().encode(toCsv(
      ["City", "Amount"], [{ City: "Zürich; Süd", Amount: "12.50" }], ["Amount"], "Source: Sales", "de-DE",
    ));
    expect(Array.from(bytes.slice(0, 3))).toEqual([239, 187, 191]);
    expect(new TextDecoder().decode(bytes)).toBe('City;Amount\r\n"Zürich; Süd";12,50\r\nSource: Sales');
  });

  it("writes formula-like CSV headers and values as literal fields", () => {
    const columns = ["=Label", "Text", "Amount"];
    const rows = [
      { "=Label": "North", Text: '=SUM(1,2)&"x"', Amount: -12.5 },
      { "=Label": "South", Text: "\r\n+1", Amount: null },
      { "=Label": "East", Text: "  ＝1+1", Amount: "-12.5" },
      { "=Label": "West; Central", Text: "'=1+1", Amount: 2 },
    ];

    expect(toCsv(columns, rows, [], undefined, "en-US")).toBe(
      [
        '\uFEFF"\t=Label",Text,Amount',
        `North,"\t=SUM(1,2)&""x""",-12.5`,
        `South,"\t\r\n+1",`,
        'East,"\t  ＝1+1","\t-12.5"',
        `"West; Central","\t'=1+1",2`,
      ].join("\r\n"),
    );
  });

  it("preserves tabs, line breaks and quotes inside literal TSV fields", () => {
    const columns = ["@Label", "Text", "Amount"];
    const rows = [
      { "@Label": "\t+1\r\n-2", Text: '"=1+1"', Amount: -12.5 },
      { "@Label": "North", Text: 'He said "yes"', Amount: 3.5 },
    ];

    expect(toTsv(columns, rows)).toBe(
      [
        "'@Label\tText\tAmount",
        `"'\t+1\r\n-2"\t"'""=1+1"""\t-12.5`,
        'North\t"He said ""yes"""\t3.5',
      ].join("\n"),
    );
  });

  it("preserves exact decimal digits in file exports and escapes nonnumeric measure text", () => {
    const columns = ["Code v2", "Amount", "constructor"];
    const rows: Record<string, unknown>[] = [
      { "Code v2": "SKU-ABC123", Amount: "-9007199254740993.1250", constructor: "West" },
      { "Code v2": "0042", Amount: "-1+2" },
      { "Code v2": "2", Amount: 2 },
      { "Code v2": "2.0", Amount: false },
      { "Code v2": "JAN1", Amount: "123E5" },
      { "Code v2": "1/2/2026", Amount: "02:30" },
      { "Code v2": "1 234,50 €", Amount: "true" },
      { "Code v2": "123-456", Amount: 12 },
    ];

    expect(toCsv(columns, rows, ["Amount"], undefined, "en-US")).toBe(
      [
        "\uFEFFCode v2,Amount,constructor",
        "SKU-ABC123,-9007199254740993.1250,West",
        '"\t0042","\t-1+2",',
        '"\t2",2,',
        '"\t2.0",false,',
        '"\tJAN1",123E5,',
        '"\t1/2/2026","\t02:30",',
        '"\t1 234,50 €","\ttrue",',
        "123-456,12,",
      ].join("\r\n"),
    );
    expect(toTsv(columns, rows, ["Amount"])).toBe(
      [
        "Code v2\tAmount\tconstructor",
        "SKU-ABC123\t-9007199254740993.1250\tWest",
        "'0042\t'-1+2\t",
        "'2\t2\t",
        "'2.0\tfalse\t",
        "'JAN1\t123E5\t",
        "'1/2/2026\t'02:30\t",
        "'1 234,50 €\t'true\t",
        "123-456\t12\t",
      ].join("\n"),
    );
  });

  it("protects dates and times while preserving impossible identifiers in both file formats", () => {
    const columns = ["2026-12-03T99:99:99+99:99", "2026-12-03T23:59:59+05:30"];
    const dates = [
      ["99-99-9999", "02/2026"],
      ["2023-02-29", "2024-02-29"],
      ["04/31/2026", "04/30/2026"],
      ["31/04/2026", "30/04/26"],
      ["2026-13", "2026-12"],
      ["13/2026", "11-53"],
      ["99-99", "29/2"],
      ["31.04.2026", "30.04.2026"],
      ["٢٠٢٣-٠٢-٢٩", "٢٠٢٤-٠٢-٢٩"],
      ["2026-02-30T12:30", "2026-02-28T12:30"],
      ["2026-12-03T24:01", "2026-12-03T24:00"],
      ["2026-12-03T24:00:00.001Z", "2026-12-03T24:00:00.000Z"],
      ["2026-12-03 12:60Z", "2026-12-03 12:59Z"],
      ["2026-12-03T12:30:60.25Z", "2026-12-03T12:30:59.25Z"],
      ["2026-12-03T12:30+2400", "2026-12-03T12:30+0530"],
      ["2026-12-03T12:30-05:60", "2026-12-03T12:30-05:59"],
      ["2026-12-03 13:30 PM", "2026-12-03 12:30 PM"],
      ["2026-12-03 00:30 a.m.", "2026-12-03 01:30 a.m."],
      ["٢٠٢٦-١٢-٠٣T١٢:٣٠+٠٥:٦٠", "٢٠٢٦-١٢-٠٣T١٢:٣٠+٠٥:٥٩"],
      ["12:30-05:60", "28:15:30"],
      ["25:30 PM", "02:30"],
      ["31 Jan 0000", "31 Jan 2026"],
      ["31 Apr 2026", "30 Apr 2026"],
      ["2026-00-01", "1900-02-29"],
      ["29-02-2100", "2.31"],
    ];
    const rows = dates.map(([identifier, date]) => ({ [columns[0]]: identifier, [columns[1]]: date }));

    expect.soft(toCsv(columns, rows, [], undefined, "en-US")).toBe([
      `\uFEFF${columns[0]},"\t${columns[1]}"`,
      ...dates.map(([identifier, date]) => `${identifier},"\t${date}"`),
    ].join("\r\n"));
    expect(toTsv(columns, rows)).toBe([
      `${columns[0]}\t'${columns[1]}`,
      ...dates.map(([identifier, date]) => `${identifier}\t'${date}`),
    ].join("\n"));
  });

  it("copies literal cells in both rich clipboard formats", async () => {
    const timestampIdentifier = "2026-12-03T25:00";
    const validTimestamp = "2026-12-03T23:59:59Z";
    const columns = ["=Label", "constructor", "Amount", timestampIdentifier];
    const markedRows = spreadsheetMemberRows([
      { "=Label": '  +1&<"x">', constructor: 'He said "yes"', Amount: "-12.5" },
      { "=Label": 2, Amount: false },
      { "=Label": 2, Amount: true },
      { "=Label": 1.0000000000000002 },
    ], [{}, {}, { "=Label": "2.0" }, { "=Label": "1.0000000000000002" }]);
    const rows = [
      ...markedRows,
      { "=Label": "2", constructor: "TRUE", [timestampIdentifier]: validTimestamp },
      { "=Label": "2.0", constructor: "Jan 01" },
      { "=Label": "-2", constructor: "'-2", [timestampIdentifier]: "1901-02-29" },
      { [timestampIdentifier]: "2026-12-03T12:30:59-05:60" },
      { "=Label": excelDateText("2026-01-05", "date"), constructor: excelDateText("2026-01-05T14:30:00.000", "timestamp"),
        // A fraction, a date before the workbook's first and a plain text stay text.
        Amount: excelDateText("2026-01-05T14:30:00.250", "timestamp") ?? excelDateText("1899-12-31", "date") ?? "x" },
    ];
    let clipboard: Record<string, Blob> = {};
    vi.stubGlobal("Blob", Blob);
    vi.stubGlobal("ClipboardItem", class {
      constructor(readonly formats: Record<string, Blob>) {}
    });
    vi.stubGlobal("navigator", {
      clipboard: {
        write: async ([item]: { formats: Record<string, Blob> }[]) => {
          clipboard = item.formats;
        },
      },
    });

    await copyTableToClipboard(columns, rows, ["Amount"], "Source: A & B");

    const html = document.createElement("template");
    html.innerHTML = await clipboard["text/html"].text();
    expect.soft(Array.from(html.content.querySelectorAll("th, td"), (cell) => cell.textContent)).toEqual([
      "'=Label", "constructor", "Amount", timestampIdentifier, `'  +1&<"x">`, 'He said "yes"', "-12.5", "",
      "2", "", "false", "", "2.0", "", "true", "", "1.0000000000000002", "", "", "",
      "2", "TRUE", "", validTimestamp, "2.0", "Jan 01", "", "", "'-2", "''-2", "", "1901-02-29",
      "", "", "", "2026-12-03T12:30:59-05:60",
      "2026-01-05", "2026-01-05 14:30:00", "x", "", "Source: A & B",
    ]);
    expect.soft(html.content.querySelector("th:last-child")?.hasAttribute("style")).toBe(false);
    expect.soft(Array.from(html.content.querySelectorAll("td[style]"), (cell) => [
      cell.getAttribute("style"), cell.textContent,
    ])).toEqual([
      ['mso-number-format:"\\@"', `'  +1&<"x">`],
      ['mso-number-format:"\\@"', "2.0"],
      ['mso-number-format:"\\@"', "1.0000000000000002"],
      ['mso-number-format:"\\@"', "2"],
      ['mso-number-format:"\\@"', "TRUE"],
      ['mso-number-format:"\\@"', validTimestamp],
      ['mso-number-format:"\\@"', "2.0"],
      ['mso-number-format:"\\@"', "Jan 01"],
      ['mso-number-format:"\\@"', "'-2"],
      ['mso-number-format:"\\@"', "''-2"],
      ['mso-number-format:"yyyy-mm-dd"', "2026-01-05"],
      ['mso-number-format:"yyyy-mm-dd hh:mm:ss.000"', "2026-01-05 14:30:00"],
    ]);
    expect(await clipboard["text/plain"].text()).toBe(
      [
        `'=Label\tconstructor\tAmount\t${timestampIdentifier}`, `"'  +1&<""x"">"\t"He said ""yes"""\t-12.5\t`,
        "2\t\tfalse\t", "'2.0\t\ttrue\t", "'1.0000000000000002\t\t\t",
        `'2\t'TRUE\t\t'${validTimestamp}`, "'2.0\t'Jan 01\t\t", "'-2\t''-2\t\t1901-02-29",
        "\t\t\t2026-12-03T12:30:59-05:60", "2026-01-05\t2026-01-05 14:30:00\tx\t", "Source: A & B",
      ].join("\n"),
    );
  });

  it("preserves embedded separators and literal text on the plain clipboard", async () => {
    const writeText = vi.fn(async (_text: string) => {});
    vi.stubGlobal("ClipboardItem", undefined);
    vi.stubGlobal("navigator", { clipboard: { writeText } });

    await copyTableToClipboard(["Label"], [
      { Label: "=1+1" },
      { Label: '"=1+1"' },
      { Label: '"North\tWest\r\nCentral"' },
    ]);

    expect(writeText).toHaveBeenCalledWith(
      `Label\n'=1+1\n"'""=1+1"""\n"""North\tWest\r\nCentral"""`,
    );
  });
});
