import { isolate } from "./bidi";

/**
 * Dates and times as the reader's chosen interface language writes them.
 * Every screen uses these functions, so a date never follows the browser's
 * language beside text in another one.
 */
type DateValue = string | number | Date;

let language: string | null = null;
let rightToLeft = false;

/** Called by the application whenever the interface language is set. */
export function setDateLanguage(chosen: string | null, isRightToLeft: boolean): void {
  language = chosen;
  rightToLeft = isRightToLeft;
}

function locale(): string | undefined {
  if (!language) return undefined;
  // The browser knows the reader's region: en-GB writes the day first.
  const regional = navigator.languages?.find((tag) => tag.split("-")[0] === language);
  // Digits match the other numbers on the page in every Arabic region.
  return language === "ar" ? `${regional ?? language}-u-nu-latn` : regional ?? language;
}

const show = (text: string) => (rightToLeft ? isolate(text) : text);

export function formatDateTime(value: DateValue, options?: Intl.DateTimeFormatOptions): string {
  return show(new Date(value).toLocaleString(locale(), options));
}

export function formatDate(value: DateValue): string {
  return show(new Date(value).toLocaleDateString(locale()));
}

export function formatTime(value: DateValue): string {
  return show(new Date(value).toLocaleTimeString(locale()));
}
