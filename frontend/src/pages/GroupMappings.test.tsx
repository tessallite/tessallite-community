import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import { groupMappingsApi } from "../api/client";
import type { GroupMapping, GroupMappingCreate } from "../api/types";
import { ConfirmProvider } from "../components/Confirm";
import GroupMappings from "./GroupMappings";

vi.mock("../api/client", () => ({
  groupMappingsApi: { list: vi.fn(), create: vi.fn(), update: vi.fn(), delete: vi.fn() },
}));

vi.mock("../api/hooks", () => ({
  useProjects: () => ({ data: [{ id: "project", display_name: "Finance" }] }),
}));

it("saves scope-valid mappings and shows inline update and delete failures", async () => {
  let mappings: GroupMapping[] = [
    { id: "workspace", idp_group_name: "Employees", project_id: null, role: "viewer" },
  ];
  const api = vi.mocked(groupMappingsApi);
  api.list.mockImplementation(async () => mappings);
  api.create.mockImplementation(async (data: GroupMappingCreate) => {
    const created = { ...data, id: "finance", project_id: data.project_id ?? null };
    mappings = [...mappings, created];
    return created;
  });
  api.update.mockRejectedValueOnce({ response: { data: { detail: "Mapping could not be saved" } } });
  api.update.mockImplementation(async (id, { role }) => {
    mappings = mappings.map((mapping) => mapping.id === id ? { ...mapping, role } : mapping);
    return mappings.find((mapping) => mapping.id === id)!;
  });

  const client = new QueryClient();
  const user = userEvent.setup();
  render(
    <QueryClientProvider client={client}>
      <ConfirmProvider><GroupMappings /></ConfirmProvider>
    </QueryClientProvider>,
  );
  const editRole = await screen.findByRole("combobox", { name: /role for employees/i });
  const options = () => within(screen.getByRole("listbox"));

  await user.click(editRole);
  expect(options().queryByRole("option", { name: "Modeller" })).not.toBeInTheDocument();
  await user.click(options().getByRole("option", { name: "Tenant administrator" }));
  await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: /cancel/i }));
  expect(mappings[0].role).toBe("viewer");

  await user.click(editRole);
  await user.click(options().getByRole("option", { name: "Tenant administrator" }));
  await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Grant tenant administration" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Mapping could not be saved");
  expect(editRole).toHaveTextContent("Viewer");

  await user.click(editRole);
  await user.click(options().getByRole("option", { name: "Tenant administrator" }));
  await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Grant tenant administration" }));
  await waitFor(() => expect(editRole).toHaveTextContent("Tenant administrator"));
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();

  await user.click(await screen.findByRole("button", { name: /add mapping/i }));
  const dialog = within(screen.getByRole("dialog", { name: "Add Group Mapping" }));
  await user.type(dialog.getByRole("textbox", { name: /idp group/i }), "Analysts");
  const createRole = dialog.getByRole("combobox", { name: "Role" });
  await user.click(createRole);
  await user.click(options().getByRole("option", { name: "Model Technical" }));
  await user.click(dialog.getByRole("combobox", { name: /project/i }));
  await user.click(options().getByRole("option", { name: "Finance" }));
  expect(createRole).toHaveTextContent("Viewer");
  await user.click(createRole);
  expect(options().queryByRole("option", { name: "Model Technical" })).not.toBeInTheDocument();
  expect(options().getByRole("option", { name: "Model Viewer" })).toBeInTheDocument();
  await user.click(options().getByRole("option", { name: "Modeller" }));
  await user.click(dialog.getByRole("button", { name: /add/i }));
  expect(await screen.findByRole("combobox", { name: /role for analysts/i })).toHaveTextContent("Modeller");
  expect(mappings.find((mapping) => mapping.idp_group_name === "Analysts")).toMatchObject({
    project_id: "project",
    role: "modeler",
  });

  api.delete.mockRejectedValueOnce({ response: { data: { detail: "Project would have no administrator" } } });
  await user.click(screen.getAllByRole("button", { name: "Delete mapping" })[0]);
  await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Delete mapping" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Project would have no administrator");
});

it("creates project administrators only for the open project", async () => {
  const api = vi.mocked(groupMappingsApi);
  const mappings: GroupMapping[] = [
    { id: "workspace", idp_group_name: "Employees", project_id: null, role: "admin" },
  ];
  api.list.mockImplementation(async () => [...mappings]);
  api.create.mockImplementation(async (data) => {
    const created = { ...data, id: "finance", project_id: data.project_id ?? null };
    mappings.push(created);
    return created;
  });
  const user = userEvent.setup();
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ConfirmProvider><GroupMappings project={{ id: "project", name: "Finance" }} /></ConfirmProvider>
    </QueryClientProvider>,
  );
  await user.click(screen.getByRole("button", { name: /add mapping/i }));
  const dialog = within(screen.getByRole("dialog"));
  await user.type(dialog.getByRole("textbox", { name: /idp group/i }), "Finance leads");
  await user.click(dialog.getByRole("combobox", { name: "Role" }));
  await user.click(screen.getByRole("option", { name: "Project administrator" }));
  await user.click(dialog.getByRole("button", { name: "Add" }));

  expect(await screen.findByRole("combobox", { name: /role for finance leads/i }))
    .toHaveTextContent("Project administrator");
  expect(mappings.find((mapping) => mapping.id === "finance"))
    .toMatchObject({ role: "admin", project_id: "project" });
  expect(screen.queryByText("Employees")).not.toBeInTheDocument();
});

it("reports a failed mapping list instead of an empty directory", async () => {
  vi.mocked(groupMappingsApi.list).mockRejectedValueOnce({ response: { data: { detail: "Directory unavailable" } } });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <ConfirmProvider><GroupMappings /></ConfirmProvider>
    </QueryClientProvider>,
  );
  expect(await screen.findByText("Directory unavailable")).toBeInTheDocument();
  expect(screen.queryByText("No group mappings configured.")).toBeNull();
});

it("warns before saving a workspace audience mapping that grants no project access", async () => {
  const api = vi.mocked(groupMappingsApi);
  api.list.mockResolvedValue([]);
  api.create.mockClear();
  api.create.mockImplementation(async (data) => ({ ...data, id: "staff", project_id: null }));
  const user = userEvent.setup();
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ConfirmProvider><GroupMappings /></ConfirmProvider>
    </QueryClientProvider>,
  );
  await user.click(await screen.findByRole("button", { name: /add mapping/i }));
  const dialog = within(screen.getByRole("dialog", { name: "Add Group Mapping" }));
  await user.type(dialog.getByRole("textbox", { name: /idp group/i }), "Staff");
  const save = async () => {
    // findByRole waits until a closing warning no longer hides the form.
    await user.click(await dialog.findByRole("button", { name: "Add" }));
    return within(await screen.findByRole("dialog", { name: "Workspace mapping grants no project access" }));
  };

  const warning = await save();
  expect(warning.getByText(/grants no access to any project/)).toBeInTheDocument();
  await user.click(warning.getByRole("button", { name: /cancel/i }));
  expect(api.create).not.toHaveBeenCalled();

  await user.click((await save()).getByRole("button", { name: "Save workspace mapping" }));
  await waitFor(() => expect(api.create).toHaveBeenCalledWith({
    idp_group_name: "Staff", role: "viewer", project_id: null,
  }));
});
