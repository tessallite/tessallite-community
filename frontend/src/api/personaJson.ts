export class FilterValueError extends Error {}

/** A JSON number kept as its authored token. The server decodes an integer
 * token exactly and a token with a decimal point or exponent as a float, and
 * consumers such as multi-value parameters read 1.0 and 1 as different
 * members, so the spelling itself is part of the value. */
export class ExactNumber {
  constructor(private readonly source: string) {}
  toString() { return this.source; }
  /** Whether the server's decoding keeps this token's exact value. */
  get isExact() {
    if (!/[.eE]/.test(this.source)) return true;
    const value = Number(this.source);
    return Number.isFinite(value) && decimalIdentity(this.source) === decimalIdentity(JSON.stringify(value));
  }
}

/** Whether ordinary number serialization would send a different token. */
function needsSource(token: string): boolean {
  return JSON.stringify(Number(token)) !== token;
}

export function decodePersonaJson(data: unknown): unknown {
  if (typeof data !== "string" || !data.trim()) return data;
  try {
    return parsePersonaJson(data);
  } catch (error) {
    // Keep non-JSON HTTP errors available to the normal Axios error handler.
    if (error instanceof SyntaxError) return data;
    throw error;
  }
}

// Match whole strings first so escaped quotes and digits inside text never
// contribute numeric tokens. Only scan JSON validated or emitted by JSON itself.
const tokens = /"(?:[^"\\]|\\.)*"|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?/g;

export function parsePersonaJson(data: string): unknown {
  const value = JSON.parse(data);
  // A second parse with numeric lexemes as strings gives each number its
  // source even on ES2020, independent of key ordering and duplicate keys.
  const quoted = data.replace(tokens, token => {
    if (token.startsWith('"') || !needsSource(token)) return token;
    return JSON.stringify(token);
  });
  if (quoted === data) return value;
  function restore(item: unknown, source: unknown): unknown {
    if (typeof item === "number" && typeof source === "string") return new ExactNumber(source);
    if (item && typeof item === "object") {
      const fields = item as Record<string, unknown>;
      const sources = source as Record<string, unknown>;
      for (const [key, child] of Object.entries(fields)) {
        fields[key] = restore(child, sources[key]);
      }
    }
    return item;
  }
  return restore(value, JSON.parse(quoted));
}

export function stringifyPersonaJson(value: unknown, indent?: number): string {
  // JSON.stringify visits numbers in output order. Replace only their numeric
  // positions, never a marker string that could also be an authored value.
  const exact = new Map<number, string>();
  let position = 0;
  const body = JSON.stringify(value, (_key, item) => {
    if (item instanceof ExactNumber) {
      const token = String(item);
      if (typeof JSON.parse(token) !== "number") throw new FilterValueError("personas.filterErrorNumberPrecision");
      exact.set(position++, token);
      return 0;
    }
    if (typeof item === "number" && Number.isFinite(item)) position++;
    return item;
  }, indent);
  if (!exact.size) return body;
  position = 0;
  return body.replace(tokens, token => token.startsWith('"') ? token : exact.get(position++) ?? token);
}

/** Reduce a decimal token to its significant digits and power of ten. */
function decimalIdentity(token: string): string {
  const [coefficient, exponent = "0"] = token.toLowerCase().split("e");
  const sign = coefficient.startsWith("-") ? "-" : "";
  const [whole, fraction = ""] = coefficient.slice(sign.length).split(".");
  const digits = (whole + fraction).replace(/^0+/, "");
  if (!digits) return "0";
  const significant = digits.replace(/0+$/, "");
  const power = Number(exponent) - fraction.length + digits.length - significant.length;
  return `${sign}${significant}e${power}`;
}
