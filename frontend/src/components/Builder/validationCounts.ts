import type { ValidationIssue } from "../../store/builderStore";

/**
 * The one count of validation issues by severity. The status bar and the
 * Model Builder header both read it, so their error and warning counts can
 * never disagree.
 */
export function validationCounts(issues: readonly ValidationIssue[]) {
  let errors = 0;
  let warnings = 0;
  let infos = 0;
  for (const issue of issues) {
    if (issue.severity === "error") errors += 1;
    else if (issue.severity === "warning") warnings += 1;
    else if (issue.severity === "info") infos += 1;
  }
  return { errors, warnings, infos, total: issues.length };
}
