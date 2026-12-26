/** Pure worksheet address syntax; callers own invalid-input and storage policy. */
export function splitA1Address(address: string): {
  sheetName: string;
  sheetRef: string;
  rangeRef: string;
  qualified: boolean;
  quoted: boolean;
} {
  const bang = address.lastIndexOf('!');
  if (bang < 0) return { sheetName: '', sheetRef: '', rangeRef: address, qualified: false, quoted: false };
  const sheetRef = address.slice(0, bang);
  const quoted = /^'(?:[^']|'')*'$/.test(sheetRef);
  const sheetName = quoted ? sheetRef.slice(1, -1).replace(/''/g, "'") : sheetRef;
  return { sheetName, sheetRef, rangeRef: address.slice(bang + 1), qualified: true, quoted };
}

export function splitA1Range(rangeRef: string): [string, string | undefined] {
  const cells = rangeRef.split(':');
  return [cells[0], cells[1]];
}

export function canonicalCellRef(ref: string): string {
  return ref.replace(/\$/g, '').toUpperCase();
}

export function columnLetterToIndex(letters: string): number {
  let index = 0;
  for (let i = 0; i < letters.length; i++) {
    index = index * 26 + (letters.charCodeAt(i) & 0x1f);
  }
  return index - 1;
}

export function parseA1Cell(ref: string): { row: number; col: number } | null {
  const match = /^([A-Z]+)(\d+)$/.exec(canonicalCellRef(ref));
  if (!match) return null;
  return { row: parseInt(match[2], 10) - 1, col: columnLetterToIndex(match[1]) };
}

export function columnIndexToLetters(col: number): string {
  let s = '';
  let c = col + 1;
  while (c > 0) {
    const r = (c - 1) % 26;
    s = String.fromCharCode(65 + r) + s;
    c = Math.floor((c - 1) / 26);
  }
  return s || 'A';
}

export function cellA1(row: number, col: number): string {
  return `${columnIndexToLetters(col)}${row + 1}`;
}

export function quoteSheetRef(sheetName: string, rangeRef: string): string {
  if (/^[A-Za-z_][A-Za-z0-9_.]*$/.test(sheetName)) {
    return `${sheetName}!${rangeRef}`;
  }
  return `'${sheetName.replace(/'/g, "''")}'!${rangeRef}`;
}
