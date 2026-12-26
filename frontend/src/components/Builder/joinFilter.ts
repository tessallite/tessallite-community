import type { Join } from "../../api/types_domains/dimensions";

/**
 * Split joins into those whose endpoints are both present on the canvas and
 * those that are not.
 *
 * The canvas draws every table of the model, so a join normally has both
 * endpoints. A join can still reference a table that is not a card, for
 * example while a table deletion and the join list are refreshed at different
 * moments. Feeding such an edge into the d3-force `forceLink` throws
 * "node not found: undefined" and white-screens the whole builder, and an edge
 * to a table that isn't drawn cannot be drawn either.
 *
 * @param joins   all joins on the model
 * @param nodeIds the set of table ids currently rendered on the canvas
 */
export function partitionJoinsByEndpoints(
  joins: Join[],
  nodeIds: Set<string>,
): { linked: Join[]; dropped: Join[] } {
  const linked: Join[] = [];
  const dropped: Join[] = [];
  for (const j of joins) {
    if (nodeIds.has(j.left_table_id) && nodeIds.has(j.right_table_id)) {
      linked.push(j);
    } else {
      dropped.push(j);
    }
  }
  return { linked, dropped };
}

/**
 * Number of persisted joins that cannot be drawn with the current canvas
 * catalogue. The canvas uses this to surface the omission to the modeller;
 * silently logging it to the console made such joins look like data loss.
 */
export function countDroppedJoins(joins: Join[], nodeIds: Set<string>): number {
  return joins.filter(
    (join) => !nodeIds.has(join.left_table_id) || !nodeIds.has(join.right_table_id),
  ).length;
}
