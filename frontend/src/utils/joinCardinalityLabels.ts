import type { JoinCardinality } from "../api/types";

const CARDINALITY_KEYS: Record<JoinCardinality | "", string> = {
  "": "joins.cardinalityUndeclared",
  many_to_one: "joins.cardinalityManyToOne",
  one_to_many: "joins.cardinalityOneToMany",
  one_to_one: "joins.cardinalityOneToOne",
  many_to_many: "joins.cardinalityManyToMany",
};

export const JOIN_CARDINALITY_OPTIONS = Object.keys(CARDINALITY_KEYS) as (JoinCardinality | "")[];

export function joinCardinalityLabel(
  t: (key: string) => string,
  cardinality: string | null | undefined,
): string {
  const value = cardinality ?? "";
  if (!Object.prototype.hasOwnProperty.call(CARDINALITY_KEYS, value)) {
    return t("joins.cardinalityUnknown");
  }
  return t(CARDINALITY_KEYS[value as JoinCardinality | ""]);
}
