import { isDateAnchorType, isNumericType } from "@tessallite/shared-ui/utils/dataType";
import { isFormulaLikeText, tableCellValue } from "@tessallite/shared-ui/utils/spreadsheetLiteral";
import type { PivotModel } from "../types";
import { memberCaptionText, memberIdentity } from "../pivot";

type ExportLabels = { nullMember?: string; emptyMember?: string };

export function exportMemberLabels(labels: ExportLabels, keys: boolean | undefined, types: PivotModel["columnTypes"]) {
  const captions = {
    nullLabel: labels.nullMember ?? "(null)",
    emptyLabel: labels.emptyMember ?? "(empty)",
  };
  return (key: string, column: string): string => {
    if (!keys) return memberCaptionText(key, captions);
    const { type, value } = memberIdentity(key);
    if (type !== "string" || !value) return JSON.stringify([type, value]);
    // REST carries dates and exact numbers as text. Keep the original digits.
    const declared = tableCellValue(types, column);
    if (isNumericType(declared)) return JSON.stringify(["number", value]);
    if (isDateAnchorType(declared)) return JSON.stringify(["date", value]);
    // Reserve the pair prefix and prevent spreadsheet escaping from changing a key.
    return value.startsWith("[") || isFormulaLikeText(value)
      ? JSON.stringify(["string", value]) : value;
  };
}
