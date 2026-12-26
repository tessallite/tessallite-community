import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen } from "@testing-library/react";
import { I18nContext, getMessages } from "../../i18n";

const pendingMock = vi.fn();
vi.mock("../../api/hooks", () => ({ useModelPolicyAccess: () => true }));
vi.mock("../../api/versionsApi", async (original) => ({
  ...(await original<typeof import("../../api/versionsApi")>()),
  usePendingChanges: () => pendingMock(),
}));

import DeployedDriftBanner from "./DeployedDriftBanner";

const en = getMessages("en");
const renderBanner = () =>
  render(
    <I18nContext.Provider value={en}>
      <DeployedDriftBanner projectId="p1" modelId="m1" />
    </I18nContext.Provider>,
  );
const diff = (changed: number) => ({ measures: { added: [], removed: [], changed: Array(changed).fill({}) } });

describe("DeployedDriftBanner", () => {
  beforeEach(() => pendingMock.mockReset());

  it.each([
    [2, 1, "differs from deployed version 3: 2 unsaved changes and 1 saved change not yet deployed"],
    [1, 2, "differs from deployed version 3: 1 unsaved change and 2 saved changes not yet deployed"],
    [null, 1, "The draft comparison is unavailable. Saved changes awaiting deployment: 1."],
  ] as const)("reports %s unsaved and %s saved changes", (unsaved, saved, expected) => {
    pendingMock.mockReturnValue({
      data: {
        unsaved: {
          base_version: 4,
          base_version_unavailable: false,
          diff: unsaved === null ? null : diff(unsaved),
          draft_error: unsaved === null ? "The draft is invalid." : null,
        },
        saved_undeployed: { deployed_version: 3, saved_version: 4, diff: diff(saved) },
      },
    });
    renderBanner();
    expect(screen.getByTestId("deployed-drift-banner").textContent).toContain(expected);
  });

  it("stays hidden when live matches deployed or nothing is deployed", () => {
    pendingMock.mockReturnValue({
      data: {
        unsaved: { base_version: 3, base_version_unavailable: false, diff: diff(0) },
        saved_undeployed: { deployed_version: 3, saved_version: 3, diff: diff(0) },
      },
    });
    const { unmount } = renderBanner();
    expect(screen.queryByTestId("deployed-drift-banner")).toBeNull();
    unmount();
    pendingMock.mockReturnValue({
      data: {
        unsaved: { base_version: null, base_version_unavailable: false, diff: diff(5) },
        saved_undeployed: { deployed_version: null, saved_version: null, diff: diff(0) },
      },
    });
    renderBanner();
    expect(screen.queryByTestId("deployed-drift-banner")).toBeNull();
  });
});
