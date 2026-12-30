// SPDX-License-Identifier: Apache-2.0

import { fireEvent, screen, within } from "@testing-library/react";
import { IntlProvider } from "react-intl";
import { describe, expect, it, vi } from "vitest";
import type { CtemCaseSummary } from "@/hooks/api/useCtemCasesApi";
import en from "@/i18n/lang/en.json";
import es from "@/i18n/lang/es.json";
import fr from "@/i18n/lang/fr.json";
import ja from "@/i18n/lang/ja.json";
import { renderWithProviders } from "@/testing/providers";
import { CaseNextCheckCell, CaseNextCheckLine, caseNextCheck, caseNextCheckSentence } from "./case-next-check";

type Check = NonNullable<CtemCaseSummary["next_check"]>;

const check = (over: Partial<Check> = {}): Check => ({
  kind: "time",
  due_at: "2026-12-10T09:00:00Z",
  action: "read the next port scan results",
  after_sla: false,
  ...over,
});

describe("caseNextCheck (#4309)", () => {
  it("serves the armed reminder of an open case only", () => {
    expect(caseNextCheck({ state: "analyzing", next_check: check() })).toEqual(check());
    expect(caseNextCheck({ state: "remediating", next_check: check() })).toEqual(check());
    expect(caseNextCheck({ state: "resolved", next_check: check() })).toBeNull();
    expect(caseNextCheck({ state: "analyzing", next_check: null })).toBeNull();
    expect(caseNextCheck({ state: "analyzing" })).toBeNull();
  });
});

describe("CaseNextCheckLine (#4309)", () => {
  it("shows the date and the deferred step with a neutral tone before the SLA", () => {
    renderWithProviders(
        <>
        <CaseNextCheckLine c={{ state: "analyzing", next_check: check() }} />
        </>,
    );
    const line = screen.getByTestId("ctem-case-next-check");
    expect(line.textContent).toContain("Next check");
    expect(line.textContent).toContain("read the next port scan results");
    expect(line.getAttribute("data-after-sla")).toBe("false");
  });

  it("reads in warning tone and shows the after-SLA marker outside the cut sentence", () => {
    renderWithProviders(
        <>
        <CaseNextCheckLine c={{ state: "analyzing", next_check: check({ after_sla: true }) }} />
        </>,
    );
    const line = screen.getByTestId("ctem-case-next-check");
    expect(line.getAttribute("data-after-sla")).toBe("true");
    expect(screen.getByTestId("ctem-case-next-check-after-sla").textContent).toContain("after SLA");
    expect(line.textContent).not.toContain("(after the SLA due date)");
  });

  it("draws no after-SLA marker before the SLA", () => {
    renderWithProviders(
        <>
        <CaseNextCheckLine c={{ state: "analyzing", next_check: check() }} />
        </>,
    );
    expect(screen.queryByTestId("ctem-case-next-check-after-sla")).toBeNull();
  });

  it("shows the date alone when the reminder names no step, and nothing on a case with no reminder", () => {
    const { container } = renderWithProviders(
        <>
        <CaseNextCheckLine c={{ state: "analyzing", next_check: check({ action: null }) }} />
        <CaseNextCheckLine c={{ state: "analyzing", next_check: null }} />
        </>,
    );
    const lines = container.querySelectorAll("[data-testid='ctem-case-next-check']");
    expect(lines).toHaveLength(1);
    expect(lines[0].textContent).toMatch(/^Next check [^:]*\d{2}:\d{2}( [AP]M)?$/);
  });
});

describe("caseNextCheckSentence host lists (UX r1 B1 on #5289)", () => {
  const t = (id: string, values?: Record<string, string | number>) => `${id} ${JSON.stringify(values ?? {})}`;
  const hosts = check({ action: "re-read fs-paris-01, fs-paris-02, fs-lyon-01, fs-lyon-02, fs-nice-01" });

  it("cuts a list of more than three hosts on the line and keeps every host for the tooltip", () => {
    const cut = caseNextCheckSentence(hosts, "10 Dec", t);
    const whole = caseNextCheckSentence(hosts, "10 Dec", t, true);
    expect(cut).not.toContain("fs-nice-01");
    expect(whole).toContain("fs-paris-01, fs-paris-02, fs-lyon-01, fs-lyon-02, fs-nice-01");
  });

  it("the line opens a tooltip naming every host even when the box does not cut", () => {
    renderWithProviders(<CaseNextCheckLine c={{ state: "analyzing", next_check: hosts }} />);
    const line = screen.getByTestId("ctem-case-next-check");
    expect(line.textContent).not.toContain("fs-nice-01");
    const trigger = line.querySelector("[data-cut-text]");
    expect(trigger).not.toBeNull();
    expect(trigger?.getAttribute("tabindex")).toBe("0");
  });
});

