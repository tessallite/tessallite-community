import type { Measure } from "../../../../api/types";
import { withoutMarks } from "../../../../i18n/bidi";
import type { TotalsModel } from "../totals";

/**
 * Exported headings that say which totals the browser added up from the cells
 * (``summedInBrowser``) rather than the query router returning them. The note
 * goes on a heading, never into a value cell, so every value keeps its number
 * and format. A measure heading carries it when that measure's shown totals
 * were added up in the browser. An export of one measure laid out without a
 * measure heading (members across the columns) puts it on its total headings.
 */
export function totalHeadings(options: {
  measures: Measure[];
  totalsFor: (measure: Measure) => TotalsModel | null;
  totalsShown: boolean;
  hasMeasureHeadings: boolean;
  note: string;
}) {
  const { measures, totalsFor, totalsShown, hasMeasureHeadings, note } = options;
  const summed = (measure: Measure) => totalsShown && Boolean(totalsFor(measure)?.summedInBrowser);
  const noted = (text: string) => `${text} [${note}]`;
  const totalsNoted = !hasMeasureHeadings && measures.length === 1 && summed(measures[0]);
  return {
    measure(measure: Measure): string {
      const name = withoutMarks(measure.display_name || measure.name);
      return summed(measure) ? noted(name) : name;
    },
    total(text: string): string {
      return totalsNoted ? noted(withoutMarks(text)) : withoutMarks(text);
    },
  };
}
