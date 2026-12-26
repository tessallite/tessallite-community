import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { runtimeWorkareaApi } from "../../api/client";
import { I18nContext, getMessages } from "../../i18n";

const statusMock = vi.fn<typeof runtimeWorkareaApi.status>();
vi.mock("../../api/client", () => ({
  runtimeWorkareaApi: { status: () => statusMock() },
}));

import RuntimeWorkareaStatus, { workareaErrorKey } from "./RuntimeWorkareaStatus";

const en = getMessages("en");
const emptyStates = {
  BUILDING: { count: 0, oldest_age_seconds: null },
  PUBLISHED: { count: 0, oldest_age_seconds: null },
  EVICTING: { count: 0, oldest_age_seconds: null },
  RETIRED: { count: 0, oldest_age_seconds: null },
};
function renderStatus() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <I18nContext.Provider value={en}>
        <RuntimeWorkareaStatus />
      </I18nContext.Provider>
    </QueryClientProvider>,
  );
}

describe("RuntimeWorkareaStatus", () => {
  beforeEach(() => statusMock.mockReset());

  it("shows each limit against its current use", async () => {
    statusMock.mockResolvedValue({
      max_bytes: 256 * 1024 * 1024, reserved_bytes: 64 * 1024 * 1024,
      max_live_entries: 128, reserved_entries: 12,
      max_concurrent_builds: 4, active_builds: 1,
      operand_max_rows: 100000, operand_max_bytes: 64 * 1024 * 1024,
      request_max_rows: 200000, request_max_bytes: 128 * 1024 * 1024,
      updated_at: null,
      states: emptyStates, stuck_builds: 0, published_reuse_enabled: false,
      reuse_window_seconds: 900,
    });
    renderStatus();
    expect(await screen.findByText("64.0 MB / 256.0 MB")).toBeTruthy();
    expect(screen.getByText("12 / 128")).toBeTruthy();
    expect(screen.getByText("1 / 4")).toBeTruthy();
  });

  it("refresh replaces capacity, table ages, and reuse details with the latest status", async () => {
    const status = { max_bytes: 256, reserved_bytes: 64, max_live_entries: 128,
      reserved_entries: 12, max_concurrent_builds: 4, active_builds: 1,
      operand_max_rows: 1, operand_max_bytes: 64, request_max_rows: 20, request_max_bytes: 128,
      updated_at: null,
      states: emptyStates, stuck_builds: 0, published_reuse_enabled: false,
      reuse_window_seconds: 900,
    };
    statusMock.mockResolvedValueOnce(status).mockResolvedValueOnce({ ...status,
      reserved_bytes: 128, reserved_entries: 24, active_builds: 2,
      states: { ...emptyStates, BUILDING: { count: 2, oldest_age_seconds: 480 } },
      stuck_builds: 1, published_reuse_enabled: true,
    });
    renderStatus();
    expect(await screen.findByText("12 / 128")).toBeTruthy();
    expect(screen.getByText(/Per operand: 1 row, 64 B. Per request: 20 rows, 128 B/)).toBeTruthy();
    expect(screen.getByText("Published table reuse is off.")).toBeTruthy();
    expect(within(screen.getByRole("row", { name: "Building 0 None" })).getByText("None")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /refresh/i }));
    expect(await screen.findByText("24 / 128")).toBeTruthy();
    expect(screen.getByText("2 / 4")).toBeTruthy();
    expect(screen.getByText("128 B / 256 B")).toBeTruthy();
    expect(screen.getByText("Published table reuse is on (up to 900 seconds).")).toBeTruthy();
    expect(screen.getByText("Builds past the cleanup deadline: 1")).toBeTruthy();
    expect(within(screen.getByRole("row", { name: "Building 2 480" })).getByText("480")).toBeTruthy();
    expect(statusMock).toHaveBeenCalledTimes(2);
  });

  it("explains a failed read with the router's typed reason when it sent one", () => {
    const unavailable = { response: { data: { detail: { error_type: "runtime_database_unavailable" } } } };
    expect(workareaErrorKey(unavailable)).toBe("errors.queryType.runtimeDatabaseUnavailable");
    expect(workareaErrorKey(new Error("network"))).toBe("runtimeWorkarea.loadError");
  });
});
