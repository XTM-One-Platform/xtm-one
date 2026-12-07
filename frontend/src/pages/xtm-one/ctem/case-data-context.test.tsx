// The data context of a post-quantum case (#3879): suggested per asset group from
// data-security labels with its evidence, confirmed by the owner before anything
// reaches OpenCRQ; data stores that map to no asset are listed; nothing on other
// cases; every refusal drawn inline.

import { afterEach, describe, expect, it, vi, beforeEach } from "vitest";
import { cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { renderWithProviders } from "@/testing/providers";
import { api } from "@/lib/api";
import type { CtemCaseDataContext } from "@/hooks/api/useCtemCasesApi";
import { CaseDataContext, confirmRefusal, confirmedGroups, parseYears } from "./CaseDataContext";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn() },
}));

const post = vi.mocked(api.post);

const CONTEXT: CtemCaseDataContext = {
  suggestion: {
    provider: "purview",
    at: "2026-12-05T10:00:00Z",
    groups: {
      g1: {
        group_name: "Payments servers",
        classification: "Highly Confidential",
        sensitivity_lifetime_years: 10,
        decryption_horizon_years: 8,
        lifetime_source: "retention",
        evidence: [
          {
            store: "payments-db",
            matched_on: "fqdn",
            assets: ["pay-01"],
            labels: [
              { name: "Highly Confidential", kind: "sensitivity" },
              { name: "Keep 10 years", kind: "retention" },
            ],
            lifetime_years: 10,
            lifetime_source: "retention",
          },
        ],
      },
      g2: {
        group_name: "Marketing site",
        classification: null,
        sensitivity_lifetime_years: null,
        decryption_horizon_years: null,
        lifetime_source: null,
        evidence: [],
      },
    },
    not_mapped: [{ store: "orphan-bucket", labels: ["Confidential"] }],
  },
  confirmation: null,
};

describe("CaseDataContext", () => {
  beforeEach(() => post.mockReset());
  afterEach(cleanup);

  it("is left out of a case that is not a cryptography migration", () => {
    renderWithProviders(<CaseDataContext caseId="c1" remediationKind="upgrade" dataContext={CONTEXT} />);
    expect(screen.queryByTestId("ctem-case-data-context")).toBeNull();
  });

  it("shows each group's suggestion, its classification and the stores not mapped", () => {
    renderWithProviders(<CaseDataContext caseId="c1" remediationKind="migrate_cryptography" dataContext={CONTEXT} />);
    expect(screen.getAllByTestId("ctem-case-data-context-group")).toHaveLength(2);
    expect(screen.getByTestId("ctem-case-data-context-classification").textContent).toContain("Highly Confidential");
    const [lifetime, empty] = screen.getAllByTestId("ctem-case-data-context-lifetime") as HTMLInputElement[];
    expect(lifetime.value).toBe("10");
    // No lifetime is invented for a group whose data carries none.
    expect(empty.value).toBe("");
    expect(screen.getByTestId("ctem-case-data-context-not-mapped").textContent).toContain("orphan-bucket");
    fireEvent.click(screen.getByTestId("ctem-case-data-context-evidence-toggle"));
    expect(screen.getByTestId("ctem-case-data-context-evidence").textContent).toContain("payments-db");
  });

  it("writes nothing until the owner confirms, then sends only the groups with a lifetime", async () => {
    post.mockResolvedValue({ status: "confirmed" });
    renderWithProviders(<CaseDataContext caseId="c1" remediationKind="migrate_cryptography" dataContext={CONTEXT} />);
    expect(post).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId("ctem-case-data-context-confirm"));
    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
    expect(post).toHaveBeenCalledWith("/ctem-cases/c1/data-context/confirm", {
      groups: [{ group_id: "g1", sensitivity_lifetime_years: 10, decryption_horizon_years: 8, classification: "Highly Confidential" }],
    });
  });

  it("marks an out-of-range value invalid and blocks the confirmation", () => {
    renderWithProviders(<CaseDataContext caseId="c1" remediationKind="migrate_cryptography" dataContext={CONTEXT} />);
    const [lifetime] = screen.getAllByTestId("ctem-case-data-context-lifetime");
    fireEvent.change(lifetime, { target: { value: "250" } });
    expect(lifetime.getAttribute("aria-invalid")).toBe("true");
    expect((screen.getByTestId("ctem-case-data-context-confirm") as HTMLButtonElement).disabled).toBe(true);
  });

  it("says inline that no data-security platform is connected", async () => {
    post.mockResolvedValue({ status: "no_provider", reason: "none" });
    renderWithProviders(<CaseDataContext caseId="c1" remediationKind="migrate_cryptography" dataContext={null} />);
    fireEvent.click(screen.getByTestId("ctem-case-data-context-suggest"));
    expect(await screen.findByTestId("ctem-case-data-context-no_provider")).toBeInTheDocument();
    expect(post).toHaveBeenCalledWith("/ctem-cases/c1/data-context/suggest", {});
  });

  it("words a refused confirmation by its status, never the backend's note", () => {
    const t = (id: string) => id;
    expect(confirmRefusal(Object.assign(new Error("raw"), { status: 502 }), t)).toContain("OpenCRQ refused the write");
    expect(confirmRefusal(Object.assign(new Error("raw"), { status: 422 }), t)).toContain("harvest now, decrypt later scenario");
    expect(confirmRefusal(new Error("raw"), t)).toBe("The data context could not be confirmed. Try again.");
  });

  it("shows the confirmed inputs", () => {
    renderWithProviders(
      <CaseDataContext
        caseId="c1"
        remediationKind="migrate_cryptography"
        dataContext={{ suggestion: null, confirmation: { scenario_id: "s1", groups: [], inputs: { sensitivity_lifetime_years: 10, decryption_horizon_years: 8 } } }}
      />,
    );
    expect(screen.getByTestId("ctem-case-data-context-confirmed").textContent).toContain("10 years");
  });
});

describe("data context values", () => {
  it("parses years in range only", () => {
    expect(parseYears("10")).toBe(10);
    expect(parseYears("")).toBeNull();
    expect(parseYears("101")).toBeNull();
    expect(parseYears("-1")).toBeNull();
  });

  it("leaves empty groups out and reports invalid ones", () => {
    const groups = CONTEXT.suggestion?.groups ?? {};
    expect(confirmedGroups(groups, { g1: { lifetime: "12", horizon: "abc" }, g2: { lifetime: "", horizon: "8" } })).toEqual({ groups: [], invalid: ["g1"] });
  });
});
