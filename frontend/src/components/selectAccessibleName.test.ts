// @vitest-environment jsdom
/**
 * Bug-6014 — every MUI <Select> has an accessible name.
 *
 * Without one the rendered `div[role="combobox"]` is announced with no field
 * name, and browser automation (agentic-testing `browser_probe.py`) cannot
 * find it by role and name. A Select is named when it passes `labelId`,
 * `aria-label`, `aria-labelledby`, or an `aria-label` through `inputProps` /
 * `SelectDisplayProps`. A `name` prop without `labelId` is refused: MUI then
 * points `aria-labelledby` at the combobox itself, which overrides
 * `aria-label` and announces the current value instead of the field.
 */
import { createElement } from "react";
import { cleanup, render, screen } from "@testing-library/react";
import Select from "@mui/material/Select";
import MenuItem from "@mui/material/MenuItem";
import fs from "node:fs";
import path from "node:path";

import ts from "typescript";
import { afterEach, describe, expect, it } from "vitest";

const SRC = path.resolve(__dirname, "..");

function walk(dir: string, out: string[] = []): string[] {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      if (entry.name === "node_modules" || entry.name === "__tests__") continue;
      walk(full, out);
    } else if (entry.name.endsWith(".tsx") && !entry.name.endsWith(".test.tsx")) {
      out.push(full);
    }
  }
  return out;
}

function attrText(open: ts.JsxOpeningLikeElement, name: string): string | null {
  for (const prop of open.attributes.properties) {
    if (ts.isJsxAttribute(prop) && prop.name.getText() === name) return prop.getText();
  }
  return null;
}

function isNamed(open: ts.JsxOpeningLikeElement): boolean {
  if (attrText(open, "labelId")) return true;
  if (attrText(open, "name")) return false;
  if (attrText(open, "aria-label") || attrText(open, "aria-labelledby")) return true;
  return ["inputProps", "SelectDisplayProps"].some((k) => /aria-label/.test(attrText(open, k) ?? ""));
}

function scan(): { total: number; unnamed: string[] } {
  let total = 0;
  const unnamed: string[] = [];
  for (const file of walk(SRC)) {
    const text = fs.readFileSync(file, "utf8");
    if (!/<Select\b/.test(text)) continue;
    const sf = ts.createSourceFile(file, text, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
    const visit = (node: ts.Node) => {
      const open = ts.isJsxElement(node) ? node.openingElement : ts.isJsxSelfClosingElement(node) ? node : null;
      if (open && open.tagName.getText() === "Select") {
        total += 1;
        if (!isNamed(open)) {
          const line = sf.getLineAndCharacterOfPosition(open.getStart()).line + 1;
          unnamed.push(`${path.relative(SRC, file)}:${line}`);
        }
      }
      ts.forEachChild(node, visit);
    };
    visit(sf);
  }
  return { total, unnamed };
}

describe("Bug-6014 Select accessible names", () => {
  const result = scan();

  it("discovers the Select call sites (scan is not vacuous)", () => {
    expect(result.total).toBeGreaterThan(150);
  });

  it("gives every Select an accessible name", () => {
    expect(result.unnamed, `Select without an accessible name:\n${result.unnamed.join("\n")}`).toEqual([]);
  });
});


describe("Select naming guard matches rendered accessible names", () => {
  afterEach(cleanup);
  it.each([true, false])("requires a real name when native=%s", (native) => {
    for (const named of [false, true]) {
      const attribute = named ? 'inputProps={{ "aria-label": "Field" }}' : "";
      const source = ts.createSourceFile("fixture.tsx", `<Select native={${native}} ${attribute} />`, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
      const statement = source.statements[0] as ts.ExpressionStatement;
      const opening = statement.expression as ts.JsxSelfClosingElement;
      render(createElement(Select, {
        native, defaultValue: "x", inputProps: named ? { "aria-label": "Field" } : {},
      }, createElement(native ? "option" : MenuItem, { value: "x" }, "Value")));
      const control = screen.getByRole("combobox");
      if (named) expect(control).toHaveAccessibleName("Field");
      else expect(control).not.toHaveAccessibleName();
      expect(isNamed(opening)).toBe(named);
      cleanup();
    }
  });
});
