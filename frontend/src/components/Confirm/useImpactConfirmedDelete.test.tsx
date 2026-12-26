import { describe, expect, it, vi } from "vitest";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ConfirmProvider, useImpactConfirmedDelete } from "./index";
import type { GuardedDelete } from "./index";
import ConfirmDialog from "./ConfirmDialog";

/** The service's answer to a delete that affects other objects. */
function confirmFirst(id = "sha256:reviewed", affected = 12) {
  return {
    response: {
      status: 409,
      data: {
        detail: {
          code: "IMPACT_ACKNOWLEDGEMENT_REQUIRED",
          message_key: "impactGuard.acknowledgementRequired",
          dependency_revision: 7,
          impact: {
            analysis_id: id,
            summary: {
              total: affected + 2, hard_break: 0, soft_degrade: affected, cascade_deleted: 2,
              by_object_type: { aggregate: 11, hierarchy_level: 1, future_type: 2 },
            },
          },
        },
      },
    },
  };
}

function Harness({ send, onDone }: { send: GuardedDelete; onDone: (result: unknown) => void }) {
  const confirmedDelete = useImpactConfirmedDelete();
  return (
    <button type="button" onClick={() => confirmedDelete(send).then(onDone, (err) => onDone({ thrown: err }))}>
      delete
    </button>
  );
}

function renderHarness(send: GuardedDelete, wrap = true) {
  const onDone = vi.fn();
  const harness = <Harness send={send} onDone={onDone} />;
  render(wrap ? <ConfirmProvider>{harness}</ConfirmProvider> : harness);
  return onDone;
}

describe("useImpactConfirmedDelete", () => {
  it("sends an unguarded delete once, without asking", async () => {
    const send = vi.fn().mockResolvedValue({});
    const onDone = renderHarness(send);
    await userEvent.setup().click(screen.getByText("delete"));
    await waitFor(() => expect(onDone).toHaveBeenCalledWith(true));
    expect(send).toHaveBeenCalledTimes(1);
    expect(send).toHaveBeenCalledWith();
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("shows the service's impact and repeats the delete with the confirmation", async () => {
    const send = vi.fn().mockRejectedValueOnce(confirmFirst()).mockResolvedValue({});
    const onDone = renderHarness(send);
    const user = userEvent.setup();
    await user.click(screen.getByText("delete"));

    const summary = within(await screen.findByTestId("delete-impact-summary"));
    expect(summary.getByText("Changed or invalidated: 12")).toBeTruthy();
    expect(summary.getByText("Removed with this object: 2")).toBeTruthy();
    expect(summary.getByText("Aggregates: 11")).toBeTruthy();
    expect(summary.getByText("Hierarchy levels: 1")).toBeTruthy();
    // A type this version has no label for is shown as the service names it.
    expect(summary.getByText("future_type: 2")).toBeTruthy();
    expect(onDone).not.toHaveBeenCalled();

    await user.click(screen.getByTestId("confirm-action-button"));
    await waitFor(() => expect(onDone).toHaveBeenCalledWith(true));
    expect(send).toHaveBeenCalledTimes(2);
    expect(send).toHaveBeenLastCalledWith({ impactAnalysisIds: ["sha256:reviewed"] });
  });

  it("asks again when the service returns a changed impact", async () => {
    const send = vi.fn()
      .mockRejectedValueOnce(confirmFirst())
      .mockRejectedValueOnce(confirmFirst("sha256:updated", 13))
      .mockResolvedValue({});
    const onDone = renderHarness(send);
    const user = userEvent.setup();
    await user.click(screen.getByText("delete"));
    expect(await screen.findByText("Changed or invalidated: 12")).toBeVisible();
    await user.click(screen.getByTestId("confirm-action-button"));
    expect(await screen.findByText("Changed or invalidated: 13")).toBeVisible();
    expect(onDone).not.toHaveBeenCalled();
    await user.click(screen.getByTestId("confirm-action-button"));
    await waitFor(() => expect(onDone).toHaveBeenCalledWith(true));
    expect(send).toHaveBeenLastCalledWith({ impactAnalysisIds: ["sha256:updated"] });
  });

  it("does not repeat the delete when the modeller does not confirm", async () => {
    const send = vi.fn().mockRejectedValueOnce(confirmFirst());
    const onDone = renderHarness(send);
    const user = userEvent.setup();
    await user.click(screen.getByText("delete"));
    await screen.findByRole("dialog", { name: "Delete affects other objects" });
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(onDone).toHaveBeenCalledWith(false));
    await waitFor(() => expect(screen.getByText("delete")).toHaveFocus());
    expect(send).toHaveBeenCalledTimes(1);
  });

  it("passes on any other answer unchanged", async () => {
    const blocked = { response: { status: 409, data: { detail: { code: "MODEL_DEPENDENCY_CONFLICT" } } } };
    const onBlocked = renderHarness(vi.fn().mockRejectedValue(blocked));
    await userEvent.setup().click(screen.getByText("delete"));
    await waitFor(() => expect(onBlocked).toHaveBeenCalledWith({ thrown: blocked }));
  });

  it("leaves the service's answer an error where there is no dialog to ask in", async () => {
    const answer = confirmFirst();
    const send = vi.fn().mockRejectedValue(answer);
    const onDone = renderHarness(send, false);
    await userEvent.setup().click(screen.getByText("delete"));
    await waitFor(() => expect(onDone).toHaveBeenCalledWith({ thrown: answer }));
    expect(send).toHaveBeenCalledTimes(1);
  });
});

it("accepts a typed phrase whose value carries invisible direction marks", async () => {
  const onConfirm = vi.fn();
  render(
    <ConfirmDialog open mode="typed-name" title="Revert" message="" confirmText={"revert to \u2068v3\u2069"}
      confirmLabel="Go" onConfirm={onConfirm} onCancel={() => {}} />,
  );
  const button = screen.getByRole("button", { name: "Go" });
  await userEvent.type(screen.getByRole("textbox"), "revert to v");
  expect(button).toBeDisabled();
  await userEvent.type(screen.getByRole("textbox"), "3");
  await userEvent.click(button);
  expect(onConfirm).toHaveBeenCalledTimes(1);
});
