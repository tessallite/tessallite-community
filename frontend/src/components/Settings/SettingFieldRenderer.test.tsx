import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import type { SystemSettingItem } from "../../api/client";
import SettingFieldRenderer from "./SettingFieldRenderer";

const base = {
  section: "Scheduler",
  description: "",
  restart_required: false,
  env_var: null,
  sensitive_display: false,
};
const toggle: SystemSettingItem = { ...base, key: "jobs.enabled", type: "bool", label: "Jobs", default: false, value: false };
const mode: SystemSettingItem = {
  ...base,
  key: "jobs.mode",
  type: "str",
  label: "Mode",
  ui_control: "select",
  ui_choices: ["fast", "safe", "off"],
  default: "fast",
  value: "fast",
};

function renderRow(item: SystemSettingItem, onSave = vi.fn().mockResolvedValue(undefined)) {
  const props = { saving: false, isWriteBlocked: () => false, onSave };
  const view = render(<SettingFieldRenderer item={item} {...props} />);
  return {
    onSave,
    save: screen.getByRole("button", { name: "Save" }),
    refresh: (value: unknown) =>
      view.rerender(<SettingFieldRenderer item={{ ...item, value }} {...props} />),
  };
}

it("keeps an untouched switch on the saved value and treats an edit the saved value catches up with as clean", async () => {
  const user = userEvent.setup();
  const row = renderRow(toggle);
  const control = screen.getByRole("checkbox");

  row.refresh(true);
  expect(control).toBeChecked();
  expect(row.save).toBeDisabled();

  await user.click(control);
  expect(control).not.toBeChecked();
  expect(row.save).toBeEnabled();
  row.refresh(false);
  expect(control).not.toBeChecked();
  expect(row.save).toBeDisabled();
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  expect(row.onSave).not.toHaveBeenCalled();
});

it("keeps an untouched select on the saved value and holds a conflicting edit until it is resolved", async () => {
  const user = userEvent.setup();
  const row = renderRow(mode);
  const control = screen.getByRole("combobox", { name: "Mode" });

  row.refresh("off");
  expect(control).toHaveTextContent("off");
  expect(row.save).toBeDisabled();

  await user.click(control);
  await user.click(within(screen.getByRole("listbox")).getByRole("option", { name: "safe" }));
  row.refresh("fast");
  expect(control).toHaveTextContent("safe");
  expect(screen.getByRole("alert")).toHaveTextContent(/changed to fast /);
  expect(row.save).toBeDisabled();

  await user.click(screen.getByRole("button", { name: "Keep my edit" }));
  await user.click(row.save);
  expect(row.onSave).toHaveBeenCalledWith("safe");
});

it.each([
  { type: "list[str]", initial: ["old"], next: ["new-model-"], hint: /JSON array of strings/i },
  { type: "dict", initial: {}, next: { model: "new-model-" }, hint: /JSON object/i },
])("saves a $type JSON edit and follows the reloaded value", async ({ type, initial, next, hint }) => {
  const row = renderRow({
    ...base, key: "models", label: "Models", type, ui_control: "dict", default: initial, value: initial,
  });
  const input = screen.getByRole("textbox");
  expect(input).toHaveAccessibleDescription(hint);
  fireEvent.change(input, { target: { value: JSON.stringify(next) } });
  await userEvent.setup().click(row.save);
  expect(row.onSave).toHaveBeenCalledWith(next);
  row.refresh(next);
  expect(JSON.parse((input as HTMLTextAreaElement).value)).toEqual(next);
  expect(row.save).toBeDisabled();
});

it("saves a blank text whose default is blank and shows a refused switch change (Bug-13822)", async () => {
  const user = userEvent.setup();
  const tenants = { ...toggle, key: "jobs.excluded", type: "str", label: "Excluded", default: "", value: "pilot" };
  const text = renderRow(tenants);
  await user.clear(screen.getByRole("textbox"));
  await user.click(text.save);
  expect(text.onSave).toHaveBeenCalledWith("");
  cleanup();

  const row = renderRow(toggle, vi.fn().mockRejectedValue(new Error("Not allowed")));
  await user.click(screen.getByRole("checkbox"));
  await user.click(row.save);
  expect(await screen.findByRole("alert")).toHaveTextContent("Not allowed");
});
