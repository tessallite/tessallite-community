import { describe, expect, it } from "vitest";
import { deleteImpactToConfirm, impactAcknowledgementMessage } from "./impactAcknowledgement";

const answer = (status: number, detail: unknown) => ({ response: { status, data: { detail } } });

describe("impactAcknowledgementMessage", () => {
  it("returns the service's warning for a confirm request", () => {
    expect(
      impactAcknowledgementMessage(
        answer(409, { code: "IMPACT_ACKNOWLEDGEMENT_REQUIRED", message: "Clearing the date ..." }),
      ),
    ).toBe("Clearing the date ...");
  });

  it("is null for any other answer, so the error is shown as an error", () => {
    expect(impactAcknowledgementMessage(answer(409, { code: "MODEL_DEPENDENCY_CONFLICT", message: "x" }))).toBeNull();
    expect(impactAcknowledgementMessage(answer(422, { code: "IMPACT_ACKNOWLEDGEMENT_REQUIRED", message: "x" }))).toBeNull();
    expect(impactAcknowledgementMessage(answer(409, "plain text"))).toBeNull();
    expect(impactAcknowledgementMessage(answer(409, { code: "IMPACT_ACKNOWLEDGEMENT_REQUIRED" }))).toBeNull();
    expect(impactAcknowledgementMessage(new Error("network"))).toBeNull();
    expect(impactAcknowledgementMessage(null)).toBeNull();
  });
});

describe("deleteImpactToConfirm", () => {
  const impact = {
    analysis_id: "sha256:reviewed",
    summary: {
      total: 153, hard_break: 0, soft_degrade: 150, cascade_deleted: 3,
      by_object_type: { aggregate: 11, hierarchy_level: 1 },
    },
  };

  it("returns what the service says the delete does to other objects", () => {
    expect(
      deleteImpactToConfirm(answer(409, { code: "IMPACT_ACKNOWLEDGEMENT_REQUIRED", impact })),
    ).toEqual({ analysisId: "sha256:reviewed", changed: 150, removed: 3, byObjectType: { aggregate: 11, hierarchy_level: 1 } });
  });

  it("is null for any other answer, so a blocked delete is shown as an error", () => {
    expect(deleteImpactToConfirm(answer(409, { code: "MODEL_DEPENDENCY_CONFLICT", impact }))).toBeNull();
    expect(deleteImpactToConfirm(answer(422, { code: "IMPACT_ACKNOWLEDGEMENT_REQUIRED", impact }))).toBeNull();
    expect(deleteImpactToConfirm(answer(409, { code: "IMPACT_ACKNOWLEDGEMENT_REQUIRED" }))).toBeNull();
    expect(deleteImpactToConfirm(answer(409, "plain text"))).toBeNull();
    expect(deleteImpactToConfirm(new Error("network"))).toBeNull();
  });
});
