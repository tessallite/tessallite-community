// Excel and the standalone client use catalogues with a singular and a plural
// form. `locale` is the language of the catalogue that supplies the text: French
// uses the singular for zero, English does not. The web app resolves its own
// locale categories.
export function chatTranslationKey(
  strings: Record<string, string>,
  key: string,
  count?: number | string,
  locale = "en",
): string {
  const singular = `${key}.one`;
  if (typeof count !== "number" || strings[singular] === undefined) return key;
  return new Intl.PluralRules(locale).select(count) === "one" ? singular : key;
}
