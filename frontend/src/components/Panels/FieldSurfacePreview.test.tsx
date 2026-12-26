import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen } from "@testing-library/react";
import { I18nContext, getMessages } from "../../i18n";

const surfaceMock = vi.fn();
const modelMock = vi.fn();
const workingMock = vi.fn();
vi.mock("../../api/hooks", () => ({
  useModel: () => modelMock(),
  useBuilderWorkingScope: () => workingMock(),
  useFieldSurface: (...args: unknown[]) => surfaceMock(...args),
}));

import FieldSurfacePreview from "./FieldSurfacePreview";

const en = getMessages("en");
const renderPreview = () =>
  render(
    <I18nContext.Provider value={en}>
      <FieldSurfacePreview projectId="p1" modelId="m1" />
    </I18nContext.Provider>,
  );

describe("FieldSurfacePreview", () => {
  beforeEach(() => {
    surfaceMock.mockReset();
    workingMock.mockReturnValue({ ready: true, scope: { personaId: "finance", deployedVersionId: "v1", principalKey: "reader" } });
    modelMock.mockReturnValue({ data: { deployed_version_id: "v1" } });
  });

  it("lists what the working persona can use, from the governed surface", () => {
    surfaceMock.mockReturnValue({
      isLoading: false, isError: false,
      data: {
        measure_names: ["Revenue", "Margin"], dimension_names: ["Region"], hierarchies: ["h1"], hierarchy_names: ["Finance calendar"],
        targets: [{ kind: "measure", id: "m-cost", status: "unavailable", reason: null }],
      },
    });
    renderPreview();
    expect(screen.getByText("Revenue")).toBeTruthy();
    expect(screen.getByText("Region")).toBeTruthy();
    expect(screen.getByText("Finance calendar")).toBeTruthy();
    expect(screen.getByText("1 model field is not available to this persona.")).toBeTruthy();
    // The request carries the working persona scope, not a client-side filter.
    expect(surfaceMock).toHaveBeenCalledWith("p1", "m1", expect.objectContaining({ personaId: "finance" }), true);
  });

  it("asks for a deploy before there is a deployed surface", () => {
    modelMock.mockReturnValue({ data: { deployed_version_id: null } });
    surfaceMock.mockReturnValue({ isLoading: false, isError: false, data: undefined });
    renderPreview();
    expect(screen.getByText("Deploy the model to preview what each persona can use.")).toBeTruthy();
  });

  it("F6 / Bug-12381: replaces hierarchy names when the working persona changes", () => {
    const response = (hierarchies: string[]) => ({ isLoading: false, isError: false,
      data: { measure_names: [], dimension_names: [], hierarchies: ["h1"], hierarchy_names: hierarchies, targets: [] } });
    surfaceMock.mockReturnValue(response(["Finance calendar"]));
    const view = renderPreview();
    expect(screen.getByText("Finance calendar")).toBeTruthy();
    workingMock.mockReturnValue({ ready: true, scope: { personaId: "sales", deployedVersionId: "v1", principalKey: "reader" } });
    surfaceMock.mockReturnValue(response(["Sales geography"]));
    view.rerender(<I18nContext.Provider value={en}><FieldSurfacePreview projectId="p1" modelId="m1" /></I18nContext.Provider>);
    expect(screen.getByText("Sales geography")).toBeTruthy();
    expect(screen.queryByText("Finance calendar")).toBeNull();
    expect(surfaceMock).toHaveBeenLastCalledWith("p1", "m1", expect.objectContaining({ personaId: "sales" }), true);
  });

});
