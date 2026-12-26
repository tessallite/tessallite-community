/**
 * Keeps an inserted value in one piece inside a right-to-left sentence.
 *
 * Without a boundary the browser reorders the parts of a date, a link, a
 * signed number or a Latin name, and can swap two neighbouring values. The
 * boundary is a pair of invisible Unicode isolate marks.
 */
const LEFT_TO_RIGHT = "\u2066";
const FIRST_STRONG = "\u2068";
const END = "\u2069";
const MARKS = /[\u2066-\u2069]/g;

const PLACEHOLDER = /\{\{(\w+)\}\}/g;
const RIGHT_TO_LEFT_LETTER = /[֐-ࣿיִ-﷿ﹰ-ﻼ]/;
const ONLY_ARABIC = /^[؀-ٟٮ-ۓ\s]*$/;
const ONLY_NUMBER = /^\d[\d.,]*$/;

// A value with everything attached to it without a space: v{{n}}, {{n}}%, {{a}}/{{b}}.
// Marking the value alone would turn "v3" into "3v" and "3/12" into "12/3".
const UNIT = /[A-Za-z0-9_@#+\-−/.]*\{\{\w+\}\}(?:[/:.\-–_@]?\{\{\w+\}\})*(?:[%٪×+](?![A-Za-z0-9]))?/g;

export function isolate(text: string): string {
  return `${FIRST_STRONG}${text}${END}`;
}

/** The text a person would type or a file should hold. */
export function withoutMarks(text: string): string {
  return text.replace(MARKS, "");
}

/** Fill a message shown on a right-to-left page. */
export function fillRightToLeft(template: string, fill: (part: string) => string): string {
  const fixedText = template.replace(PLACEHOLDER, "");
  const hasLatinWord = /[A-Za-z]/.test(fixedText);
  if (hasLatinWord && !RIGHT_TO_LEFT_LETTER.test(fixedText)) {
    // Not translated yet: an English sentence reads left to right as a whole.
    return fill(template).split("\n")
      .map((line) => (line ? `${LEFT_TO_RIGHT}${line}${END}` : line)).join("\n");
  }
  return template.replace(UNIT, (unit) => {
    const text = fill(unit);
    // A bare number keeps its place unless a Latin word in the sentence captures it.
    return ONLY_ARABIC.test(text) || (!hasLatinWord && ONLY_NUMBER.test(text)) ? text : isolate(text);
  });
}
