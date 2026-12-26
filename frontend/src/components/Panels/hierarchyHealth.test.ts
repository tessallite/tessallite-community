import { describe, expect, it } from "vitest";
import { hierarchyDisplayStatus, issueReasonText } from "./hierarchyHealth";
import calendar from "../../i18n/en/calendar.json";
import en from "../../i18n/en/builder.json";
import type { HierarchyHealthStatus } from "../../api/types";

function entry(
  status: HierarchyHealthStatus["status"],
  members_probed: boolean,
): HierarchyHealthStatus {
  return {
    hierarchy_id: "h1",
    hierarchy_name: "Geography",
    status,
    members_probed,
    issues: [],
  };
}

describe("hierarchyDisplayStatus", () => {
  it("maps a fully-probed clean hierarchy to ok", () => {
    expect(hierarchyDisplayStatus(entry("ok", true), "probed")).toBe("ok");
  });

  // F-016-08: the backend now reports unverified_members (not ok) when the
  // member probe did not run — the indicator must read partial, never healthy.
  it("maps unverified_members to partial", () => {
    expect(hierarchyDisplayStatus(entry("unverified_members", false), "not_requested")).toBe("partial");
  });

  it("never reads healthy when the probe was not requested, even if status is ok", () => {
    expect(hierarchyDisplayStatus(entry("ok", false), "not_requested")).toBe("partial");
  });

  it("reports error/warning regardless of probe state", () => {
    expect(hierarchyDisplayStatus(entry("error", false), "not_requested")).toBe("error");
    expect(hierarchyDisplayStatus(entry("warning", false), "probed")).toBe("warning");
  });

  it("a denied probe cannot read healthy", () => {
    expect(hierarchyDisplayStatus(entry("ok", true), "denied")).toBe("partial");
  });

  it("maps an unchecked key format to partial", () => {
    expect(hierarchyDisplayStatus(entry("unchecked_encoding", true), "probed")).toBe("partial");
  });

  it("undefined health is pending", () => {
    expect(hierarchyDisplayStatus(undefined, "not_requested")).toBe("pending");
  });
});

// Bug-8522: reasons are rendered through the i18n layer from reason_key, not
// the server-composed English sentence.
describe("issueReasonText", () => {
  const messages = { ...en, ...calendar } as Record<string, string>;
  const t = (key: string, vars?: Record<string, string | number>) => {
    let text = messages[key] ?? key;
    for (const [k, v] of Object.entries(vars ?? {})) text = text.split(`{{${k}}}`).join(String(v));
    return text;
  };
  const tr = (key: string, vars?: Record<string, string | number>) =>
    `TR(${key}|${JSON.stringify(vars ?? {})})`;

  it("translates reason_key with reason_params instead of the server English", () => {
    const detail = {
      reason_key: "hierarchies.healthIssue.memberOrphanChildrenReason",
      reason_params: { count: 3, child: "City", parent: "Region" },
      reason: "SERVER ENGLISH",
    };
    expect(issueReasonText(detail, tr)).toBe(
      'TR(hierarchies.healthIssue.memberOrphanChildrenReason|{"count":3,"child":"City","parent":"Region"})',
    );
    expect(issueReasonText(detail, t)).toBe(
      "3+ child keys at level 'City' have no parent value at 'Region'. These members drill up into nothing and disappear from grouped totals.",
    );
  });

  it("names the calendar type of a misplaced week level by its label", () => {
    const text = issueReasonText({
      reason_key: "hierarchies.healthIssue.weekLevelCalendarReason",
      reason_params: { level: "Week", calendar: "fiscal" },
    }, t);
    expect(text).toContain("Level 'Week' is a week, but calendar type 'Fiscal'");
  });

  it("has an en string for every reason_key the backend emits", () => {
    for (const key of [
      "hierarchies.healthIssue.memberUnprobedNotPhysicalReason",
      "hierarchies.healthIssue.memberUnprobedCrossTableReason",
      "hierarchies.healthIssue.memberUnprobedNoConnectionReason",
      "hierarchies.healthIssue.memberMultipleParentsReason",
      "hierarchies.healthIssue.memberOrphanChildrenReason",
      "hierarchies.healthIssue.calendarNotBoundReason",
      "hierarchies.healthIssue.calendarColumnsMissingReason",
      "hierarchies.healthIssue.calendarTypeMismatchReason",
    ]) {
      expect(messages[key], key).toBeTruthy();
    }
  });

  it("falls back to the server reason for an unknown key or no key", () => {
    expect(issueReasonText({ reason_key: "nope.unknown", reason: "fallback" }, t)).toBe("fallback");
    expect(issueReasonText({ message: "msg" }, t)).toBe("msg");
    expect(issueReasonText({}, t)).toBeNull();
  });
});
