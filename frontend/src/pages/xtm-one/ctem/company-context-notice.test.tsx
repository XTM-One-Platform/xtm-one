// The organization context notice of the CTEM pages (#11464, #6843): real gaps
// only, each with what it changes and the page that fills it; administrators
// only, on the home, a stage page and the briefing alike; dismissible per
// person, back when it asks for something else.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { readFileSync } from "node:fs";
import { join } from "node:path";

import { PROFILE_CARD_TAB, PROFILE_FIELD_CARD, SETTINGS_PROFILE_TABS, type ProfileTab } from "@/lib/organization-profile-tabs";
import { renderWithProviders } from "@/testing/providers";
import { CompanyContextNotice, ContextScoredLine } from "./CompanyContextNotice";
import { GenericContextNotice } from "./GenericContextNotice";
import { INVENTORY_SOURCES_PATH, contextGaps } from "./context-gaps";
import { BUSINESS_TAB_CARDS, EXPOSURE_TAB_CARDS } from "./inventory-tabs";
import { contextNoticeVisible, withDismissed } from "./notice-dismissal";

const auth = vi.hoisted(() => ({
  isAdmin: true,
  dismissed: null as string[] | null,
  writes: [] as unknown[],
}));
vi.mock("@/hooks/useAuth", () => ({
  useAuth: () => ({ isAdmin: auth.isAdmin, user: { organization_context_notice_dismissed: auth.dismissed } }),
}));
vi.mock("@/hooks/api/useAuthApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useAuthApi")>()),
  // The server stores what is sent: the next read of /me answers it.
  useUpdateProfile: () => ({
    mutate: (body: { organization_context_notice_dismissed?: string[] | null }) => {
      auth.writes.push(body);
      auth.dismissed = body.organization_context_notice_dismissed ?? null;
    },
  }),
}));

type Context = NonNullable<Parameters<typeof CompanyContextNotice>[0]["context"]>;

const context = (gaps: string[], over: Partial<Context> = {}): Context => ({
  state: gaps.length > 0 ? "partial" : "complete",
  missing_fields: gaps,
  gaps,
  inventory_fed: false,
  ...over,
});

function notice(value: Context | undefined, fields?: string[]) {
  return renderWithProviders(
    <MemoryRouter>
      <CompanyContextNotice context={value} fields={fields} />
    </MemoryRouter>,
  );
}

const href = (name: string) => screen.getByRole("link", { name }).getAttribute("href");

/** The cards one tab of the profile form draws. */
const cardsOf = (tab: ProfileTab) => Object.entries(PROFILE_CARD_TAB).filter(([, t]) => t === tab).map(([card]) => card);

beforeEach(() => {
  auth.isAdmin = true;
  auth.dismissed = null;
  auth.writes = [];
});

