import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen } from "@testing-library/react";
import LicenseAndEdition from "./LicenseAndEdition";
import { useEdition, useLimits } from "../api/hooks";

vi.mock("../api/hooks", () => ({
  useEdition: vi.fn(),
  useLimits: vi.fn(),
}));

const mockEdition = useEdition as unknown as ReturnType<typeof vi.fn>;
const mockLimits = useLimits as unknown as ReturnType<typeof vi.fn>;

describe("LicenseAndEdition", () => {
  beforeEach(() => {
    mockEdition.mockReset();
    mockLimits.mockReset();
  });

  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it("shows a loading state until edition + limits resolve", () => {
    mockEdition.mockReturnValue({ data: undefined, isLoading: true });
    mockLimits.mockReturnValue({ data: undefined, isLoading: true });
    render(<LicenseAndEdition />);
    expect(screen.getByText("Loading edition…")).toBeInTheDocument();
  });

  it("renders the edition chip and current/max resource rows", () => {
    mockEdition.mockReturnValue({
      data: { edition: "community", activated: true },
      isLoading: false,
    });
    mockLimits.mockReturnValue({
      data: {
        edition: "community",
        entitlements: {
          own_tenants: 3,
          projects_per_own_tenant: 4,
          models: 9,
          users: 5,
        },
        usage: { models: 7, users: 3, tenants: 1, projects: 2 },
      },
      isLoading: false,
    });
    render(<LicenseAndEdition />);
    expect(screen.getByTestId("license-edition-chip")).toHaveTextContent(
      "Community",
    );
    expect(screen.getByText("Activated")).toBeInTheDocument();
    // tenants usage current/max (platform-level own-tenant count)
    expect(screen.getByText("1 / 3")).toBeInTheDocument();
    // projects usage current/max (per-tenant project count)
    expect(screen.getByText("2 / 4")).toBeInTheDocument();
    // models usage current/max
    expect(screen.getByText("7 / 9")).toBeInTheDocument();
    // users usage current/max
    expect(screen.getByText("3 / 5")).toBeInTheDocument();
    // community (non-enterprise) shows the upgrade body + a "Get a license" CTA
    expect(
      screen.getByText(
        "Need more capacity? Get a license at tessallite.io.",
      ),
    ).toBeInTheDocument();
    const cta = screen.getByText("Get a license").closest("a");
    expect(cta).toHaveAttribute("href", "https://tessallite.io/register.html");
  });

  it.each([undefined, "expired", "invalid", "manager_load_failed"])(
    "withholds capacity when creation is disabled (%s)",
    (license_state) => {
      mockEdition.mockReturnValue({ data: { edition: "enterprise", activated: false, license_state } });
      mockLimits.mockReturnValue({ data: { entitlements: { activated: false }, usage: { models: 1 } } });
      render(<LicenseAndEdition />);
      expect(screen.getByText(/cannot create tenants/i)).toBeInTheDocument();
      expect(screen.queryByText(/unlimited/i)).toBeNull();
      if (license_state === "expired") {
        expect(screen.getByText("Enterprise")).toBeInTheDocument();
        expect(screen.getByText("Expired")).toBeInTheDocument();
      }
    },
  );

  it("shows unlimited capacity for the internal edition without activation", () => {
    mockEdition.mockReturnValue({ data: { edition: "internal-unlimited", activated: false } });
    mockLimits.mockReturnValue({ data: { entitlements: {}, usage: { models: 8 } } });
    render(<LicenseAndEdition />);
    expect(screen.getByText("Internal unlimited")).toBeInTheDocument();
    expect(screen.getByText("8 (unlimited)")).toBeInTheDocument();
  });

  it("shows unlimited for uncapped projects", () => {
    mockEdition.mockReturnValue({
      data: { edition: "community", activated: true },
      isLoading: false,
    });
    mockLimits.mockReturnValue({
      data: { entitlements: { models: 2 }, usage: {} },
      isLoading: false,
    });
    render(<LicenseAndEdition />);
    // projects_per_own_tenant is absent -> unlimited
    expect(screen.getAllByText("Unlimited").length).toBeGreaterThan(0);
  });

  it("shows an explicit, retryable error when the edition read fails (Bug-7470)", () => {
    const refetch = vi.fn();
    mockEdition.mockReturnValue({
      data: undefined,
      isLoading: false,
      isError: true,
      refetch,
    });
    mockLimits.mockReturnValue({
      data: undefined,
      isLoading: false,
      isError: false,
      refetch: vi.fn(),
    });
    render(<LicenseAndEdition />);
    // Must NOT fall back to the plausible "unactivated" chip / unlimited caps.
    expect(screen.queryByTestId("license-edition-chip")).not.toBeInTheDocument();
    expect(screen.getByTestId("license-load-error")).toBeInTheDocument();
    screen.getByText("Retry").click();
    expect(refetch).toHaveBeenCalled();
  });

  it("shows the error state when the limits read fails (Bug-7470)", () => {
    mockEdition.mockReturnValue({
      data: { edition: "community", activated: true },
      isLoading: false,
      isError: false,
      refetch: vi.fn(),
    });
    mockLimits.mockReturnValue({
      data: undefined,
      isLoading: false,
      isError: true,
      refetch: vi.fn(),
    });
    render(<LicenseAndEdition />);
    expect(screen.getByTestId("license-load-error")).toBeInTheDocument();
  });

  it.each([
    [12, true],
    [200, false],
  ])("shows %i days remaining and warns only inside the expiry warning period", (days, expiringSoon) => {
    mockEdition.mockReturnValue({
      data: {
        edition: "community",
        activated: true,
        expires_at: "2027-01-01T00:00:00Z",
        days_remaining: days,
        expiring_soon: expiringSoon,
      },
      isLoading: false,
    });
    mockLimits.mockReturnValue({ data: { entitlements: {}, usage: {} }, isLoading: false });
    render(<LicenseAndEdition />);
    expect(screen.getByText(new RegExp(`^License expires .* \\(days remaining: ${days}\\)$`))).toBeInTheDocument();
    if (expiringSoon) {
      expect(screen.getByTestId("license-expiring-banner")).toHaveTextContent(
        `The license is about to expire (days remaining: ${days}).`,
      );
    } else {
      expect(screen.queryByTestId("license-expiring-banner")).not.toBeInTheDocument();
    }
  });

  // Bug-7680: an installed-but-invalid licence (verifier rejected an expired or
  // untrusted document) must render distinctly from both "activated" and the
  // plain unactivated state — otherwise an invalid licence looks normal.
  it("renders a distinct invalid-licence banner and chip, not 'Activated'", () => {
    mockEdition.mockReturnValue({
      data: {
        edition: "community",
        activated: false,
        enforcement: true,
        license_state: "invalid",
      },
      isLoading: false,
    });
    mockLimits.mockReturnValue({
      data: { entitlements: { models: 2 }, usage: {} },
      isLoading: false,
    });
    render(<LicenseAndEdition />);
    // Distinct invalid banner + chip are shown.
    expect(screen.getByTestId("license-invalid-banner")).toBeInTheDocument();
    expect(screen.getByTestId("license-invalid-chip")).toHaveTextContent("Invalid");
    expect(
      screen.getByText(
        "The installed license is invalid. It may be expired or its signature is not trusted, so it is not active. Install a current, valid license to activate this instance.",
      ),
    ).toBeInTheDocument();
    // Must NOT read as a normal, active licence.
    expect(screen.queryByText("Activated")).not.toBeInTheDocument();
  });

  // Bug-9318: a broken compiled license-manager build (license_state:
  // "manager_load_failed") is a distinct fail-closed state from both
  // "invalid" and "expired" — a build/packaging fault, not a licence
  // document problem. It previously fell through to no handling at all and
  // presented as a plain missing licence.
  it("renders a distinct manager-load-failed banner and chip, not 'Activated'", () => {
    mockEdition.mockReturnValue({
      data: {
        edition: "community",
        activated: false,
        enforcement: true,
        license_state: "manager_load_failed",
        load_error: "ImportError: cannot load closed verifier module",
      },
      isLoading: false,
    });
    mockLimits.mockReturnValue({
      data: { entitlements: { models: 2 }, usage: {} },
      isLoading: false,
    });
    render(<LicenseAndEdition />);
    expect(screen.getByTestId("license-manager-load-failed-banner")).toBeInTheDocument();
    expect(screen.getByTestId("license-manager-load-failed-chip")).toHaveTextContent(
      "License manager error",
    );
    expect(
      screen.getByText(/build or packaging fault, not a license problem/i),
    ).toBeInTheDocument();
    // The raw load_error is shown, but only as a clearly-labelled secondary detail.
    expect(
      screen.getByText("Technical detail: ImportError: cannot load closed verifier module"),
    ).toBeInTheDocument();
    expect(screen.queryByText("Activated")).not.toBeInTheDocument();
    expect(screen.queryByTestId("license-invalid-chip")).not.toBeInTheDocument();
  });

  it("omits the technical-detail line when load_error is absent", () => {
    mockEdition.mockReturnValue({
      data: { edition: "community", activated: false, license_state: "manager_load_failed" },
      isLoading: false,
    });
    mockLimits.mockReturnValue({
      data: { entitlements: { models: 2 }, usage: {} },
      isLoading: false,
    });
    render(<LicenseAndEdition />);
    expect(screen.getByTestId("license-manager-load-failed-banner")).toBeInTheDocument();
    expect(screen.queryByText(/Technical detail/)).not.toBeInTheDocument();
  });

  it("does not show the invalid banner for a normal activated licence", () => {
    mockEdition.mockReturnValue({
      data: { edition: "community", activated: true },
      isLoading: false,
    });
    mockLimits.mockReturnValue({
      data: { entitlements: { models: 2 }, usage: {} },
      isLoading: false,
    });
    render(<LicenseAndEdition />);
    expect(screen.queryByTestId("license-invalid-banner")).not.toBeInTheDocument();
    expect(screen.getByText("Activated")).toBeInTheDocument();
  });

  it("shows the tailored Enterprise limits and manage CTA", () => {
    mockEdition.mockReturnValue({
      data: { edition: "enterprise", activated: true },
      isLoading: false,
    });
    mockLimits.mockReturnValue({
      data: {
        entitlements: { models: 0, users: null, own_tenants: 5 },
        usage: { models: 0, users: 12 },
      },
      isLoading: false,
    });
    render(<LicenseAndEdition />);
    expect(screen.getByText("0 / 0")).toBeInTheDocument();
    expect(screen.getByText("12 (unlimited)")).toBeInTheDocument();
    expect(screen.getByText("- / 5")).toBeInTheDocument();
    // enterprise (activated) shows the register/manage body, not the upgrade prompt
    expect(
      screen.getByText(
        "Get a license for Tessallite at tessallite.io, then upload it here.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(
        "Need more capacity? Get a license at tessallite.io.",
      ),
    ).not.toBeInTheDocument();
  });

  it("reads the upgrade link from configuration and rejects non-HTTP schemes", () => {
    mockEdition.mockReturnValue({
      data: { edition: "community", activated: true },
      isLoading: false,
    });
    mockLimits.mockReturnValue({
      data: { entitlements: { models: 2 }, usage: { models: 1 } },
      isLoading: false,
    });

    vi.stubEnv("VITE_LICENSE_UPGRADE_URL", "https://portal.example.com/upgrade");
    const { rerender } = render(<LicenseAndEdition />);
    expect(screen.getByText("Get a license").closest("a")).toHaveAttribute(
      "href",
      "https://portal.example.com/upgrade",
    );

    vi.stubEnv("VITE_LICENSE_UPGRADE_URL", "javascript:alert(1)");
    rerender(<LicenseAndEdition />);
    expect(screen.getByText("Get a license").closest("a")).toHaveAttribute(
      "href",
      "https://tessallite.io/register.html",
    );
  });
});
