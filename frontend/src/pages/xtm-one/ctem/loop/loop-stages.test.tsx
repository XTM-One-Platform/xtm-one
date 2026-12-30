// #838: the CTEM loop is never hidden. A signal shows in Live activity with its
// path, lens, state and why, and opens its loop trace.

import { describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";

import type { CtemSignal } from "@/hooks/api/useCtemSignalsApi";
import { renderWithProviders } from "@/testing/providers";
import { eventStatus, mergeActivity, signalActivity, type ActivityEvent } from "../activity-feed";
import { ActivityFeed } from "../ActivityFeed";
import { currentStage, LOOP_STAGES, signalLoop } from "./loop-stages";
import { DecisionReason, decisionSentence, gateStep, nextStepSentence, signalStateLabel } from "./DecisionReason";

const ID = "11111111-2222-3333-4444-555555555555";
const t = (id: string) => id;

function signal(over: Partial<CtemSignal> = {}): CtemSignal {
  return {
    id: ID,
    trigger_path: "new_vulnerability",
    trigger_path_label: "New vulnerability on a running version",
    lens: "world",
    source: { provider: "opencti", external_id: "vuln--1" },
    subject: { kind: "vulnerability", ref: "CVE-2026-123633", label: "CVE-2026-123633" },
    observed_at: "2026-11-21T08:00:00Z",
    first_seen_at: "2026-11-21T08:00:00Z",
    last_seen_at: "2026-11-21T08:05:00Z",
    seen_count: 1,
    evidence: {},
    state: "new",
    decision: null,
    case_id: null,
    recorded_via: "api",
    ...over,
  };
}

describe("signalLoop", () => {
  it("draws ten stages", () => {
    expect(LOOP_STAGES).toHaveLength(10);
    expect(signalLoop(signal())).toHaveLength(10);
  });

  it("a new signal passed intake and waits for reconcile", () => {
    const stages = signalLoop(signal());
    expect(stages[0]).toMatchObject({ key: "signal", status: "passed", at: "2026-11-21T08:00:00Z" });
    expect(currentStage(stages)).toMatchObject({ key: "reconcile", status: "current" });
    expect(stages.slice(2).every((s) => s.status === "not_reached")).toBe(true);
  });

  it("a watchlisted signal stops at the scope gate", () => {
    const stages = signalLoop(signal({ state: "watchlist", decision: { outcome: "watchlist", reason_code: "x", decided_at: "2026-11-21T08:06:00Z" } }));
    expect(stages[1].status).toBe("passed");
    expect(currentStage(stages)).toMatchObject({ key: "scope", status: "stopped", at: "2026-11-21T08:06:00Z" });
  });

  it("a discarded signal stops at reconcile; a case-opened one waits at prioritize", () => {
    expect(currentStage(signalLoop(signal({ state: "discarded" })))).toMatchObject({ key: "reconcile", status: "stopped" });
    expect(currentStage(signalLoop(signal({ state: "case_opened" })))).toMatchObject({ key: "prioritize", status: "current" });
  });
});

// #4447: the stages after "Case opened" follow the signal's case, read with the signal.
describe("signalLoop with the case's progress", () => {
  const opened = (progress: CtemSignal["case_progress"]) =>
    signal({ state: "case_opened", case_id: "case-1", decision: { outcome: "case", decided_at: "2026-11-21T08:06:00Z" }, case_progress: progress });
  const statuses = (stages: ReturnType<typeof signalLoop>) => Object.fromEntries(stages.map((s) => [s.key, s.status]));

  it("a case waiting on a decision passed Prioritize and Validate and waits at Decide", () => {
    const stages = signalLoop(
      opened({
        stage: "decide",
        status: "current",
        case_state: "waiting_decision",
        resolution_kind: null,
        reached: { prioritize: "2026-11-21T08:07:00Z", validate: "2026-11-22T08:00:00Z", decide: "2026-11-23T08:00:00Z" },
      }),
    );
    expect(statuses(stages)).toMatchObject({ case: "passed", prioritize: "passed", validate: "passed", decide: "current", mobilize: "not_reached", close: "not_reached" });
    expect(currentStage(stages)).toMatchObject({ key: "decide", at: "2026-11-23T08:00:00Z" });
    expect(stages.find((s) => s.key === "validate")?.at).toBe("2026-11-22T08:00:00Z");
  });

  it("a case resolved by a fix passed every stage through Close and feed back", () => {
    const stages = signalLoop(
      opened({
        stage: "close",
        status: "passed",
        case_state: "resolved",
        resolution_kind: "fixed",
        reached: {
          prioritize: null,
          validate: "2026-11-22T08:00:00Z",
          decide: "2026-11-23T08:00:00Z",
          mobilize: "2026-11-24T08:00:00Z",
          retest: "2026-11-24T20:00:00Z",
          close: "2026-11-25T08:00:00Z",
        },
      }),
    );
    expect(stages.every((s) => s.status === "passed")).toBe(true);
    expect(currentStage(stages)).toBeUndefined();
    expect(stages[9]).toMatchObject({ key: "close", at: "2026-11-25T08:00:00Z" });
  });

  it("a stage the case went past without entering is skipped, never passed (UX round 1 B1)", () => {
    const stages = signalLoop(
      opened({
        stage: "close",
        status: "stopped",
        case_state: "resolved",
        resolution_kind: "not_relevant",
        reached: { prioritize: "2026-11-21T08:07:00Z", decide: "2026-11-23T08:00:00Z", close: "2026-11-25T08:00:00Z" },
      }),
    );
    expect(statuses(stages)).toMatchObject({
      prioritize: "passed",
      validate: "skipped",
      decide: "passed",
      mobilize: "skipped",
      retest: "skipped",
      close: "stopped",
    });
    expect(stages.filter((s) => s.status === "skipped").every((s) => s.at === null)).toBe(true);
    expect(currentStage(stages)).toMatchObject({ key: "close", status: "stopped" });
  });

  it("a case closed as accepted risk stops at Close and feed back", () => {
    const stages = signalLoop(opened({ stage: "close", status: "stopped", case_state: "accepted_risk", resolution_kind: "accepted_risk", reached: {} }));
    expect(currentStage(stages)).toMatchObject({ key: "close", status: "stopped" });
  });

  it("without the case's progress the signal waits at Prioritize as before", () => {
    expect(currentStage(signalLoop(signal({ state: "case_opened", case_progress: null })))).toMatchObject({ key: "prioritize", status: "current" });
  });
});

// #6305: a signal that joined a case open for days never shows the case's earlier stage dates as its own.
describe("signalLoop of a signal that joined an older case", () => {
  const joined = signal({
    state: "case_opened",
    case_id: "case-1",
    first_seen_at: "2026-12-20T07:31:00Z",
    decision: { outcome: "case", decided_at: "2026-12-20T07:32:00Z" },
    case_progress: {
      stage: "mobilize",
      status: "current",
      case_state: "remediating",
      resolution_kind: null,
      reached: { prioritize: "2026-12-14T09:00:00Z", validate: "2026-12-12T09:00:00Z", decide: "2026-12-12T10:00:00Z", mobilize: "2026-12-16T09:00:00Z" },
      joined_at: "2026-12-20T07:32:00Z",
      case_opened_at: "2026-12-10T09:00:00Z",
    },
  });

  it("marks every stage the case finished before the join as the case's, never the signal's", () => {
    const stages = signalLoop(joined);
    const byKey = Object.fromEntries(stages.map((s) => [s.key, s]));
    for (const key of ["prioritize", "validate", "decide"]) expect(byKey[key].beforeJoin).toBe(true);
    expect(byKey.prioritize.at).toBe("2026-12-14T09:00:00Z");
    const join = Date.parse("2026-12-20T07:32:00Z");
    const ownEarlier = stages.slice(4).filter((s) => s.status === "passed" && !s.beforeJoin && s.at !== null && Date.parse(s.at) < join);
    expect(ownEarlier).toEqual([]);
  });

  // #6317 UX round 1 B1: the case still waits at its current stage after the join, so that row stays the signal's.
  it("the current stage reached before the join has no beforeJoin", () => {
    const mobilize = signalLoop(joined).find((s) => s.key === "mobilize");
    expect(mobilize).toMatchObject({ status: "current", at: "2026-12-16T09:00:00Z" });
    expect(mobilize?.beforeJoin).toBeUndefined();
  });

  it("a stopped stage reached before the join has no beforeJoin", () => {
    const close = signalLoop({
      ...joined,
      case_progress: { ...joined.case_progress!, stage: "close", status: "stopped", case_state: "accepted_risk", resolution_kind: "accepted_risk", reached: { ...joined.case_progress!.reached, close: "2026-12-18T09:00:00Z" } },
    }).find((s) => s.key === "close");
    expect(close?.status).toBe("stopped");
    expect(close?.beforeJoin).toBeUndefined();
  });

  it("reads Joined the case at its own join time, the case's opening beside it", () => {
    const caseStage = signalLoop(joined).find((s) => s.key === "case");
    expect(caseStage).toMatchObject({ label: "Joined the case", status: "passed", at: "2026-12-20T07:32:00Z", caseOpenedAt: "2026-12-10T09:00:00Z" });
  });

  it("a stage the case reached after the join keeps its plain line", () => {
    const later = signalLoop({
      ...joined,
      case_progress: { ...joined.case_progress!, reached: { ...joined.case_progress!.reached, mobilize: "2026-12-21T09:00:00Z" } },
    }).find((s) => s.key === "mobilize");
    expect(later).toMatchObject({ status: "current", at: "2026-12-21T09:00:00Z" });
    expect(later?.beforeJoin).toBeUndefined();
  });

  it("a signal that opened its case renders exactly as before", () => {
    const progress = {
      stage: "decide" as const,
      status: "current" as const,
      case_state: "waiting_decision",
      resolution_kind: null,
      reached: { prioritize: "2026-11-21T08:06:00Z", validate: "2026-11-22T08:00:00Z", decide: "2026-11-23T08:00:00Z" },
    };
    const base = signal({ state: "case_opened", case_id: "case-1", decision: { outcome: "case", decided_at: "2026-11-21T08:06:00Z" } });
    const before = signalLoop({ ...base, case_progress: progress });
    const after = signalLoop({ ...base, case_progress: { ...progress, joined_at: "2026-11-21T08:06:00Z", case_opened_at: "2026-11-21T08:06:00Z" } });
    expect(after).toEqual(before);
    expect(after.some((s) => s.beforeJoin || s.caseOpenedAt)).toBe(false);
  });
});

describe("decisionSentence", () => {
  it("never leaves the why empty", () => {
    expect(decisionSentence(null, t)).toBe("Waiting for reconcile");
    expect(decisionSentence({ reason_code: "unknown_code" }, t)).toBe("Reason not available in this version");
    // A decided record of an older shape (no code) is decided, never "waiting".
    expect(decisionSentence({ outcome: "discarded", reason: "contradicted by this signal" }, t)).toBe("Reason not available in this version");
  });

  // #851 UX round 2 B4: a decided signal says why, from the CTEM-02 record.
  it("reads the reason code of each decided outcome", () => {
    expect(decisionSentence({ outcome: "discarded", reason_code: "contradicted_by_evidence", reason_params: {} }, t)).toBe(
      "Contradicted by the verdict of its own source",
    );
    expect(decisionSentence({ outcome: "to_validate", reason_code: "subject_unresolved", reason_params: {} }, t)).toBe("Not in your inventory");
    // #2628: an unproven CVE match says the running version was not verified.
    expect(decisionSentence({ outcome: "to_validate", reason_code: "version_not_verified", reason_params: { assets: 3 } }, t)).toMatch(
      /^Version not verified/,
    );
    expect(nextStepSentence({ outcome: "to_validate", reason_code: "version_not_verified" }, t)).toBe(
      "Becomes a case once an asset reports the affected product with its version",
    );
    // #6614: a name several assets share, only one of them linked to a primary asset.
    const shared = { outcome: "to_validate" as const, reason_code: "asset_name_shared", reason_params: { name: "lapt-old", assets: 2 } };
    expect(decisionSentence(shared, t)).toMatch(/named \{name\}, and the signal does not say if it is the one linked to a primary asset$/);
    expect(nextStepSentence(shared, t)).toBe("Decided again once your inventory or a new sighting tells these assets apart");
    expect(decisionSentence({ outcome: "discarded", reason_code: "dismissed_by_user", reason_params: { by: "Ana" } }, t)).toBe("Dismissed by {by}");
    const watch = { outcome: "watchlist", reason_code: "below_scope_threshold", reason_params: { criticality: "low", threshold: "high" } };
    const seen: Record<string, string | number>[] = [];
    const capture = (id: string, values?: Record<string, string | number>) => {
      if (values) seen.push(values);
      return id;
    };
    expect(decisionSentence(watch, capture)).toBe("Criticality {criticality} below the scope threshold {threshold}");
    expect(seen[seen.length - 1]).toEqual({ criticality: "Low (criticality)", threshold: "High (criticality)" });
  });

  // #851 UX round 3 B5: a numeric minimum is kept, never blanked by the level lookup.
  it("keeps the numeric minimum of a score below the policy", () => {
    const below = { outcome: "watchlist", reason_code: "score_below_policy", reason_params: { score: "CVSS", value: 5.3, minimum: 7 } };
    const seen: Record<string, string | number>[] = [];
    const capture = (id: string, values?: Record<string, string | number>) => {
      if (values) seen.push(values);
      return id;
    };
    decisionSentence(below, capture);
    expect(seen[seen.length - 1]).toEqual({ score: "CVSS", value: 5.3, minimum: 7 });
  });

  // #7338: no CVSS in any connected module: the source's severity was weighed, and the sentence says so.
  it("says a signal was weighed on its severity when no CVSS was read", () => {
    const below = { outcome: "watchlist", reason_code: "score_below_policy", reason_params: { score: "CVSS", value: "medium", minimum: 7 } };
    const seen: Record<string, string | number>[] = [];
    const capture = (id: string, values?: Record<string, string | number>) => {
      if (values) seen.push(values);
      return id;
    };
    expect(decisionSentence(below, capture)).toBe("Severity {value}, with no CVSS read: below the policy minimum of {minimum}");
    expect(seen[seen.length - 1]).toMatchObject({ value: "Medium (severity)", minimum: 7 });
  });

  // #7338: OpenCRQ not connected at all is no failed read.
  it("names OpenCRQ as not connected, apart from a read that failed", () => {
    const t = (id: string) => id;
    const absent = { outcome: "watchlist", reason_code: "risk_scenario_unreadable", reason_params: { note: "OpenCRQ is not connected", not_connected: 1 } };
    expect(decisionSentence(absent, t)).toBe("A risk scenario is required and OpenCRQ is not connected");
    expect(nextStepSentence(absent, t)).toBe("Becomes a case once OpenCRQ is connected and a risk scenario holds it");
    const failed = { ...absent, reason_params: { note: "OpenCRQ not read: 503" } };
    expect(decisionSentence(failed, t)).not.toBe(decisionSentence(absent, t));
  });

  // #851 UX round 4 B7: the exclusion kind is a word, never the raw identifier.
  it("translates the kind of a policy exclusion", () => {
    const excluded = { outcome: "discarded", reason_code: "excluded_by_policy", reason_params: { kind: "asset_group", value: "DMZ" } };
    const seen: Record<string, string | number>[] = [];
    const capture = (id: string, values?: Record<string, string | number>) => {
      if (values) seen.push(values);
      return id;
    };
    expect(decisionSentence(excluded, capture)).toBe("Excluded by the policy ({kind}: {value})");
    expect(seen[seen.length - 1]).toEqual({ kind: "Asset group", value: "DMZ" });
    decisionSentence({ ...excluded, reason_params: { kind: "product", value: "Nginx" } }, capture);
    expect(seen[seen.length - 1]).toEqual({ kind: "Product", value: "Nginx" });
  });

  // #851 UX round 4 B8: the expiry of an accepted risk goes through the date formatter.
  it("formats the expiry of an accepted risk", () => {
    const accepted = { outcome: "watchlist", reason_code: "accepted_risk", reason_params: { owner: "Lab owner", until: "2027-06-30" } };
    const seen: Record<string, string | number>[] = [];
    const capture = (id: string, values?: Record<string, string | number>) => {
      if (values) seen.push(values);
      return id;
    };
    decisionSentence(accepted, capture, (iso) => `day(${iso})`);
    expect(seen[seen.length - 1]).toEqual({ owner: "Lab owner", until: "day(2027-06-30)" });
  });

  it("draws the accepted-risk expiry as a formatted day in the component", () => {
    renderWithProviders(
      <DecisionReason
        state="watchlist"
        decision={{ outcome: "watchlist", reason_code: "accepted_risk", reason_params: { owner: "Lab owner", until: "2027-06-30" } }}
      />,
    );
    expect(screen.queryByText(/2027-06-30/)).toBeNull();
    expect(screen.getByText(/Accepted risk owned by Lab owner until Jun 30, 2027/)).toBeInTheDocument();
  });
});

describe("decided signals in the trace and the row", () => {
  const decided = (state: CtemSignal["state"], reason_code: string) =>
    signal({ state, decision: { outcome: state, reason_code, reason_params: {}, decided_at: "2026-11-21T08:06:00Z", reconcile: { lenses: ["outside"], confidence: "low", assets: ["vpn-gw-01"] } } });

  it("a discarded signal reads its reason in the row, never waiting", () => {
    renderWithProviders(<ActivityFeed events={signalActivity([decided("discarded", "contradicted_by_evidence")])} onOpenSignal={vi.fn()} />);
    expect(screen.queryByText(/Waiting for reconcile/)).toBeNull();
    expect(screen.getByText(/Contradicted by the verdict of its own source/)).toBeInTheDocument();
  });

  it("a watchlist signal stops at the scope gate and a case-bound one waits at the case step", () => {
    expect(currentStage(signalLoop(decided("watchlist", "below_scope_threshold")))).toMatchObject({ key: "scope", status: "stopped" });
    const toCase = signal({ state: "confirmed", decision: { outcome: "case", reason_code: "in_scope", decided_at: "2026-11-21T08:06:00Z" } });
    expect(currentStage(signalLoop(toCase))).toMatchObject({ key: "case", status: "current" });
    // #1505: an unmatched signal is parked at reconcile, no fault, never "Stopped".
    expect(currentStage(signalLoop(decided("to_validate", "subject_unresolved")))).toMatchObject({ key: "reconcile", status: "parked" });
  });

  // #6328 UX round 1 B1: a signal the case step parked after the gate passed its reconcile and scope gate.
  it.each(["upgrade_asset_not_running_product", "pir_desk_hits_no_case"])("parks a %s signal at the case step, never at reconcile", (code) => {
    const stages = signalLoop(decided("to_validate", code));
    expect(stages.find((s) => s.key === "reconcile")?.status).toBe("passed");
    expect(stages.find((s) => s.key === "scope")?.status).toBe("passed");
    expect(currentStage(stages)).toMatchObject({ key: "case", status: "parked" });
    const step = gateStep("case", "parked", "to_validate", decided("to_validate", code).decision, t);
    expect(step?.decision).toBe("Waiting for a case");
    expect(step?.next).toBeTruthy();
    expect(signalStateLabel("to_validate", decided("to_validate", code).decision)).toBe("Waiting for a case");
  });

  it("labels an unmatched signal as such, never as a task to validate (#1505)", () => {
    renderWithProviders(<DecisionReason state="to_validate" decision={decided("to_validate", "subject_unresolved").decision} />);
    expect(screen.getByText("Unmatched")).toBeInTheDocument();
    expect(screen.queryByText(/To validate/)).toBeNull();
  });

  it("lists the decision inputs with labels", () => {
    renderWithProviders(<DecisionReason state="to_validate" decision={decided("to_validate", "subject_unresolved").decision} showInputs />);
    const inputs = screen.getByTestId("ctem-decision-inputs");
    expect(inputs).toHaveTextContent("Lenses");
    expect(inputs).toHaveTextContent("Outside");
    expect(inputs).toHaveTextContent("Matched assets");
    expect(inputs).toHaveTextContent("vpn-gw-01");
  });

  // #851 UX round 3 B6: lens and policy rules in words, passed or failed as text.
  it("labels the lens and the policy checks, never raw identifiers", () => {
    const decision = {
      outcome: "watchlist",
      reason_code: "score_below_policy",
      reason_params: { score: "CVSS", value: 5.3, minimum: 7 },
      reconcile: { lenses: ["world"] },
      policy_checks: [
        { rule: "cvss_min", value: 5.3, threshold: 7, passed: false },
        { rule: "internet_exposure_required", value: true, passed: true },
      ],
    };
    renderWithProviders(<DecisionReason state="watchlist" decision={decision} showInputs />);
    const inputs = screen.getByTestId("ctem-decision-inputs");
    expect(inputs).toHaveTextContent("World");
    expect(inputs).toHaveTextContent("CVSS minimum: failed");
    expect(inputs).toHaveTextContent("Internet exposure required: passed");
    expect(inputs).not.toHaveTextContent("cvss_min");
    expect(screen.getByText("CVSS 5.3 below the policy minimum 7")).toBeInTheDocument();
  });
});

// #874: every stopped signal says what would make it a case; the inputs say
// whether an asset matched and how the criticality compares with the threshold.
describe("what would make it a case", () => {
  const below = {
    outcome: "watchlist",
    reason_code: "below_scope_threshold",
    reason_params: { criticality: "medium", threshold: "high" },
    reconcile: { assets: ["vpn-gw-01"], lenses: ["world", "outside"] },
    scope: { criticality: "medium", threshold: "high", risk_scenarios: [] },
  };

  it("names the next step of each stopped outcome, none for a case or an unknown code", () => {
    expect(nextStepSentence(below, t)).toBe("Becomes a case if criticality rises to {threshold}");
    expect(nextStepSentence({ outcome: "to_validate", reason_code: "subject_unresolved" }, t)).toBe(
      "It stays here until your inventory holds it",
    );
    expect(nextStepSentence({ outcome: "case", reason_code: "in_scope" }, t)).toBeNull();
    expect(nextStepSentence({ outcome: "watchlist", reason_code: "later_code" }, t)).toBeNull();
    expect(nextStepSentence(null, t)).toBeNull();
  });

  it("names the unmatched retention window as the next step, the inventory sentence when it is 0 (#2726)", () => {
    const unmatched = { outcome: "to_validate" as const, reason_code: "subject_unresolved" };
    const withCount = (id: string, values?: Record<string, unknown>) => `${id}|${String(values?.count ?? "")}`;
    expect(nextStepSentence(unmatched, withCount, undefined, 30)).toBe(
      "Deleted if not seen for {count, plural, one {# day} other {# days}}, decided again at its next sighting|30",
    );
    expect(nextStepSentence(unmatched, t, undefined, 0)).toBe("It stays here until your inventory holds it");
    expect(nextStepSentence(below, t, undefined, 30)).toBe("Becomes a case if criticality rises to {threshold}");
  });

  it("draws the next step and the criticality against the threshold in the trace", () => {
    renderWithProviders(<DecisionReason state="watchlist" decision={below} showInputs />);
    expect(screen.getByTestId("ctem-decision-next-step")).toHaveTextContent("Becomes a case if criticality rises to High");
    const inputs = screen.getByTestId("ctem-decision-inputs");
    expect(inputs).toHaveTextContent("Medium (criticality), below High (criticality)");
    expect(inputs).toHaveTextContent("2 lenses agree");
  });

  it("says no asset matched on an unresolved subject, and draws no next step on a row", () => {
    const unresolved = { outcome: "to_validate", reason_code: "subject_unresolved", reconcile: { assets: [], lenses: ["world"] } };
    const { unmount } = renderWithProviders(<DecisionReason state="to_validate" decision={unresolved} showInputs />);
    expect(screen.getByTestId("ctem-decision-inputs")).toHaveTextContent("None matched");
    unmount();
    renderWithProviders(<DecisionReason state="to_validate" decision={unresolved} />);
    expect(screen.queryByTestId("ctem-decision-next-step")).toBeNull();
  });
});

describe("signal rows in Live activity", () => {
  it("joins the deterministic events newest first, and a moving signal pulses", () => {
    const signals = signalActivity([signal()]);
    const older: ActivityEvent = { kind: "posture_synced", id: "posture", at: "2026-11-21T07:00:00Z", covered: 4, total: 5 };
    const feed = mergeActivity(signals, [older]);
    expect(feed.map((e) => e.kind)).toEqual(["signal_received", "posture_synced"]);
    expect(eventStatus(feed[0])).toBe("running");
    expect(eventStatus(signalActivity([signal({ state: "watchlist" })])[0])).toBe("partial");
  });

  it("shows path, lens, state and why, and opens the trace", () => {
    const open = vi.fn();
    renderWithProviders(<ActivityFeed events={signalActivity([signal()])} onOpenSignal={open} />);
    expect(screen.getByText("Signal received: CVE-2026-123633")).toBeInTheDocument();
    expect(screen.getByText("New vulnerability on a running version · World · New · Waiting for reconcile")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Show CVE-2026-123633 in the loop" }));
    expect(open).toHaveBeenCalledWith(ID);
  });

  // #851 UX round 1 A3: the dot of a signal reads its state, never the run wording.
  it("reads the signal state for the status dot", () => {
    renderWithProviders(<ActivityFeed events={signalActivity([signal({ state: "watchlist" })])} onOpenSignal={vi.fn()} />);
    const status = screen.getByTestId("activity-row-status");
    expect(status).toHaveTextContent("Watchlist");
    expect(status).not.toHaveTextContent("Partial");
  });

  it("names the wait of a listed asset, and its port count compact with the exact one kept (#6698)", () => {
    const row = (over: Parameters<typeof signal>[0]) => {
      const view = renderWithProviders(<ActivityFeed events={signalActivity([signal(over)])} onOpenSignal={vi.fn()} />);
      return view;
    };
    const waiting = { outcome: "to_validate", reason_code: "exposure_not_confirmed", reason_params: { open_port: "unnamed" } };
    const { unmount } = row({ state: "to_validate", decision: waiting } as Parameters<typeof signal>[0]);
    expect(screen.getByTestId("activity-row-status")).toHaveTextContent("Waiting for port name");
    unmount();
    const settled = { outcome: "discarded", reason_code: "no_open_port", reason_params: { count: 65535, protocols: "TCP" } };
    row({ state: "discarded", decision: settled } as Parameters<typeof signal>[0]);
    const detail = screen.getByText(/65\.5K ports scanned over TCP/);
    expect(detail).toHaveAttribute("data-full-text", expect.stringContaining("65,535 ports scanned over TCP"));
  });

  it("keeps the other rows read-only", () => {
    const older: ActivityEvent = { kind: "posture_synced", id: "posture", at: "2026-11-21T07:00:00Z", covered: 4, total: 5 };
    renderWithProviders(<ActivityFeed events={[older]} onOpenSignal={vi.fn()} />);
    expect(screen.queryByRole("button")).toBeNull();
  });
});