describe("CompanyContextNotice", () => {
  it("says the one gap in its title, what it changes, and opens the inventory sources while none feeds it", () => {
    notice(context(["software"]));
    expect(screen.getByText("Your inventory has no software yet")).toBeTruthy();
    expect(screen.getByTestId("ctem-context-gaps").textContent).toContain("Known-exploited vulnerabilities");
    expect(href("Connect an inventory source")).toBe(INVENTORY_SOURCES_PATH);
    expect(screen.getAllByRole("link")).toHaveLength(1);
  });

  it("opens the software list once a source feeds the inventory", () => {
    notice(context(["software"], { inventory_fed: true }));
    expect(href("Add software")).toBe("/ctem/inventory/software?card=software");
  });

  it("draws one notice with a line and a link per gap, and never names Settings for the inventory", () => {
    const { container } = notice(context(["primary_assets", "software"]));
    expect(container.querySelectorAll("[data-notice-variant]")).toHaveLength(1);
    expect(screen.getAllByRole("listitem")).toHaveLength(2);
    expect(href("Add primary assets")).toBe("/ctem/inventory/business?card=primary_assets");
    expect(href("Connect an inventory source")).toBe(INVENTORY_SOURCES_PATH);
    expect(container.textContent).not.toContain("Settings");
  });

  it("asks a stage page for the gaps of its stage only", () => {
    const all = context(["primary_assets", "software", "sector"]);
    const stage = notice(all, ["sector"]);
    expect(screen.getByText("Your sector is not set")).toBeTruthy();
    expect(screen.getAllByRole("link")).toHaveLength(1);
    stage.unmount();
    expect(notice(all, []).container.textContent).toBe("");
  });

  it("shows nothing for a field that is empty but not worth asking for, or unknown to this build", () => {
    const first = notice(context([], { state: "partial", missing_fields: ["pir_ids"] }));
    expect(first.container.textContent).toBe("");
    first.unmount();
    expect(notice(context(["risk_appetite.approval_threshold"])).container.textContent).toBe("");
  });

  it("is never shown to a user who cannot fill the context", () => {
    auth.isAdmin = false;
    const first = notice(context(["software"]));
    expect(first.container.textContent).toBe("");
    first.unmount();
    expect(notice(context(["software"]), ["software"]).container.textContent).toBe("");
  });

  it("is dismissed per user, stays hidden on reload, comes back when it asks for something else", () => {
    const first = notice(context(["software", "primary_assets"]));
    fireEvent.click(screen.getByRole("button", { name: "Dismiss until something else is missing" }));
    expect(auth.writes).toEqual([{ organization_context_notice_dismissed: ["software", "primary_assets"] }]);
    first.unmount();

    // Reload: the stored list is read back from the user; a field filled since keeps it hidden.
    for (const gaps of [["software", "primary_assets"], ["software"]]) {
      const reload = notice(context(gaps));
      expect(reload.container.textContent).toBe("");
      reload.unmount();
    }

    notice(context(["software", "primary_assets", "sector"]));
    expect(screen.getByTestId("ctem-context-gap-sector")).toBeTruthy();
  });

  it("keeps closed what was closed before #6843, the threshold among the stored fields", () => {
    auth.dismissed = ["primary_assets", "software", "risk_appetite.approval_threshold"];
    expect(notice(context(["primary_assets", "software"])).container.textContent).toBe("");
  });

  it("leaves a complete context to the toolbar line, no row of its own (#12258)", () => {
    const { container } = notice(context([]));
    expect(container.textContent).toBe("");
    expect(screen.queryByTestId("ctem-context-complete")).toBeNull();
  });

  it("draws the toolbar confirmation as an inline line", () => {
    renderWithProviders(<ContextScoredLine />);
    const line = screen.getByTestId("ctem-context-complete");
    expect(line.tagName).toBe("SPAN");
    expect(line.textContent).toContain("Scored against your organization context.");
  });

  it("draws nothing before the posture is read", () => {
    const { container } = notice(undefined);
    expect(container.textContent).toBe("");
  });
});

describe("ContextScoredLine in a page header", () => {
  it("draws the header confirmation as an inline line, the sentence in its title", () => {
    renderWithProviders(<ContextScoredLine inline />);
    const line = screen.getByTestId("ctem-context-complete");
    expect(line.tagName).toBe("SPAN");
    expect(line.textContent).toContain("Scored against your organization context.");
    expect(line.getAttribute("title")).toBe("Scored against your organization context.");
    // Its type size and width are left to the design-system gates: tests never
    // assert on class names (src/no-class-name-assertions.test.ts).
  });
});

describe("GenericContextNotice on a home widget", () => {
  const generic = (gaps: string[] = []) =>
    renderWithProviders(
      <MemoryRouter>
        <GenericContextNotice title="These actions are generic" text="Module-wide." context={context(gaps)} field="software" testId="ctem-act-now-generic" />
      </MemoryRouter>,
    );

  it("states the limit to every reader, with the link of the gap behind it for an administrator only", () => {
    const admin = generic(["primary_assets", "software"]);
    expect(href("Connect an inventory source")).toBe(INVENTORY_SOURCES_PATH);
    expect(screen.getAllByRole("link")).toHaveLength(1);
    admin.unmount();
    const other = generic(["primary_assets"]);
    expect(screen.queryByRole("link")).toBeNull();
    other.unmount();
    auth.isAdmin = false;
    generic(["software"]);
    expect(screen.getByText("Module-wide.")).toBeTruthy();
    expect(screen.queryByRole("link")).toBeNull();
  });

  it("is dismissible for every reader and stays closed on reload", () => {
    auth.isAdmin = false;
    const first = generic();
    fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(auth.writes).toEqual([{ organization_context_notice_dismissed: ["generic:ctem-act-now-generic"] }]);
    first.unmount();
    expect(generic().container.textContent).toBe("");
  });
});

describe("notice dismissal rule", () => {
  it("shows until closed, then only for a field outside what was closed", () => {
    expect(contextNoticeVisible(["a"], null)).toBe(true);
    expect(contextNoticeVisible(["a", "b"], ["a", "b"])).toBe(false);
    expect(contextNoticeVisible(["a"], ["a", "b"])).toBe(false);
    expect(contextNoticeVisible(["a", "c"], ["a", "b"])).toBe(true);
  });

  it("keeps what was closed before and adds the new keys once", () => {
    expect(withDismissed(["generic:x"], ["a", "generic:x"])).toEqual(["generic:x", "a"]);
    expect(withDismissed(null, ["a"])).toEqual(["a"]);
  });
});

