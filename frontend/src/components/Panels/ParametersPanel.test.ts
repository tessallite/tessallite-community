// @vitest-environment jsdom
/**
 * Bug-7661 regression tests: multi_value default round-trip.
 *
 * The ParametersPanel formats stored defaults for editing (formatDefaultValue)
 * and parses the text field back on save (parseDefaultValue). For multi_value
 * parameters the stored value is an array (e.g. ["EMEA", "NA"]). Before the
 * fix, formatDefaultValue JSON-stringified it ('["EMEA","NA"]'), but
 * parseDefaultValue comma-split the text, producing corrupted values like
 * '["EMEA"' and '"NA"]'. Each edit->save round-trip accumulated more
 * corruption.
 *
 * After the fix, formatDefaultValue joins arrays with ", " and parseDefaultValue
 * splits on ",", so the round-trip is lossless.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { createElement as h } from "react";
import { render, screen, act, cleanup, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { ConfirmProvider } from "../Confirm";
import { useBuilderStore } from "../../store/builderStore";
import ParametersPanel from "./ParametersPanel";

const listParametersMock = vi.fn();
const updateParameterMock = vi.fn();
const deleteParameterMock = vi.fn();
vi.mock("../../api/client", () => ({
  parametersApi: {
    list: (...args: unknown[]) => listParametersMock(...args),
    update: (...args: unknown[]) => updateParameterMock(...args),
    delete: (...args: unknown[]) => deleteParameterMock(...args),
  },
}));
import {
  parseDefaultValue,
  formatDefaultValue,
  defaultValueError,
  PARAM_NAME_RE,
} from "./ParametersPanel";

describe("Bug-7661: multi_value default round-trip", () => {
  it("formatDefaultValue renders array as comma-separated text", () => {
    expect(formatDefaultValue(["EMEA", "NA", "APAC"])).toBe("EMEA, NA, APAC");
  });

  it("parseDefaultValue splits comma-separated text into array", () => {
    expect(parseDefaultValue("EMEA, NA, APAC", "multi_value")).toEqual([
      "EMEA",
      "NA",
      "APAC",
    ]);
  });

  it("multi_value default survives format->parse round-trip", () => {
    const original = ["EMEA", "NA", "APAC"];
    const formatted = formatDefaultValue(original);
    const parsed = parseDefaultValue(formatted, "multi_value");
    expect(parsed).toEqual(original);
  });

  it("multi_value default survives multiple round-trips without corruption", () => {
    let value: unknown = ["Sales", "Marketing", "Engineering"];
    for (let i = 0; i < 5; i++) {
      const text = formatDefaultValue(value);
      value = parseDefaultValue(text, "multi_value");
    }
    expect(value).toEqual(["Sales", "Marketing", "Engineering"]);
  });
});

describe("formatDefaultValue preserves other types", () => {
  it("null/undefined -> empty string", () => {
    expect(formatDefaultValue(null)).toBe("");
    expect(formatDefaultValue(undefined)).toBe("");
  });

  it("string -> string", () => {
    expect(formatDefaultValue("hello")).toBe("hello");
  });

  it("number -> string", () => {
    expect(formatDefaultValue(42)).toBe("42");
  });

  it("boolean -> string", () => {
    expect(formatDefaultValue(true)).toBe("true");
  });

  it("date_range object -> JSON string", () => {
    const dr = { from: "2026-01-01", to: "2026-12-31" };
    expect(formatDefaultValue(dr)).toBe(JSON.stringify(dr));
  });
});

describe("parseDefaultValue type handling", () => {
  it("empty string -> undefined for all types", () => {
    expect(parseDefaultValue("", "string")).toBeUndefined();
    expect(parseDefaultValue("  ", "number")).toBeUndefined();
    expect(parseDefaultValue("", "multi_value")).toBeUndefined();
  });

  it("preserves every digit of numeric defaults sent to the server", () => {
    const value = "12345678901234567890.123456789";
    expect(JSON.parse(JSON.stringify({ default_value: parseDefaultValue(value, "number") })))
      .toEqual({ default_value: value });
  });

  it("boolean type parses true/false", () => {
    expect(parseDefaultValue("true", "boolean")).toBe(true);
    expect(parseDefaultValue("false", "boolean")).toBe(false);
  });

  it("string type returns as-is", () => {
    expect(parseDefaultValue("hello", "string")).toBe("hello");
  });

  it("date_range type parses JSON", () => {
    const json = '{"from":"2026-01-01","to":"2026-12-31"}';
    expect(parseDefaultValue(json, "date_range")).toEqual({
      from: "2026-01-01",
      to: "2026-12-31",
    });
  });
});

describe("F-029-04: parameter name grammar mirrors the backend", () => {
  it("accepts @name with letters, digits, and underscores", () => {
    expect(PARAM_NAME_RE.test("@region")).toBe(true);
    expect(PARAM_NAME_RE.test("@region_code")).toBe(true);
    expect(PARAM_NAME_RE.test("@_x1")).toBe(true);
  });

  it("rejects the shapes the old startsWith('@') check let through", () => {
    expect(PARAM_NAME_RE.test("@1x")).toBe(false); // digit after @
    expect(PARAM_NAME_RE.test("@region-code")).toBe(false); // hyphen
    expect(PARAM_NAME_RE.test("@")).toBe(false);
    expect(PARAM_NAME_RE.test("region")).toBe(false); // no @
  });
});

describe("F-029-05: default value validation blocks silent corruption", () => {
  it("boolean accepts the backend token set, no longer forcing false", () => {
    expect(parseDefaultValue("yes", "boolean")).toBe(true);
    expect(parseDefaultValue("1", "boolean")).toBe(true);
    expect(parseDefaultValue("no", "boolean")).toBe(false);
    expect(parseDefaultValue("0", "boolean")).toBe(false);
  });

  it("flags an invalid number/boolean/date_range default", () => {
    expect(defaultValueError("hello", "number")).toBe(
      "parameters.defaultValueNumberError",
    );
    expect(defaultValueError("maybe", "boolean")).toBe(
      "parameters.defaultValueBooleanError",
    );
    expect(defaultValueError("{bad json", "date_range")).toBe(
      "parameters.defaultValueDateRangeError",
    );
    expect(defaultValueError('{"from":"2025-01-01"}', "date_range")).toBe(
      "parameters.defaultValueDateRangeError",
    );
  });

  it("accepts valid defaults and an empty default", () => {
    expect(defaultValueError("", "number")).toBeNull();
    expect(defaultValueError("42", "number")).toBeNull();
    expect(defaultValueError("yes", "boolean")).toBeNull();
    expect(
      defaultValueError('{"from":"2025-01-01","to":"2025-12-31"}', "date_range"),
    ).toBeNull();
  });
});

describe("L13-PERSONA-AT: typed parameter editor codec", () => {
  it("preserves structured arrays, including values containing commas", () => {
    const original = ["North, America", "EMEA", 7, true];
    const encoded = formatDefaultValue(original, "multi_value");
    expect(parseDefaultValue(encoded, "multi_value")).toEqual(original);
  });

  it("preserves only the date_range from/to contract", () => {
    const original = { from: "2026-01-01", to: "2026-12-31" };
    const encoded = formatDefaultValue(original, "date_range");
    expect(parseDefaultValue(encoded, "date_range")).toEqual(original);
    expect(defaultValueError('{"from":"2026-01-01","to":"2026-12-31","x":1}', "date_range"))
      .toBe("parameters.defaultValueDateRangeError");
  });

  it("keeps typed scalar parsing separate from structured values", () => {
    expect(parseDefaultValue("42.50", "number")).toBe("42.50");
    expect(parseDefaultValue("yes", "boolean")).toBe(true);
    expect(parseDefaultValue("001", "string")).toBe("001");
  });
});


// Bug-10567: use the actual query cache and refetch owner for all list states.
describe("parameter panel", () => {
  beforeEach(() => {
    useBuilderStore.getState().reset();
    listParametersMock.mockReset();
    updateParameterMock.mockReset();
    deleteParameterMock.mockReset();
  });
  afterEach(cleanup);

  function renderPanel() {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(h(QueryClientProvider, { client: qc },
      h(ConfirmProvider, null,
        h(MemoryRouter, { initialEntries: ["/p/proj-1/m/model-1"] },
          h(Routes, null, h(Route, { path: "/p/:projectId/m/:modelId", element: h(ParametersPanel) }))))));
    return qc;
  }

  it("shows load failure and recovers through Retry", async () => {
    listParametersMock.mockRejectedValueOnce(new Error("list unavailable")).mockResolvedValue([]);
    renderPanel();
    expect(await screen.findByText("list unavailable")).toBeInTheDocument();
    expect(screen.queryByText(/No parameters/)).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText(/No parameters/)).toBeInTheDocument();
    expect(listParametersMock).toHaveBeenCalledTimes(2);
  });

  it("retains parameters when refetch fails", async () => {
    listParametersMock.mockResolvedValueOnce([{ id: "p1", name: "@region", param_type: "string" }])
      .mockRejectedValue(new Error("refresh unavailable"));
    const qc = renderPanel();
    await screen.findByText("@region");
    act(() => { void qc.invalidateQueries({ queryKey: ["parameters"] }); });
    expect(await screen.findByText("refresh unavailable")).toBeInTheDocument();
    expect(screen.getByText("@region")).toBeInTheDocument();
    expect(screen.queryByText(/No parameters/)).not.toBeInTheDocument();
  });

  it("renames a parameter without reserializing its allowed values", async () => {
    const parameter = {
      id: "p1", name: "@region", param_type: "string", default_value: "North, America",
      allowed_values: ["North, America", "Europe"],
    };
    const renamed = { ...parameter, name: "@territory" };
    listParametersMock.mockResolvedValueOnce([parameter]).mockResolvedValue([renamed]);
    updateParameterMock.mockResolvedValue(renamed);
    renderPanel();

    await userEvent.click(await screen.findByRole("button", { name: "Edit" }));
    const dialog = within(screen.getByRole("dialog"));
    const name = dialog.getByRole("textbox", { name: "Name" });
    await userEvent.clear(name);
    await userEvent.type(name, "@territory");
    await userEvent.click(dialog.getByRole("button", { name: "Save" }));

    expect(await screen.findByText("@territory")).toBeInTheDocument();
    expect(updateParameterMock).toHaveBeenCalledWith("proj-1", "model-1", "p1", { name: "@territory" });
  });

  it("keeps exact numeric values when reopening an editor and recording its history", async () => {
    const original = "9007199254740993";
    const replacement = "9007199254740994";
    let parameter = JSON.parse(
      `{"id":"p1","name":"@Threshold","param_type":"number",
        "default_value":"${original}","allowed_values":["${original}","${replacement}"]}`,
    );
    listParametersMock.mockImplementation(async () => [parameter]);
    updateParameterMock.mockImplementation(async (_project, _model, _id, change) => {
      parameter = { ...parameter, ...change };
      return parameter;
    });
    deleteParameterMock.mockImplementation(async () => {
      listParametersMock.mockResolvedValue([]);
    });
    const history = vi.fn();
    window.addEventListener("canvas-history-action", history);
    try {
      renderPanel();
      await userEvent.click(await screen.findByRole("button", { name: "Edit" }));
      const dialog = within(screen.getByRole("dialog"));
      const value = dialog.getByRole("textbox", { name: "Default Value" });
      expect(value).toHaveValue(original);
      expect(dialog.getByRole("textbox", { name: "Allowed Values" })).toHaveValue(`${original}, ${replacement}`);
      await userEvent.clear(value);
      await userEvent.type(value, replacement);
      await userEvent.click(dialog.getByRole("button", { name: "Save" }));
      await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
      expect(updateParameterMock).toHaveBeenCalledWith("proj-1", "model-1", "p1", { default_value: replacement });
      expect(history.mock.calls[0][0].detail.action).toMatchObject({
        undo: { kind: "update", data: { default_value: original } },
        redo: { kind: "update", data: { default_value: replacement } },
      });

      await userEvent.click(screen.getByRole("button", { name: "Delete" }));
      await userEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Delete" }));
      await screen.findByText(/No parameters/);
      expect(history.mock.calls[1][0].detail.action).toMatchObject({
        undo: { kind: "create", data: { default_value: replacement, allowed_values: [original, replacement] } },
      });
    } finally {
      window.removeEventListener("canvas-history-action", history);
    }
  });

  it("shows why an in-use parameter could not be deleted", async () => {
    const detail = "Cannot delete parameter '@region'. It is used by named list 'Regions'.";
    listParametersMock.mockResolvedValue([{ id: "p1", name: "@region", param_type: "string" }]);
    deleteParameterMock.mockRejectedValue({ response: { data: { detail } } });
    renderPanel();

    await userEvent.click(await screen.findByRole("button", { name: "Delete" }));
    await userEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Delete" }));

    expect(await screen.findByText(detail)).toBeInTheDocument();
    expect(screen.getByText("@region")).toBeInTheDocument();
  });

});
