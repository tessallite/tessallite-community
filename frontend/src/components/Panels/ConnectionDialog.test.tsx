import { describe, it, expect, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import ConnectionDialog from "./ConnectionDialog";
import { useState } from "react";
import { buildJsonFromFields, CONN_FIELDS } from "../connectionFields";
import { renderConnFields } from "../renderConnFields";

const baseProps = {
  open: true,
  mode: "create" as const,
  name: "",
  onNameChange: vi.fn(),
  connType: "postgresql",
  onConnTypeChange: vi.fn(),
  fields: {},
  onFieldChange: vi.fn(),
  testResult: null,
  isError: false,
  isSaving: false,
  isTesting: false,
  onTest: vi.fn(),
  onSave: vi.fn(),
  onClose: vi.fn(),
};

describe("ConnectionDialog", () => {
  it("offers no empty/remove action on a required field (Bug-11627)", async () => {
    render(<ConnectionDialog {...baseProps} mode="edit" name="Source"
      fields={{ database: "stored", host: "source", username: "user" }} />);
    await userEvent.click(screen.getByLabelText("Value action — Database"));
    expect(screen.getAllByRole("option")).toHaveLength(1);
    expect(screen.queryByRole("option", { name: "Store an empty value" })).toBeNull();
    expect(screen.queryByRole("option", { name: "Remove stored value" })).toBeNull();
  });

  it("sends explicit empty/remove values for an optional credential field", async () => {
    const changed = vi.fn();
    function Optional() {
      const [values, setValues] = useState<Record<string, string>>({ role: "stored" });
      return <>{renderConnFields(
        [{ key: "role", label: "Role", group: "credentials" }], values,
        (key, value) => { changed(key, value); setValues((old) => ({ ...old, [key]: value })); },
        undefined, true,
      )}</>;
    }
    render(<Optional />);
    await userEvent.click(screen.getByLabelText("connFields.valueAction — Role"));
    await userEvent.click(screen.getByRole("option", { name: "connFields.storeEmptyValue" }));
    expect(changed).toHaveBeenLastCalledWith("role", "__EMPTY__");
    expect(screen.getByRole("textbox", { name: "Role" })).toBeDisabled();
    await userEvent.click(screen.getByLabelText("connFields.valueAction — Role"));
    await userEvent.click(screen.getByRole("option", { name: "connFields.removeStoredValue" }));
    expect(changed).toHaveBeenLastCalledWith("role", "__CLEAR__");
  });

  it("requires exact byte counts before creating or testing a BigQuery draft", () => {
    const draft = (cap: string) => (
      <ConnectionDialog {...baseProps} name="Source" connType="bigquery"
        fields={{ project_id: "p", service_account_json: "{}", bq_max_bytes_billed: cap }} />
    );
    const { rerender } = render(draft("9.007199254740995e15"));
    const create = screen.getByRole("button", { name: "Create" });
    const test = screen.getByRole("button", { name: "Test" });
    expect(create).toBeDisabled();
    expect(test).toBeDisabled();
    rerender(draft("9007199254740995"));
    expect(create).toBeEnabled();
    expect(test).toBeEnabled();
  });

  it("allows editing a BigQuery connection without re-uploading the key and never offers removing it", async () => {
    const tested = vi.fn();
    const saved = vi.fn();
    function BigQueryEditor() {
      const [fields, setFields] = useState<Record<string, string>>({ project_id: "my-gcp-project" });
      const payload = () => buildJsonFromFields(CONN_FIELDS.bigquery, fields, "credentials");
      return (
        <ConnectionDialog
          {...baseProps}
          mode="edit"
          name="BQ Source"
          connType="bigquery"
          fields={fields}
          onFieldChange={(key, value) => setFields((old) => ({ ...old, [key]: value }))}
          onTest={() => tested(payload())}
          onSave={() => saved(payload())}
        />
      );
    }
    render(<BigQueryEditor />);
    const testBtn = screen.getByRole("button", { name: "Test" });
    const saveBtn = screen.getByRole("button", { name: "Save" });
    expect(testBtn).toBeEnabled();
    expect(saveBtn).toBeEnabled();
    await userEvent.click(testBtn);
    await userEvent.click(saveBtn);
    expect(tested).toHaveBeenLastCalledWith({ project_id: "my-gcp-project" });
    expect(saved).toHaveBeenLastCalledWith({ project_id: "my-gcp-project" });

    await userEvent.click(screen.getByLabelText("Value action — Service Account Key"));
    expect(screen.queryByRole("option", { name: "Store an empty value" })).toBeNull();
    expect(screen.queryByRole("option", { name: "Remove stored value" })).toBeNull();
  });

  it("renders create mode title", () => {
    render(<ConnectionDialog {...baseProps} />);
    expect(screen.getByText("Add Connection")).toBeTruthy();
  });

  it("renders edit mode title", () => {
    render(<ConnectionDialog {...baseProps} mode="edit" name="My Conn" />);
    expect(screen.getByText("Edit Connection")).toBeTruthy();
  });

  it("Save/Create button is disabled when name is empty", () => {
    render(<ConnectionDialog {...baseProps} name="" />);
    const btn = screen.getByRole("button", { name: /create/i });
    expect(btn).toBeDisabled();
  });

  it("Save button is labelled correctly in edit mode", () => {
    render(<ConnectionDialog {...baseProps} mode="edit" name="Existing" />);
    expect(screen.getByRole("button", { name: /save/i })).toBeTruthy();
  });

  it("shows error alert when isError is true in create mode", () => {
    render(<ConnectionDialog {...baseProps} isError={true} />);
    expect(screen.getByText(/failed to create connection/i)).toBeTruthy();
  });

  it("shows error alert when isError is true in edit mode", () => {
    render(<ConnectionDialog {...baseProps} mode="edit" name="x" isError={true} />);
    expect(screen.getByText(/failed to update connection/i)).toBeTruthy();
  });

  it("shows test success alert when testResult is success", () => {
    render(<ConnectionDialog {...baseProps} name="x" testResult="success" />);
    expect(screen.getByText(/connection test passed/i)).toBeTruthy();
  });

  it("shows test failure alert when testResult is an error message", () => {
    render(<ConnectionDialog {...baseProps} name="x" testResult="timeout" />);
    expect(screen.getByText(/timeout/i)).toBeTruthy();
  });

  it("shows password hint in edit mode when passwordHint is true", () => {
    render(<ConnectionDialog {...baseProps} mode="edit" name="x" passwordHint />);
    expect(screen.getByText(/leave sensitive fields/i)).toBeTruthy();
  });

  it("requires the BigQuery key when no stored key can be kept (type change or placeholder)", () => {
    render(
      <ConnectionDialog {...baseProps} mode="edit" name="BQ Source" connType="bigquery"
        fields={{ project_id: "my-gcp-project" }} keepStoredSecrets={false} />,
    );
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Test" })).toBeDisabled();
  });

  it("calls onClose when Cancel is clicked", async () => {
    const onClose = vi.fn();
    render(<ConnectionDialog {...baseProps} onClose={onClose} />);
    await userEvent.click(screen.getByRole("button", { name: /cancel/i }));
    expect(onClose).toHaveBeenCalled();
  });

  it("connection type selector is disabled in edit mode", () => {
    render(<ConnectionDialog {...baseProps} mode="edit" name="x" connType="bigquery" />);
    // The FormControl wrapping the Select has disabled attribute
    const selects = document.querySelectorAll(".Mui-disabled");
    expect(selects.length).toBeGreaterThan(0);
  });

});