describe("the page of each gap", () => {
  // #6843: every gap was sent to Settings long after its field had left it.
  const FIELDS = ["software", "primary_assets", "sector", "regions", "pir_ids"] as const;
  const EDITED_ON: Record<string, readonly string[]> = {
    "/settings/organization": SETTINGS_PROFILE_TABS.flatMap((tab) => cardsOf(tab)),
    "/ctem/inventory/business": BUSINESS_TAB_CARDS,
    "/ctem/inventory/software": ["software"],
    "/ctem/cases/configuration": EXPOSURE_TAB_CARDS,
  };

  it("links each field to a page that edits it", () => {
    const gaps = contextGaps(FIELDS, context([...FIELDS], { inventory_fed: true }));
    expect(gaps.map((gap) => gap.field)).toEqual(FIELDS);
    for (const gap of gaps) {
      const url = new URL(gap.href, "https://xtm.test");
      const card = PROFILE_FIELD_CARD[gap.field];
      expect(url.searchParams.get("card"), gap.field).toBe(card);
      expect(EDITED_ON[url.pathname], `${gap.field} -> ${url.pathname}`).toContain(card);
    }
  });

  it("words every field the CTEM stages read", () => {
    const scoring = readFileSync(join(process.cwd(), "..", "backend", "app", "services", "ctem/core/context_scoring.py"), "utf8");
    const start = scoring.indexOf("STAGE_CONTEXT_FIELDS: dict");
    const tuples = scoring.slice(start, scoring.indexOf("\n}\n", start)).match(/\([^)]*\)/g) ?? [];
    const read = new Set(tuples.flatMap((tuple) => tuple.match(/[a-z_.]{3,}/g) ?? []));
    expect([...read].sort()).toEqual([...FIELDS].sort());
  });
});

describe("placements", () => {
  it("draws the one notice on the home, a stage page and the briefing; none reads the Company Context knowledge base", () => {
    const dir = join(process.cwd(), "src", "pages", "xtm-one");
    for (const file of ["CtemCommandCenter.tsx", "CtemStageDetail.tsx", "ExposureBriefing.tsx"]) {
      const text = readFileSync(join(dir, file), "utf8");
      expect(text, file).not.toMatch(/useKnowledgeBases|Company Context knowledge base|COMPANY_CONTEXT_KB/);
      expect(text.match(/<CompanyContextNotice\b/g), file).toHaveLength(1);
    }
    expect(readFileSync(join(dir, "CtemStageDetail.tsx"), "utf8")).toMatch(/<CompanyContextNotice\b[^>]*context_gaps/);
  });

  it("the home dashboard draws the complete line inside its toolbar row, after the context bar (#12258)", () => {
    const text = readFileSync(join(process.cwd(), "src", "pages", "xtm-one", "CtemCommandCenter.tsx"), "utf8");
    const toolbar = text.indexOf('data-testid="ctem-toolbar"');
    const bar = text.indexOf("<DashboardContextBar", toolbar);
    const line = text.indexOf("<ContextScoredLine", bar);
    const rightGroup = text.indexOf("ml-auto", bar);
    expect(toolbar).toBeGreaterThan(-1);
    expect(bar).toBeGreaterThan(toolbar);
    expect(line).toBeGreaterThan(bar);
    expect(line).toBeLessThan(rightGroup);
  });

  it("a stage page draws the complete line on the header's breadcrumb line, before the notice row", () => {
    const text = readFileSync(join(process.cwd(), "src", "pages", "xtm-one", "CtemStageDetail.tsx"), "utf8");
    const extras = text.indexOf("crumbExtras={");
    const line = text.indexOf("<ContextScoredLine inline", extras);
    const title = text.indexOf("title={data.label}", extras);
    const notice = text.indexOf("<CompanyContextNotice", extras);
    expect(extras).toBeGreaterThan(-1);
    expect(line).toBeGreaterThan(extras);
    expect(line).toBeLessThan(title);
    expect(notice).toBeGreaterThan(title);
  });

  it("the exposure briefing draws the complete line on the header's breadcrumb line, before the notice row", () => {
    const text = readFileSync(join(process.cwd(), "src", "pages", "xtm-one", "ExposureBriefing.tsx"), "utf8");
    const extras = text.indexOf("crumbExtras={");
    const line = text.indexOf("<ContextScoredLine inline", extras);
    const title = text.indexOf("title={t_i18n(\"Exposure briefing\")}", extras);
    const notice = text.indexOf("<CompanyContextNotice", extras);
    expect(extras).toBeGreaterThan(-1);
    expect(line).toBeGreaterThan(extras);
    expect(line).toBeLessThan(title);
    expect(notice).toBeGreaterThan(title);
  });
});
