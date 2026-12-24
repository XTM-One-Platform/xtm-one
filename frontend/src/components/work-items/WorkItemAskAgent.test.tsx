import { describe, expect, it } from "vitest";

import {
  askPending,
  askRefusal,
  explainPrompt,
  offersAskTheAgent,
  recommendedOption,
  sentToast,
  unappliedAnswerToast,
  waitsForDecision,
} from "@/components/work-items/WorkItemAskAgent";
import { CLOSE_EFFECTS, REQUEUE_EFFECT, STALE_REASON_LABELS, staleBadgeText, staleReasonText } from "@/lib/work-item-effects";

const identity = (text: string, values?: Record<string, string | number>) =>
  text.replace(/\{(\w+)\}/g, (_, key: string) => String(values?.[key] ?? `{${key}}`));

const blocked = { id: "item-1", title: "Waits on PR 12", needs_human: false, status: "blocked" as const };

describe("Ask the agent on every item (#9879)", () => {
  it("is offered on every unfinished status and never on a finished one", () => {
    for (const status of ["open", "claimed", "in_progress", "blocked"] as const) {
      expect(offersAskTheAgent({ status })).toBe(true);
    }
    expect(offersAskTheAgent({ status: "done" })).toBe(false);
    expect(offersAskTheAgent({ status: "cancelled" })).toBe(false);
  });

  it("words Explain around the wait, naming the item by its title only (#4884)", () => {
    const item = { ...blocked, id: "5bbc4c60-739d-400e-8356-9f735f3994f7" };
    const prompt = explainPrompt(identity, item);
    expect(prompt).toContain('"Waits on PR 12"');
    expect(prompt).toContain("what it waits for");
    expect(prompt).not.toContain(item.id);
    expect(prompt).not.toMatch(/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/);
    expect(explainPrompt(identity, { ...item, needs_human: true })).not.toContain(item.id);
  });

  it("keeps the decision wording on an item waiting for the reader", () => {
    const deciding = { ...blocked, needs_human: true };
    expect(explainPrompt(identity, deciding)).toContain("the decision, the options");
  });
});

describe("a send waits for its agent once (#774)", () => {
  const at = "2026-11-20T22:00:00Z";
  const now = Date.parse(at) + 60_000;
  it("is pending while nothing moved and under ten minutes passed", () => {
    expect(askPending({ payload: { _ask: { at } }, last_activity_at: at }, now)).toBe(true);
  });
  it("is over once the item moved, after ten minutes, or with no send", () => {
    expect(askPending({ payload: { _ask: { at } }, last_activity_at: "2026-11-20T22:00:30Z" }, now)).toBe(false);
    expect(askPending({ payload: { _ask: { at } }, last_activity_at: at }, Date.parse(at) + 11 * 60_000)).toBe(false);
    expect(askPending({ payload: {}, last_activity_at: at }, now)).toBe(false);
  });
});

describe("a refused ask says why (#4111)", () => {
  it("sends a decision to its card, a pending send to waiting, anything else to a reload", () => {
    expect(askRefusal("this work item waits for a decision: pick an option on its card")).toBe("decide");
    expect(askRefusal("this work item waits for a decision with no recommended option: pick one on its card")).toBe("decide");
    expect(askRefusal("already sent, waiting for Loop")).toBe("already");
    expect(askRefusal("Loop is disabled: enable it, or reassign the work item")).toBe("other");
    // The run could not be given the item's tools (#6475): the texts of ask_refusal_text.
    expect(askRefusal("Loop is denied the tools that claim, read and complete a work item: nothing was sent")).toBe("tools");
    expect(askRefusal("Loop is a personal agent, which may only read this company-managed item: nothing was sent")).toBe("read_only");
  });
});

