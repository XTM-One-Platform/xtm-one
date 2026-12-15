import { describe, expect, it } from "vitest";

import fr from "@/i18n/lang/fr.json";
import { runErrorIsNeutral, runErrorText, runHasNeutralReason, runReasonCode, runReasonIsSummary } from "@/lib/run-error-text";

// A minimal ICU-free stand-in for t_i18n over the fr catalog: enough for one {actor}.
const t_fr = (id: string, values?: Record<string, string | number>) =>
  ((fr as Record<string, string>)[id] ?? id).replace(/\{(\w+)\}/g, (_, name: string) => String(values?.[name] ?? ""));

const STALL_SKIP = {
  status: "skipped",
  error: "stall_gone",
  result_summary: "Skipped: the case is already handled (it waits on a gate or a reminder). No model call.",
};

describe("runErrorText", () => {
  it("localises the bulk cancel reason of a cancelled run", () => {
    expect(runErrorText({ status: "cancelled", error: "Cancelled by Admin" }, t_fr)).toBe("Annulée par Admin");
  });

  it("shows any other error as written", () => {
    expect(runErrorText({ status: "failed", error: "Cancelled by Admin" }, t_fr)).toBe("Cancelled by Admin");
    expect(runErrorText({ status: "failed", error: "Timeout after 300s" }, t_fr)).toBe("Timeout after 300s");
  });

  it("reads a skipped run's summary, never its reason code (#5708)", () => {
    expect(runErrorText(STALL_SKIP, t_fr)).toBe(STALL_SKIP.result_summary);
  });

  it("falls back to the error of a skipped run without a summary", () => {
    expect(runErrorText({ status: "skipped", error: "Skipped: quota exceeded: daily cap", result_summary: " " }, t_fr)).toBe(
      "Skipped: quota exceeded: daily cap",
    );
  });

  it("keeps a failed run's error even when it has a summary", () => {
    expect(runErrorText({ status: "failed", error: "Timeout after 300s", result_summary: "Partial work" }, t_fr)).toBe(
      "Timeout after 300s",
    );
  });
});

describe("runErrorIsNeutral", () => {
  it("reads a cancelled, a skipped and an interrupted run as neutral, a failure as an error", () => {
    expect(runErrorIsNeutral({ status: "cancelled", error: "Cancelled by Admin" })).toBe(true);
    expect(runErrorIsNeutral(STALL_SKIP)).toBe(true);
    expect(runErrorIsNeutral({ status: "failed", outcome: "interrupted", error: "Worker restarted" })).toBe(true);
    expect(runErrorIsNeutral({ status: "failed", error: "Timeout after 300s" })).toBe(false);
  });
});

describe("runReasonCode", () => {
  it("keeps a skipped run's machine code apart for support", () => {
    expect(runReasonIsSummary(STALL_SKIP)).toBe(true);
    expect(runReasonCode(STALL_SKIP)).toBe("stall_gone");
  });

  it("is absent when the line already shows the error itself", () => {
    const quota = { status: "skipped", error: "Skipped: quota exceeded: cap", result_summary: "Skipped: quota exceeded: cap" };
    expect(runReasonCode(quota)).toBeNull();
    expect(runReasonCode({ status: "skipped", error: "stall_gone", result_summary: null })).toBeNull();
    expect(runReasonIsSummary({ status: "skipped", error: "stall_gone", result_summary: null })).toBe(false);
    expect(runReasonCode({ status: "failed", error: "Timeout", result_summary: "x" })).toBeNull();
  });
});

describe("runHasNeutralReason", () => {
  it("shows the reason card for a skipped run with a summary and no error", () => {
    const duplicate = { status: "skipped", error: null, result_summary: "Skipped: duplicate event, already handled." };
    expect(runHasNeutralReason(duplicate)).toBe(true);
    expect(runReasonCode(duplicate)).toBeNull();
    expect(runHasNeutralReason(STALL_SKIP)).toBe(true);
    expect(runHasNeutralReason({ status: "cancelled", error: "Cancelled by Admin" })).toBe(true);
  });

  it("is false without a reason or for a failure", () => {
    expect(runHasNeutralReason({ status: "skipped", error: null, result_summary: "  " })).toBe(false);
    expect(runHasNeutralReason({ status: "cancelled", error: null })).toBe(false);
    expect(runHasNeutralReason({ status: "failed", error: "Timeout" })).toBe(false);
  });
});