describe("CaseNextCheckLine in the header of the case page (UX r4 B1 on #7383)", () => {
  const step = "Read the scanner again after the maintenance window. ".repeat(3).trim();

  it("opens the whole step from the header when the two lines cut it", () => {
    const height = vi.spyOn(HTMLElement.prototype, "scrollHeight", "get").mockReturnValue(48);
    try {
      renderWithProviders(<CaseNextCheckLine wrap="clamped" c={{ state: "validating", next_check: check({ action: step }) }} />);
      const text = within(screen.getByTestId("ctem-case-next-check-text"));
      const more = text.getByRole("button", { name: "Read more" });
      expect(more.getAttribute("aria-expanded")).toBe("false");
      fireEvent.click(more);
      expect(text.getByRole("button", { name: "Show less" }).getAttribute("aria-expanded")).toBe("true");
    } finally {
      height.mockRestore();
    }
  });

  it("draws no toggle when the sentence fits", () => {
    renderWithProviders(<CaseNextCheckLine wrap="clamped" c={{ state: "validating", next_check: check() }} />);
    expect(within(screen.getByTestId("ctem-case-next-check")).queryByRole("button")).toBeNull();
  });

  it("keeps the after-SLA cue outside the cut text", () => {
    renderWithProviders(<CaseNextCheckLine wrap="clamped" c={{ state: "validating", next_check: check({ action: step, after_sla: true }) }} />);
    const cue = screen.getByTestId("ctem-case-next-check-after-sla");
    expect(cue.textContent).toContain("after SLA");
    expect(screen.getByTestId("ctem-case-next-check-text").contains(cue)).toBe(false);
    expect(screen.getByTestId("ctem-case-next-check").contains(cue)).toBe(true);
  });
});

describe("CaseNextCheckLine on the Validation card of the case page (#6700)", () => {
  const step = "The server has been scanned once with no clear result. The next scan is read then, and a person will be asked";

  it("wraps and draws the whole sentence, no tooltip needed to read its end", () => {
    renderWithProviders(<CaseNextCheckLine wrap="whole" c={{ state: "validating", next_check: check({ action: step }) }} />);
    const line = screen.getByTestId("ctem-case-next-check");
    expect(line.textContent).toContain("a person will be asked");
    expect(line.querySelector("[data-cut-text]")).toBeNull();
    expect(line.querySelector(".truncate")).toBeNull();
  });

  it("keeps the after-SLA cue at the end of the wrapped sentence", () => {
    renderWithProviders(<CaseNextCheckLine wrap="whole" c={{ state: "validating", next_check: check({ action: step, after_sla: true }) }} />);
    expect(screen.getByTestId("ctem-case-next-check").textContent).toMatch(/a person will be asked \(after SLA/);
  });

  // The brackets and the space before them belong to the language (UX r1 B2 on #6710).
  it.each([
    ["en-us", en, " (after\u00a0SLA)"],
    ["fr-fr", fr, " (après\u00a0le\u00a0SLA)"],
    ["es-es", es, " (tras\u00a0el\u00a0SLA)"],
    ["ja-jp", ja, "（SLA 期限後）"],
  ])("ends the wrapped sentence with the cue as %s writes it", (locale, messages, cue) => {
    renderWithProviders(
      <IntlProvider locale={locale} messages={messages} onError={() => {}}>
        <CaseNextCheckLine wrap="whole" c={{ state: "validating", next_check: check({ action: step, after_sla: true }) }} />
      </IntlProvider>,
    );
    expect(screen.getByTestId("ctem-case-next-check").textContent?.endsWith(`${step}${cue}`)).toBe(true);
  });

  it("names every host of a long list", () => {
    const hosts = "re-read fs-paris-01, fs-paris-02, fs-lyon-01, fs-lyon-02, fs-nice-01";
    renderWithProviders(<CaseNextCheckLine wrap="whole" c={{ state: "analyzing", next_check: check({ action: hosts }) }} />);
    expect(screen.getByTestId("ctem-case-next-check").textContent).toContain("fs-nice-01");
  });

  it("stays on one line on a card", () => {
    renderWithProviders(<CaseNextCheckLine c={{ state: "analyzing", next_check: check({ action: step }) }} />);
    expect(screen.getByTestId("ctem-case-next-check").querySelector(".truncate")).not.toBeNull();
  });
});

describe("CaseNextCheckCell (#4309, UX r1 B1 on #4323)", () => {
  it("reads the day and month alone in the list column, the step kept for the tooltip", () => {
    renderWithProviders(
        <>
        <CaseNextCheckCell c={{ state: "analyzing", next_check: check({ after_sla: true }) }} />
        </>,
    );
    const cell = screen.getByTestId("ctem-case-next-check-cell");
    expect(cell.getAttribute("data-after-sla")).toBe("true");
    expect(cell.textContent).toMatch(/^Next check [^:]+$/);
    expect(cell.textContent).not.toContain("read the next port scan results");
  });

  it("draws nothing on a closed case", () => {
    const { container } = renderWithProviders(
        <>
        <CaseNextCheckCell c={{ state: "resolved", next_check: check() }} />
        </>,
    );
    expect(container.querySelector("[data-testid='ctem-case-next-check-cell']")).toBeNull();
  });
});
