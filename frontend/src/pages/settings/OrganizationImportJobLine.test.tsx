import { screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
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
  progress: { phase: "software", pages: 31, rows: 12400, total_rows: 12900 },
  result: null,
  error: null,
  error_code: null,
  started_by_email: null,
  ...extra,
});

const minutesAgo = (minutes: number) => new Date(Date.now() - minutes * 60_000).toISOString();

describe("OrganizationImportJobLine (#5216, UX r1 on #5221)", () => {
  it("shows a running import in one line with a spinner and compact counts", () => {
    renderWithProviders(<OrganizationImportJobLine job={job()} />);
    const line = screen.getByTestId("organization-sources.import-running");
    // B3: compact numbers (formatCount), never "12,400" or "12400".
    expect(line.textContent).toContain("Reading software: 12.4K rows, 31 pages");
    expect(line.getAttribute("aria-live")).toBe("polite");
    expect(line.querySelectorAll("button")).toHaveLength(0);
  });

  it("shows a queued import before its first page", () => {
    renderWithProviders(<OrganizationImportJobLine job={job({ state: "queued", progress: null })} />);
    expect(screen.getByTestId("organization-sources.import-queued").textContent).toContain("Import queued");
  });

  it("shows a finished import with its non-zero counts only, compact, and its duration", () => {
    renderWithProviders(
      <OrganizationImportJobLine
        job={job({ state: "done", ended_at: minutesAgo(5), result: { new: 1240, updated: 312, removed: 0, skipped: 4, duration_seconds: 780 } })}
      />,
    );
    const text = screen.getByTestId("organization-sources.import-done").textContent ?? "";
    expect(text).toContain("1.2K new");
    expect(text).toContain("312 updated");
    expect(text).toContain("4 skipped");
    expect(text).not.toContain("removed");
    expect(text).toContain("13 minutes");
    expect(text).toContain("5 minutes ago");
  });

  it("says just now for a run that ended seconds ago", () => {
    renderWithProviders(<OrganizationImportJobLine job={job({ state: "done", ended_at: new Date().toISOString(), result: { new: 2, duration_seconds: 12 } })} />);
    expect(screen.getByTestId("organization-sources.import-done").textContent).toContain("Imported just now: 2 new in 12 seconds");
  });

  it("words a failed import by its code with the platform name, never the backend detail", () => {
    renderWithProviders(
      <OrganizationImportJobLine
        job={job({
          state: "failed",
          source: "opencti",
          ended_at: minutesAgo(2),
          error: "OpenCTI: Could not connect to OpenCTI",
          error_code: "unreachable",
        })}
      />,
    );
    const text = screen.getByTestId("organization-sources.import-failed").textContent ?? "";
    expect(text).toContain("Import failed 2 minutes ago: OpenCTI unreachable");
    expect(text).not.toContain("Could not connect");
  });

  it("draws no Retry button in the line: Retry is in the row's actions menu", () => {
    renderWithProviders(<OrganizationImportJobLine job={job({ state: "failed", ended_at: minutesAgo(1), error: "boom", error_code: "unexpected" })} />);
    expect(screen.getByTestId("organization-sources.import-failed").querySelectorAll("button")).toHaveLength(0);
  });
});