describe("an ask on a decision says what it does (#4111, UX #4114 B1 B2)", () => {
  const options = [
    { key: "A", label: "Mobilize", effect: "runs it" },
    { key: "B", label: "Archive", effect: "closes it" },
  ];
  const decision = { needs_human: true, ask: { question: "Go?", context: "c", options, recommendation: "A" } };

  it("knows a decision with options, and its recommended option", () => {
    expect(waitsForDecision(decision as never)).toBe(true);
    expect(recommendedOption(decision as never)).toEqual({ key: "A", label: "Mobilize" });
    expect(waitsForDecision({ ...decision, needs_human: false } as never)).toBe(false);
    expect(waitsForDecision({ needs_human: true, ask: null } as never)).toBe(false);
    expect(recommendedOption({ ...decision, ask: { ...decision.ask, recommendation: null } } as never)).toBeNull();
  });

  it("never says the agent applies an answer its disabled owner cannot take, and names it (#5996)", () => {
    const disabled = sentToast(
      identity,
      { via: "answer", agent: { name: "Loop" }, item: { answer_warning: "owner_disabled", answer_warning_agent: "Loop" } },
      "Mobilize",
    );
    expect(disabled.title).toBe("Answer recorded, not applied yet");
    expect(disabled.variant).toBe("warning");
    expect(disabled.description).toContain("Loop is disabled");
    const deactivated = unappliedAnswerToast(identity, { answer_warning: "owner_deactivated", answer_warning_agent: "Loop" });
    expect(deactivated?.description).toContain("The account that owns Loop is deactivated");
    // The run could not be given the item's tools (#6475): no run started, and the card says why.
    const denied = unappliedAnswerToast(identity, { answer_warning: "owner_tools_denied", answer_warning_agent: "Loop" });
    expect(denied?.description).toContain("Loop is not allowed to use the work item tools");
    const readOnly = unappliedAnswerToast(identity, { answer_warning: "owner_read_only", answer_warning_agent: "Loop" });
    expect(readOnly?.description).toContain("Loop may only read this work item");
    // Another personal agent would be refused the same way: the remedy names a company-managed one.
    expect(readOnly?.description).toContain("goes to a company-managed agent");
  });

  it("never blames automations that are off: an answer the platform applies is sent (#5996)", () => {
    expect(unappliedAnswerToast(identity, {})).toBeNull();
    expect(unappliedAnswerToast(identity, { answer_warning: "no_enabled_consumer" })).toBeNull();
    const sent = sentToast(identity, { via: "answer", agent: { name: "Loop" }, item: {} }, "Mobilize");
    expect(sent.variant).toBe("success");
    expect(sent.description).not.toContain("automations");
  });

  it("names the option answered, and keeps Sent for a plain item", () => {
    expect(sentToast(identity, { via: "answer", agent: { name: "Loop" }, item: {} }, "Mobilize").title).toBe("Answered: Mobilize");
    const plain = sentToast(identity, { via: "run", agent: { name: "Loop" } }, null);
    expect(plain.title).toBe("Sent to Loop");
    expect(plain.variant).toBe("success");
  });
});

describe("effects spelled out (#9879)", () => {
  it("says what each close and the requeue do to the owner agent", () => {
    expect(CLOSE_EFFECTS.done).toContain("does not run it again");
    expect(CLOSE_EFFECTS.done).toContain("It's solved");
    expect(CLOSE_EFFECTS.cancelled).toContain("no completion");
    expect(REQUEUE_EFFECT).toContain("runs it again");
  });

  it("names the server's stale reason, else the generic one", () => {
    expect(staleReasonText(identity, { stale_reason: "wait_never_releases" })).toBe(STALE_REASON_LABELS.wait_never_releases);
    expect(staleReasonText(identity, { stale_reason: null })).toBe("Needs attention.");
  });

  it("puts the stale cause on the badge, never on hover only", () => {
    expect(staleBadgeText(identity, { stale_reason: "past_due" })).toBe("Past due");
    expect(staleBadgeText(identity, { stale_reason: "wait_never_releases" })).toBe("Never released");
    expect(staleBadgeText(identity, { stale_reason: "ref_wait_quiet" })).toBe("Reference quiet");
    expect(staleBadgeText(identity, { stale_reason: "quiet" })).toBe("Quiet for a day");
    expect(staleBadgeText(identity, { stale_reason: null })).toBe("Stale");
  });
});
