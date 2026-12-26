import type { Dimension, HierarchyDetail, Join, Measure, ModelTable } from "../../api/types";

/**
 * Fact-card column segmentation (A1): which section of a fact card each
 * column is listed in.
 *
 * A column's role comes from the ids the model declares for it (constitution
 * 1.6): the physical column or user-defined attribute a measure or dimension
 * reads, the columns a join uses, and the attributes a hierarchy level uses.
 * Two columns with the same name are different columns, and a measure or
 * dimension with no source table, such as a calculated measure, uses no
 * column of a card.
 */
export type SegmentKey = "measures" | "dimensions" | "keys" | "levels" | "unused";

/** The attribute ids that each role uses on one fact table. */
export interface SegmentationRefs {
  measureIds: Set<string>;
  dimIds: Set<string>;
  keyIds: Set<string>;
  levelIds: Set<string>;
}

type FieldSource = Pick<Measure | Dimension, "source_table_id" | "source_column_id" | "user_defined_attribute_id">;
type RelationshipKeys = Pick<Join, "left_table_id" | "right_table_id" | "left_column_id" | "right_column_id" | "key_pairs">;

function attributeIdsOf(field: FieldSource): string[] {
  return [field.source_column_id, field.user_defined_attribute_id].filter(
    (attributeId): attributeId is string => Boolean(attributeId),
  );
}

/** One `SegmentationRefs` per fact table; dimension tables get none. */
export function segmentFactTables(
  tables: Pick<ModelTable, "id" | "table_type">[],
  joins: RelationshipKeys[],
  measures: FieldSource[],
  dimensions: FieldSource[],
  hierarchies: Pick<HierarchyDetail, "levels">[],
): Map<string, SegmentationRefs> {
  const result = new Map<string, SegmentationRefs>();
  for (const table of tables) {
    if (table.table_type !== "fact") continue;
    result.set(table.id, {
      measureIds: new Set(),
      dimIds: new Set(),
      keyIds: new Set(),
      levelIds: new Set(),
    });
  }
  if (result.size === 0) return result;

  const place = (fields: FieldSource[], role: "measureIds" | "dimIds") => {
    for (const field of fields) {
      const refs = field.source_table_id ? result.get(field.source_table_id) : undefined;
      if (!refs) continue;
      for (const attributeId of attributeIdsOf(field)) refs[role].add(attributeId);
    }
  };
  place(measures, "measureIds");
  place(dimensions, "dimIds");

  for (const join of joins) {
    const leftKeys = result.get(join.left_table_id)?.keyIds;
    const rightKeys = result.get(join.right_table_id)?.keyIds;
    if (join.key_pairs?.length) {
      for (const pair of join.key_pairs) {
        leftKeys?.add(pair.left.id);
        rightKeys?.add(pair.right.id);
      }
    } else {
      if (join.left_column_id !== null) leftKeys?.add(join.left_column_id);
      if (join.right_column_id !== null) rightKeys?.add(join.right_column_id);
    }
  }

  for (const hierarchy of hierarchies) {
    for (const level of hierarchy.levels ?? []) {
      const key = level.key_attribute;
      if (key?.table_id) result.get(key.table_id)?.levelIds.add(key.id);
      for (const extra of level.attributes ?? []) {
        const attribute = extra?.attribute;
        if (attribute?.table_id) result.get(attribute.table_id)?.levelIds.add(attribute.id);
      }
    }
  }
  return result;
}

/** The section a fact-card column is listed in, by its attribute id. */
export function segmentOf(attributeId: string, refs: SegmentationRefs): SegmentKey {
  if (refs.measureIds.has(attributeId)) return "measures";
  if (refs.dimIds.has(attributeId)) return "dimensions";
  if (refs.keyIds.has(attributeId)) return "keys";
  if (refs.levelIds.has(attributeId)) return "levels";
  return "unused";
}
