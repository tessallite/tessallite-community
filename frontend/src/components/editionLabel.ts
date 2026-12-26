export function editionLabel(name: string, t: (key: string) => string): string {
  const key = `edition.${name}`;
  const label = t(key);
  return label === key ? name : label;
}
