import { fireEvent, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { OrganizationImportJob } from "@/hooks/api/useOrganizationContextApi";
import { renderWithProviders } from "@/testing/providers";
import { OrganizationImportJobLine } from "./OrganizationImportJobLine";

const job = (extra: Partial<OrganizationImportJob> = {}): OrganizationImportJob => ({
  id: "job-1",
  section: "assets",
  source: "defender",
  state: "running",
  keep_in_sync: true,
  queued_at: "2026-12-12T17:00:00Z",
  started_at: "2026-12-12T17:00:01Z",
  ended_at: null,
  progress: { phase: "software", pages: 3, rows: 12400, total_rows: 12900 },
  result: null,
  error: null,
  started_by_email: null,
  ...extra,
});

describe("OrganizationImportJobLine (#5216)", () => {
  it("shows a running import with a spinner and what it read so far", () => {
    renderWithProviders(<OrganizationImportJobLine job={job()} />);
    const line = screen.getByTestId("organization-sources.import-running");
    expect(line.textContent).toContain("Importing");
    expect(line.textContent).toContain("Reading software");
    expect(line.textContent).toContain("12,400 rows");
    expect(line.textContent).toContain("3 pages");
    expect(line.getAttribute("aria-live")).toBe("polite");
  });

  it("shows a queued import before its first page", () => {
    renderWithProviders(<OrganizationImportJobLine job={job({ state: "queued", progress: null })} />);
    expect(screen.getByTestId("organization-sources.import-running").textContent).toContain("Import queued");
  });

  it("shows a finished import with its counts and duration", () => {
    renderWithProviders(
      <OrganizationImportJobLine
        job={job({ state: "done", ended_at: new Date().toISOString(), result: { new: 4, updated: 2, removed: 1, skipped: 0, duration_seconds: 125 } })}
      />,
    );
    const line = screen.getByTestId("organization-sources.import-done");
    expect(line.textContent).toContain("4 new, 2 updated, 1 removed, 0 skipped");
    expect(line.textContent).toContain("2 minutes");
  });

  it("shows a failed import with its reason and runs it again on Retry", () => {
    const onRetry = vi.fn();
    renderWithProviders(
      <OrganizationImportJobLine
        job={job({ state: "failed", ended_at: new Date().toISOString(), error: "The import passed its limit of 30 minutes and was stopped." })}
        onRetry={onRetry}
      />,
    );
    expect(screen.getByTestId("organization-sources.import-failed").textContent).toContain("The import passed its limit of 30 minutes and was stopped.");
    fireEvent.click(screen.getByTestId("organization-sources.import-retry"));
    expect(onRetry).toHaveBeenCalledTimes(1);
  });

  it("offers no Retry to a reader", () => {
    renderWithProviders(<OrganizationImportJobLine job={job({ state: "failed", ended_at: new Date().toISOString(), error: "boom" })} />);
    expect(screen.queryByTestId("organization-sources.import-retry")).toBeNull();
  });
});
