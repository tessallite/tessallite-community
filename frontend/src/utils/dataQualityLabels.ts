import type { DataQualityRuleType, DataQualitySeverity, DataQualityTargetType } from "../api/types";

export function getRuleTypeLabel(type: DataQualityRuleType, t: (key: string) => string): string {
  const labels: Record<DataQualityRuleType, string> = {
    not_null: t("dataQuality.ruleTypeNotNull"),
    unique: t("dataQuality.ruleTypeUnique"),
    range: t("dataQuality.ruleTypeRange"),
    regex: t("dataQuality.ruleTypeRegex"),
    custom_sql: t("dataQuality.ruleTypeCustomSql"),
  };
  return labels[type];
}

export function getTargetTypeLabel(type: DataQualityTargetType, t: (key: string) => string): string {
  const labels: Record<DataQualityTargetType, string> = {
    dimension: t("dataQuality.targetTypeDimension"),
    measure: t("dataQuality.targetTypeMeasure"),
    column: t("dataQuality.targetTypeColumn"),
  };
  return labels[type];
}

export function getSeverityLabel(severity: DataQualitySeverity, t: (key: string) => string): string {
  const labels: Record<DataQualitySeverity, string> = {
    info: t("dataQuality.severityInfo"),
    warn: t("dataQuality.severityWarn"),
    error: t("dataQuality.severityError"),
  };
  return labels[severity];
}
