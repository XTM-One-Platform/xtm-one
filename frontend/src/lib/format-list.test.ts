import { describe, expect, it } from "vitest";

import { formatList, formatListSlots, type ListSlot } from "./format-list";

/** The slots joined back to text, each item written as its name. */
function joined(slots: ListSlot[], items: readonly string[]): string {
  return slots.map((s) => (s.kind === "item" ? items[s.index] : s.text)).join("");
}

describe("formatList", () => {
  it("joins in the viewer's language", () => {
    expect(formatList(["Alpha", "Beta", "Gamma"], "en")).toBe("Alpha, Beta, and Gamma");
    expect(formatList(["Alpha", "Beta"], "fr")).toBe("Alpha et Beta");
    expect(formatList(["Alpha", "Beta"], "es")).toBe("Alpha y Beta");
    // The CE splash headline names the modules this way (#5185, UX round 1 B1).
    expect(formatList(["OpenCTI", "OpenAEV", "OpenCRQ"], "ja")).toBe("OpenCTI、OpenAEV、OpenCRQ");
    expect(formatList(["OpenCTI", "OpenAEV", "OpenCRQ"], "es")).toBe("OpenCTI, OpenAEV y OpenCRQ");
  });

  it("joins with 'or' after a negation when asked for a disjunction (UX #5367 B4)", () => {
    expect(formatList(["question", "owner", "cadence"], "en", "disjunction")).toBe("question, owner, or cadence");
    expect(formatList(["question", "responsable"], "fr", "disjunction")).toBe("question ou responsable");
    expect(formatList(["pregunta", "responsable"], "es", "disjunction")).toBe("pregunta o responsable");
    expect(formatList(["Alpha", "Beta"], "not a locale!", "disjunction")).toBe("Alpha, Beta");
  });

  it("returns a single name alone and nothing for none", () => {
    expect(formatList(["Alpha"], "en")).toBe("Alpha");
    expect(formatList([], "en")).toBe("");
  });

  it("falls back to a comma join on a locale the runtime rejects", () => {
    expect(formatList(["Alpha", "Beta"], "not a locale!")).toBe("Alpha, Beta");
  });
});

describe("formatListSlots", () => {
  const names = ["Alpha", "Beta", "Gamma"];

  it("gives each item by index and the locale's separators (#5355, UX round 1 B1)", () => {
    expect(joined(formatListSlots(names, "en"), names)).toBe("Alpha, Beta, and Gamma");
    expect(joined(formatListSlots(names, "fr"), names)).toBe("Alpha, Beta et Gamma");
    expect(joined(formatListSlots(names, "ja"), names)).toBe("Alpha、Beta、Gamma");
    expect(formatListSlots(names, "ja")).toEqual([
      { kind: "item", index: 0 },
      { kind: "separator", text: "、" },
      { kind: "item", index: 1 },
      { kind: "separator", text: "、" },
      { kind: "item", index: 2 },
    ]);
  });

  it("keeps the item order when two items share a name", () => {
    const twins = ["Alpha", "Alpha"];
    const items = formatListSlots(twins, "en").filter((s) => s.kind === "item");
    expect(items).toEqual([
      { kind: "item", index: 0 },
      { kind: "item", index: 1 },
    ]);
  });

  it("returns one item alone and nothing for none", () => {
    expect(formatListSlots(["Alpha"], "en")).toEqual([{ kind: "item", index: 0 }]);
    expect(formatListSlots([], "en")).toEqual([]);
  });

  it("falls back to a comma join on a locale the runtime rejects", () => {
    expect(joined(formatListSlots(["Alpha", "Beta"], "not a locale!"), ["Alpha", "Beta"])).toBe("Alpha, Beta");
  });
});
