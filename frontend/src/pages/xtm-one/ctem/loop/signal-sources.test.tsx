// The signal sources (#1189, #1263): status derivation, Connect targets, the Sources tab grouped by lens, the trigger paths card's button.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";

import { api } from "@/lib/api";
import { renderWithProviders } from "@/testing/providers";
import { readEveryAddedSource, type CtemSignalPath } from "@/hooks/api/useCtemSignalsApi";
import SignalPathPage from "./SignalPathPage";
import SignalSourcePage from "./SignalSourcePage";
import { SignalPathsTab } from "./SignalPathsTab";
import {
  connectHref,
  connectNeedsAdmin,
  connectTarget,
  connectedCount,
  connectedProviders,
  pathStatus,
  passSourceRunsOn,
  silentReasonText,
  sourceIntegrationList,
  sourceIntegrationNames,
  sourceState,
  sourceStateIcon,
  SOURCE_KIND_COLUMN_WIDTH,
  SOURCE_KIND_LABEL,
  SOURCE_SHEET_COLUMN_WIDTH,
  SOURCE_STATE_LEGEND,
  type SourceState,
} from "./signal-sources";
import es from "@/i18n/lang/es.json";
import fr from "@/i18n/lang/fr.json";
import ja from "@/i18n/lang/ja.json";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn(), postForm: vi.fn() },
}));

const get = vi.mocked(api.get);

/** Two connected GitHub integrations and one disconnected (#2736). */
const INTEGRATIONS = vi.hoisted(() => [
  { id: "gh-1", provider: "github", name: "GitHub Filigran", status: "connected" },
  { id: "gh-2", provider: "github", name: "GitHub Labs", status: "connected" },
  { id: "gh-3", provider: "github", name: "GitHub old", status: "disconnected" },
]);

vi.mock("@/hooks/api/useIntegrationApi", () => ({ useIntegrations: () => ({ data: INTEGRATIONS }) }));

function path(over: Partial<CtemSignalPath>): CtemSignalPath {
  return { id: "x", label: "X", default_lens: "inside", listener: false, counts: {}, total: 0, configured: false, ...over };
}

const PATHS: CtemSignalPath[] = [
  path({
    id: "new_vulnerability",
    label: "New vulnerability on a running version",
    default_lens: "world",
    status: "enabled",
    description: "A new or updated vulnerability that may affect what you run",
    sources: [
      { provider: "opencti", kind: "listener", event: "A vulnerability is created or updated, or linked to one of your assets", bound: true },
      { provider: "opencti", kind: "pir_playbook", event: "The PIR playbook flags a vulnerability in one of your PIRs", bound: false },
    ],
    count_30d: 4,
    total: 6,
    last_signal_at: "2026-11-20T10:00:00+00:00",
  }),
  path({
    id: "code_flaw",
    label: "Code or dependency flaw before production",
    status: "not_connected",
    sources: [{ provider: "aikido", kind: "listener", event: "A leaked secret issue", bound: false }],
  }),
  path({ id: "blind_spot", label: "Blind spot or coverage gap", status: "agents_api", sources: [] }),
];

beforeEach(() => {
  vi.clearAllMocks();
  get.mockResolvedValue({ paths: PATHS });
});

describe("source state legend (UX round 1 on #2741, B3)", () => {
  it("names every state a chip can show exactly once, each entry with one icon that is its states' own", () => {
    const ALL: SourceState[] = ["error", "bound", "waiting", "no_organization", "excluded", "off", "not_configured", "not_set_up", "not_connected"];
    const named = SOURCE_STATE_LEGEND.flatMap((entry) => [...entry.states]);
    expect([...named].sort()).toEqual([...ALL].sort());
    for (const entry of SOURCE_STATE_LEGEND) {
      expect(new Set(entry.states.map((s) => sourceStateIcon(s).icon)).size).toBe(1);
    }
    const icons = SOURCE_STATE_LEGEND.map((entry) => sourceStateIcon(entry.states[0]).icon);
    expect(new Set(icons).size).toBe(icons.length);
  });
});

describe("signal source rules", () => {
  it("never reads connected without a bound source", () => {
    expect(pathStatus({ sources: [] })).toBe("agents_api");
    expect(pathStatus({ sources: [{ provider: "aikido", kind: "listener", event: "", bound: false }] })).toBe("not_connected");
    expect(pathStatus({ sources: [{ provider: "aikido", kind: "listener", event: "", bound: true }] })).toBe("enabled");
    // #2436 (Sam, 26 Nov 2026): the status reads the sources' on/off state, never the connection.
    expect(pathStatus({ sources: [{ provider: "opencti", kind: "listener", event: "", bound: true }, { provider: "opencti", kind: "pir_playbook", event: "", bound: false, not_set_up: true }] })).toBe("partly_enabled");
    expect(pathStatus({ sources: [{ provider: "openaev", kind: "listener", event: "", bound: false, off: true }] })).toBe("off");
    expect(pathStatus({ sources: [{ provider: "shodan", kind: "pass", event: "", bound: true }, { provider: "gti", kind: "pass", event: "", bound: false, off: true, excluded: true }] })).toBe("enabled");
    expect(pathStatus({ status: "agents_api", sources: [] })).toBe("agents_api");
    // A pass whose provider is connected but which does not run reads Off, never Not connected (#1344).
    expect(pathStatus({ sources: [{ provider: "opencrq", kind: "pass", event: "", bound: false, off: true }] })).toBe("off");
  });

  it("counts connected paths only, agents-only paths in the total", () => {
    expect(connectedCount(PATHS)).toBe(1);
  });

  it("sends Connect to the right page: a listener to its integration, a pass and the playbook to their card on Cases > Configuration (#5131)", () => {
    expect(connectHref({ provider: "aikido", kind: "listener" })).toBe("/integrations/new?provider=aikido");
    // The outside lens card lives on CTEM > Cases > Configuration (#5131).
    expect(connectHref({ provider: "shodan", kind: "pass" })).toContain("/ctem/cases/configuration");
    // The PIR list lives on the Intelligence policy card of CTEM > Cases > Configuration > Exposure policy (#2435, #5131).
    expect(connectHref({ provider: "opencti", kind: "pir_playbook" })).toBe("/ctem/cases/configuration?card=intelligence_policy");
    expect(connectTarget(PATHS[0])?.kind).toBe("pir_playbook");
    expect(connectTarget(PATHS[2])).toBeNull();
  });

  it("sends the OpenCRQ pass to the evidence health card, never to a new OpenCRQ integration (#1344)", () => {
    expect(connectHref({ provider: "opencrq", kind: "pass" })).toBe("/ctem/cases/configuration?card=evidence_health");
    expect(connectHref({ provider: "opencrq", kind: "listener" })).toBe("/integrations/new?provider=opencrq");
    const off = { provider: "opencrq", kind: "pass" as const, event: "", bound: false, off: true };
    expect(connectTarget({ sources: [{ provider: "aikido", kind: "listener", event: "", bound: false }, off] })).toBe(off);
  });

  it("never offers an off webhook source as Connect or Turn on: it is switched on from its own row (#2509 review)", () => {
    const hook = { provider: "webhook", kind: "webhook" as const, event: "", bound: false, off: true, key: "webhook:w-1", name: "Scanner" };
    expect(connectTarget({ sources: [hook] })).toBeNull();
    const listener = { provider: "aikido", kind: "listener" as const, event: "", bound: true };
    expect(connectTarget({ sources: [listener, hook] })).toBeNull();
    const unboundListener = { provider: "censys", kind: "listener" as const, event: "", bound: false };
    expect(connectTarget({ sources: [hook, unboundListener] })).toBe(unboundListener);
  });

  it("keeps Turn on of a profile pass for administrators: a reader gets no button for it (UX round 1 on #1356, B3)", () => {
    expect(connectNeedsAdmin({ provider: "opencrq", kind: "pass" })).toBe(true);
    expect(connectNeedsAdmin({ provider: "shodan", kind: "pass" })).toBe(true);
    expect(connectNeedsAdmin({ provider: "opencti", kind: "pir_playbook" })).toBe(true);
    expect(connectNeedsAdmin({ provider: "aikido", kind: "listener" })).toBe(false);
  });
});

function Probe() {
  const location = useLocation();
  return <output data-testid="location">{`${location.pathname}${location.search}`}</output>;
}

describe("source states and their integrations (kept from the former Paths panel, #2736, #3934, #2642)", () => {
  it("reads a source's state and names the integrations it runs on, never None beside On", () => {
    const outside = path({
      id: "new_exposure",
      default_lens: "outside",
      status: "enabled",
      sources: [
        { provider: "shodan", kind: "pass", event: "A new host or port", bound: true },
        { provider: "gti", kind: "pass", event: "A new host or port", bound: false },
      ],
    });
    const vuln = path({
      id: "new_vulnerability",
      default_lens: "world",
      status: "enabled",
      sources: [
        { provider: "opencti", kind: "listener", event: "A new vulnerability", bound: true },
        { provider: "opencti", kind: "pir_playbook", event: "A PIR match", bound: false },
      ],
    });
    const connected = connectedProviders([outside, vuln]);
    expect(sourceState(vuln.sources![1], connected)).toBe("not_set_up");
    expect(sourceState(outside.sources![1], connected)).toBe("not_connected");
    const lines = [
      { provider: "opencti", kind: "listener", integration_name: "OpenCTI prod" },
      { provider: "opencti", kind: "pir_playbook", integration_name: "OpenCTI prod" },
      { provider: "openaev", kind: "listener", integration_name: "OpenAEV" },
    ];
    expect(sourceIntegrationNames({ provider: "opencti", kind: "cases_reader" }, lines)).toBe("OpenCTI prod");
    expect(sourceIntegrationNames({ provider: "opencti", kind: "pir_playbook" }, lines)).toBe("OpenCTI prod");
    expect(sourceIntegrationNames({ provider: "opencti", kind: "webhook" }, lines)).toBe("");
    expect(sourceIntegrationNames({ provider: "github", kind: "listener" }, lines, INTEGRATIONS)).toBe("GitHub Filigran, GitHub Labs");
    expect(sourceIntegrationNames({ provider: "opencti", kind: "listener" }, [], INTEGRATIONS)).toBe("");
    const passIntegrations = [
      { id: "sh-1", provider: "shodan", name: "Shodan prod", status: "connected" },
      { id: "sh-2", provider: "shodan", name: "Shodan labs", status: "connected" },
      { id: "cs-1", provider: "censys", name: "Censys", status: "connected" },
      { id: "crq-1", provider: "opencrq", name: "OpenCRQ risk", status: "connected" },
    ];
    const surface = { enabled: true, integration: "sh-2", integrations: ["cs-1"], cadence_hours: 24, stale_after_days: 14 };
    expect(sourceIntegrationList({ provider: "shodan", kind: "pass" }, [], passIntegrations, { attack_surface: surface })).toEqual(["Shodan labs"]);
    expect(sourceIntegrationList({ provider: "censys", kind: "pass" }, [], passIntegrations, { attack_surface: surface })).toEqual(["Censys"]);
    expect(sourceIntegrationList({ provider: "shodan", kind: "pass" }, [], passIntegrations, { attack_surface: { ...surface, integration: "", integrations: [] } })).toEqual([]);
    expect(sourceIntegrationList({ provider: "shodan", kind: "pass" }, [], passIntegrations)).toEqual([]);
    expect(sourceIntegrationList({ provider: "opencrq", kind: "pass" }, [], passIntegrations, {})).toEqual(["OpenCRQ risk"]);
    expect(passSourceRunsOn({ provider: "opencrq", kind: "pass" }, { evidence_health: { integration: "crq-1" } }, passIntegrations)).toEqual(["OpenCRQ risk"]);
    expect(
      passSourceRunsOn({ provider: "opencrq", kind: "pass" }, {}, [...passIntegrations, { id: "crq-2", provider: "opencrq", name: "OpenCRQ two", status: "connected" }]),
    ).toEqual([]);
  });

  it("reads each silent reason code in plain words, never the API's English detail (#2642)", () => {
    const t = ((key: string) => key) as Parameters<typeof silentReasonText>[1];
    const fmt = (iso: string) => iso;
    expect(silentReasonText({ code: "never_evaluated", detail: "x" }, t, fmt)).toBe("The inventory has not been evaluated yet: it is evaluated daily");
    expect(silentReasonText({ code: "listener_never_fired", detail: "x" }, t, fmt)).toBe("No source of this path has sent an event yet");
    expect(silentReasonText({ code: "no_organization_monitored", detail: "x" }, t, fmt)).toBe(
      "No tracked organization is monitored yet: this path has nothing to watch",
    );
    expect(silentReasonText({ code: "no_asset_past_threshold", detail: "x" }, t, fmt)).toBe(
      "No asset is past the threshold and every synced asset still has its sync",
    );
    expect(silentReasonText({ code: "inventory_truncated", detail: "x" }, t, fmt)).toBe(
      "No checked asset is past the threshold, but the inventory is larger than one evaluation reads",
    );
    const unknown = { code: "some_future_code", detail: "English detail" } as unknown as Parameters<typeof silentReasonText>[0];
    expect(silentReasonText(unknown, t, fmt)).toBe("This path records no signal yet");
  });
});

/** The added sources and routes an administrator reads (#4686 slice 3a). */
const ADDED = [
  { provider: "opencti", integration_id: "o1", name: "OpenCTI prod", status: "connected", state: "reading", paused: false, paths: ["new_vulnerability"], kinds: [], findings_30d: 3 },
  { provider: "aikido", integration_id: "a1", name: "Aikido main", status: "connected", state: "reading", paused: false, paths: ["code_flaw"], kinds: [], findings_30d: 0 },
  { provider: "aikido", integration_id: "a2", name: "Aikido labs", status: "connected", state: "reading", paused: false, paths: ["code_flaw"], kinds: [], findings_30d: 0 },
];
const CATALOG = [
  { provider: "aikido", needs_integration: true, kinds: [], paths: ["code_flaw"], sources: [{ source_key: "aikido:listener", kind: "listener", paths: ["code_flaw"], suggested_paths: ["code_flaw"] }] },
];

/** The signed-in person is an administrator unless a test says otherwise (#5219: a reader's view of the option). */
const auth = vi.hoisted(() => ({ isAdmin: true }));
vi.mock("@/hooks/useAuth", () => ({ useAuth: () => ({ isAdmin: auth.isAdmin, user: { id: "u1" } }) }));

function mockAdminReads(routes: { trigger_path: string; source_key: string; integration_id: string }[] = []) {
  get.mockImplementation(async (url: string) => {
    if (url.startsWith("/ctem-signals/added-sources/catalog")) return { providers: CATALOG };
    if (url.startsWith("/ctem-signals/added-sources")) return { total: ADDED.length, offset: 0, limit: 200, sources: ADDED };
    if (url.startsWith("/ctem-signals/routes")) return { routes };
    return { paths: PATHS };
  });
}

describe("the Paths tab (#4686 slice 3a)", () => {
  it("lists every path by lens with a plain integration count, never a pre-built on/off list, and opens the path page", async () => {
    mockAdminReads();
    renderWithProviders(
      <MemoryRouter initialEntries={["/ctem/signals/configuration/paths"]}>
        <SignalPathsTab />
        <Probe />
      </MemoryRouter>,
    );
    const rows = await screen.findAllByTestId("ctem-signal-paths-row");
    expect(rows.map((r) => r.getAttribute("data-path")).sort()).toEqual(["blind_spot", "code_flaw", "new_vulnerability"]);
    expect(screen.getByTestId("ctem-signal-paths-lens-world").textContent).toContain("World");
    const code = rows.find((r) => r.getAttribute("data-path") === "code_flaw") as HTMLElement;
    expect((await within(code).findByTestId("ctem-signal-path-integrations")).textContent).toContain("2 integrations");
    const blind = rows.find((r) => r.getAttribute("data-path") === "blind_spot") as HTMLElement;
    expect(within(blind).getByTestId("ctem-signal-path-integrations-none").textContent).toBe("None");
    expect(screen.queryByText(/ of /)).toBeNull();
    fireEvent.click(within(code).getByTestId("ctem-signal-path-name"));
    expect(screen.getByTestId("location").textContent).toBe("/ctem/signals/configuration/paths/code_flaw");
  });

  it("redirects the former ?path= link to the path page", async () => {
    mockAdminReads();
    renderWithProviders(
      <MemoryRouter initialEntries={["/ctem/signals/configuration/paths?path=code_flaw"]}>
        <SignalPathsTab />
        <Probe />
      </MemoryRouter>,
    );
    await screen.findAllByTestId("ctem-signal-paths-row");
    expect(screen.getByTestId("location").textContent).toBe("/ctem/signals/configuration/paths/code_flaw");
  });
});

describe("the path page (#4686 slice 3a)", () => {
  const renderPage = (id: string) =>
    renderWithProviders(
      <MemoryRouter initialEntries={[`/ctem/signals/configuration/paths/${id}`]}>
        <Routes>
          <Route path="/ctem/signals/configuration/paths/:pathId" element={<SignalPathPage />} />
        </Routes>
      </MemoryRouter>,
    );

  it("lists only the integrations routed to the path", async () => {
    mockAdminReads();
    renderPage("code_flaw");
    // The shared entity header (B1 of UX round 1 on #4753).
    expect(await screen.findByRole("heading", { level: 1, name: "Code or dependency flaw before production" })).toBeInTheDocument();
    const rows = await screen.findAllByTestId("ctem-signal-path-source");
    expect(rows).toHaveLength(2);
    expect(rows.some((r) => r.textContent?.includes("Aikido labs"))).toBe(true);
    expect(rows.some((r) => r.textContent?.includes("Aikido main"))).toBe(true);
    expect(screen.queryByText("OpenCTI prod")).toBeNull();
  });

  it("removes one integration from a route on every integration by rewriting it for the other one", async () => {
    mockAdminReads([{ trigger_path: "code_flaw", source_key: "aikido:listener", integration_id: "" }]);
    const post = vi.mocked(api.post);
    post.mockResolvedValue({ removed: 1, added: 1 });
    renderPage("code_flaw");
    const rows = await screen.findAllByTestId("ctem-signal-path-source");
    const main = rows.find((r) => r.textContent?.includes("Aikido main")) as HTMLElement;
    fireEvent.click(within(main).getByTestId("ctem-signal-path-remove"));
    fireEvent.click(await screen.findByRole("button", { name: "Remove" }));
    await vi.waitFor(() => expect(post).toHaveBeenCalledTimes(2));
    expect(post.mock.calls[0]).toEqual(["/ctem-signals/routes/remove", { routes: [{ trigger_path: "code_flaw", source_key: "aikido:listener", integration_id: "" }] }]);
    expect(post.mock.calls[1]).toEqual(["/ctem-signals/routes", { routes: [{ trigger_path: "code_flaw", source_key: "aikido:listener", integration_id: "a2" }] }]);
  });

  it("draws a source's findings compact with the exact value on hover (#5233)", async () => {
    mockAdminReads();
    const reads = get.getMockImplementation();
    get.mockImplementation(async (url: string) => {
      if (url.startsWith("/ctem-signals/added-sources") && !url.startsWith("/ctem-signals/added-sources/catalog")) {
        const sources = ADDED.map((s) => (s.integration_id === "a1" ? { ...s, findings_30d: 4213 } : s));
        return { total: sources.length, offset: 0, limit: 200, sources };
      }
      return reads?.(url);
    });
    renderPage("code_flaw");
    const rows = await screen.findAllByTestId("ctem-signal-path-source");
    const main = rows.find((r) => r.textContent?.includes("Aikido main")) as HTMLElement;
    const figure = within(main).getByTestId("ctem-signal-path-source-findings");
    expect(figure).toHaveTextContent("4.2K");
    expect(figure).toHaveAttribute("title", "4,213");
    // A figure drawn whole carries no tooltip.
    const labs = rows.find((r) => r.textContent?.includes("Aikido labs")) as HTMLElement;
    expect(within(labs).getByTestId("ctem-signal-path-source-findings")).not.toHaveAttribute("title");
  });

  it("says when the path does not exist", async () => {
    mockAdminReads();
    renderPage("nope");
    expect(await screen.findByTestId("ctem-signal-path-missing")).toBeTruthy();
  });

  it("holds the path settings on the page, no panel to open, and a row opens the source's page (#4686 slice 3b)", async () => {
    mockAdminReads();
    renderWithProviders(
      <MemoryRouter initialEntries={["/ctem/signals/configuration/paths/code_flaw"]}>
        <Routes>
          <Route path="/ctem/signals/configuration/paths/:pathId" element={<SignalPathPage />} />
        </Routes>
        <Probe />
      </MemoryRouter>,
    );
    expect(await screen.findByTestId("ctem-path-sources")).toHaveTextContent("Path settings");
    expect(screen.queryByTestId("ctem-signal-path-settings")).toBeNull();
    expect(screen.queryByRole("dialog")).toBeNull();
    const rows = await screen.findAllByTestId("ctem-signal-path-source");
    fireEvent.click(rows.find((r) => r.textContent?.includes("Aikido main")) as HTMLElement);
    expect(screen.getByTestId("location").textContent).toBe("/ctem/signals/configuration/sources/aikido%3Aa1");
  });
});

describe("the source page (#4686 slice 3b)", () => {
  const renderSource = (key: string) =>
    renderWithProviders(
      <MemoryRouter initialEntries={[`/ctem/signals/configuration/sources/${encodeURIComponent(key)}`]}>
        <Routes>
          <Route path="/ctem/signals/configuration/sources/:sourceKey" element={<SignalSourcePage />} />
        </Routes>
        <Probe />
      </MemoryRouter>,
    );

  it("shows the source with the paths it feeds, its destinations, its connection and its activity", async () => {
    mockAdminReads();
    renderSource("aikido:a1");
    expect((await screen.findByRole("heading", { level: 1 })).textContent).toBe("Aikido main");
    // B4 of UX round 1 on #4760: the page reads its one source by key, never a first page of 200.
    expect(get.mock.calls.map((c) => String(c[0]))).toContain("/ctem-signals/added-sources?offset=0&limit=1&provider=aikido&integration_id=a1");
    const paths = await screen.findAllByTestId("ctem-signal-source-path");
    expect(paths).toHaveLength(1);
    expect(paths[0].textContent).toContain("Code or dependency flaw before production");
    expect(screen.getAllByTestId("ctem-signal-source-destination")).toHaveLength(3);
    expect(screen.getByTestId("ctem-signal-source-connection")).toBeTruthy();
    expect(screen.getByTestId("ctem-signal-source-activity")).toBeTruthy();
  });

  it("names the paths it feeds in the Remove confirmation, then removes the source", async () => {
    mockAdminReads();
    const post = vi.mocked(api.post);
    post.mockResolvedValue({ removed: 1 });
    renderSource("aikido:a1");
    fireEvent.click(await screen.findByTestId("ctem-signal-source-remove"));
    expect(await screen.findByText(/Its routes to Code or dependency flaw before production are removed with it/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Remove" }));
    await vi.waitFor(() => expect(post).toHaveBeenCalledWith("/ctem-signals/added-sources/remove", { sources: [{ provider: "aikido", integration_id: "a1" }] }));
  });

  it("says when the source is not added", async () => {
    mockAdminReads();
    renderSource("aikido:zz");
    expect(await screen.findByTestId("ctem-signal-source-missing")).toBeTruthy();
  });

  it("shows no findings reader on a source without one (#5219)", async () => {
    mockAdminReads();
    renderSource("aikido:a1");
    await screen.findByTestId("ctem-signal-source-activity");
    expect(screen.queryByTestId("ctem-signal-source-reader")).toBeNull();
  });
});

/** #5219 S5: a source with a findings reader of its own, its last run and its "Assets from findings" option. */
describe("the findings reader of a source (#5219)", () => {
  const RUN = {
    started_at: "2026-12-12T06:00:00Z",
    finished_at: "2026-12-12T06:02:00Z",
    read: 1200,
    written: 1180,
    skipped: 20,
    error: "",
    matched: 900,
    unmatched: 280,
    assets_created: 0,
    assets_removed: 0,
  };
  const DEFENDER = { provider: "defender", integration_id: "d1", name: "Defender prod", status: "connected", state: "reading", paused: false, paths: [], kinds: [], findings_30d: 1180, findings_reader: true };
  const readSources = (rows: Record<string, unknown>[]) =>
    get.mockImplementation(async (url: string) => {
      if (url.startsWith("/ctem-signals/added-sources/catalog")) return { providers: CATALOG };
      if (url.startsWith("/ctem-signals/added-sources")) return { total: rows.length, offset: 0, limit: 200, sources: rows };
      if (url.startsWith("/ctem-signals/routes")) return { routes: [] };
      return { paths: PATHS };
    });
  const renderSource = (provider = "defender") =>
    renderWithProviders(
      <MemoryRouter initialEntries={[`/ctem/signals/configuration/sources/${provider}%3Ad1`]}>
        <Routes>
          <Route path="/ctem/signals/configuration/sources/:sourceKey" element={<SignalSourcePage />} />
        </Routes>
      </MemoryRouter>,
    );

  it("says when the cryptographic inventory was last read, or why it was not (#7332)", async () => {
    const finished_at = "2026-12-27T10:00:00Z";
    readSources([{ ...DEFENDER, crypto_read: { finished_at, error: "" } }]);
    const read = renderSource();
    expect(await screen.findByTestId("ctem-signal-source-crypto-read")).toHaveTextContent("Last read of the cryptographic inventory");
    expect(screen.queryByTestId("ctem-signal-source-crypto-error")).toBeNull();
    read.unmount();
    readSources([{ ...DEFENDER, crypto_read: { finished_at, error: "refused", reason: "no_account" } }]);
    const refused = renderSource();
    expect(await screen.findByTestId("ctem-signal-source-crypto-error")).toHaveTextContent("this source accepts no account or credential of XTM One");
    expect(screen.getByTestId("ctem-signal-source-crypto-read")).toHaveTextContent("Last attempt to read the cryptographic inventory");
    expect(screen.getByTestId("ctem-signal-source-crypto-error")).toHaveTextContent("Give an administrator an account there");
    refused.unmount();
    // A reader of the page gets the fact, not the instruction only an administrator can follow.
    auth.isAdmin = false;
    try {
      const reader = renderSource();
      const error = await screen.findByTestId("ctem-signal-source-crypto-error");
      expect(error).toHaveTextContent("An administrator can fix it.");
      expect(error).not.toHaveTextContent("Give an administrator an account there");
      reader.unmount();
    } finally {
      auth.isAdmin = true;
    }
    readSources([{ ...DEFENDER, crypto_read: { finished_at, error: "HTTP 502" } }]);
    const failed = renderSource();
    expect(await screen.findByTestId("ctem-signal-source-crypto-error")).toHaveTextContent("Last read failed: HTTP 502");
    failed.unmount();
    // The backend's own words never reach the page for the two states it words itself.
    const outdated = { ...DEFENDER, provider: "openaev", crypto_read: { finished_at, error: "raw words", reason: "outdated" } };
    const cause = "Not read: this OpenAEV version does not share the test results XTM One needs.";
    readSources([outdated]);
    const old = renderSource("openaev");
    expect((await screen.findByTestId("ctem-signal-source-crypto-error")).textContent).toBe(`${cause} Update OpenAEV.`);
    old.unmount();
    auth.isAdmin = false;
    try {
      const reader = renderSource("openaev");
      expect((await screen.findByTestId("ctem-signal-source-crypto-error")).textContent).toBe(`${cause} An administrator can fix it.`);
      reader.unmount();
    } finally {
      auth.isAdmin = true;
    }
    readSources([{ ...DEFENDER, crypto_read: { finished_at, error: "raw words", reason: "unexpected" } }]);
    const unexpected = renderSource();
    expect((await screen.findByTestId("ctem-signal-source-crypto-error")).textContent).toBe("Last read failed: unexpected error");
    unexpected.unmount();
    readSources([{ ...DEFENDER, crypto_read: null }]);
    renderSource();
    expect(await screen.findByTestId("ctem-signal-source-page")).toBeTruthy();
    expect(screen.queryByTestId("ctem-signal-source-crypto-read")).toBeNull();
  });

  it("says how the findings of a source read one by one close, or that nothing closes them (#6858)", async () => {
    const last_check = { finished_at: "2026-12-27T10:00:00Z", error: "HTTP 401" };
    readSources([{ ...DEFENDER, findings_reader: false, findings_close: "check", last_check }]);
    const { unmount } = renderSource();
    expect(await screen.findByTestId("ctem-signal-source-findings-close")).toHaveTextContent("checked at the source every hour");
    expect(screen.getByTestId("ctem-signal-source-check-error")).toHaveTextContent("Last check failed: HTTP 401");
    unmount();
    readSources([{ ...DEFENDER, findings_reader: false, findings_close: "none", last_check: null }]);
    const never = renderSource();
    expect(await screen.findByTestId("ctem-signal-source-findings-close")).toHaveTextContent("never close by themselves");
    never.unmount();
    readSources([{ ...DEFENDER, findings_close: "read" }]);
    renderSource();
    await screen.findByTestId("ctem-signal-source-activity");
    expect(screen.queryByTestId("ctem-signal-source-findings-close")).toBeNull();
  });

  it("says when no reader ran, never 0 with no error", async () => {
    readSources([{ ...DEFENDER, last_run: null, assets_from_findings: "match_only" }]);
    renderSource();
    expect(await screen.findByTestId("ctem-signal-source-reader-never")).toHaveTextContent("No reader ran on this source yet.");
    expect(screen.queryByTestId("ctem-signal-source-reader-run")).toBeNull();
  });

  it("shows the last run with its inventory counts and its error", async () => {
    readSources([{ ...DEFENDER, last_run: { ...RUN, error: "403 Forbidden" }, assets_from_findings: "match_only" }]);
    renderSource();
    expect(await screen.findByTestId("ctem-signal-source-reader-read")).toHaveTextContent("1.2K");
    // UX r1 B1 on #5220: the compact count carries its exact value on hover.
    expect(within(screen.getByTestId("ctem-signal-source-reader-read")).getByTitle("1,200")).toHaveTextContent("1.2K");
    expect(within(screen.getByTestId("ctem-signal-source-findings")).getByTitle("1,180")).toHaveTextContent("1.2K");
    expect(screen.getByTestId("ctem-signal-source-reader-matched")).toHaveTextContent("900");
    expect(screen.getByTestId("ctem-signal-source-reader-unmatched")).toHaveTextContent("280");
    expect(screen.getByTestId("ctem-signal-source-reader-error")).toHaveTextContent("Last read failed: 403 Forbidden");
  });

  it("leaves the inventory counts out when the run stopped before the inventory step", async () => {
    const { matched: _m, unmatched: _u, assets_created: _c, assets_removed: _r, ...early } = RUN;
    readSources([{ ...DEFENDER, last_run: early, assets_from_findings: "match_only" }]);
    renderSource();
    await screen.findByTestId("ctem-signal-source-reader-read");
    expect(screen.queryByTestId("ctem-signal-source-reader-matched")).toBeNull();
  });

  it("sets Assets from findings to Create in inventory", async () => {
    readSources([{ ...DEFENDER, last_run: RUN, assets_from_findings: "match_only" }]);
    const put = vi.mocked(api.put);
    put.mockResolvedValue({ integration_id: "d1", provider: "defender", assets_from_findings: "create" });
    renderSource();
    const group = await screen.findByTestId("ctem-signal-source-assets-from-findings");
    expect(within(group).getByRole("radio", { name: "Match only" })).toHaveAttribute("aria-checked", "true");
    expect(screen.getByText("A finding on no inventory asset is kept and pushed, without an asset.")).toBeInTheDocument();
    fireEvent.click(within(group).getByRole("radio", { name: "Create in inventory" }));
    await vi.waitFor(() =>
      expect(put).toHaveBeenCalledWith("/exposure-findings/intake/d1/assets-from-findings", { mode: "create" }),
    );
  });

  it("says the option in words to a reader who cannot change it", async () => {
    readSources([{ ...DEFENDER, last_run: RUN, assets_from_findings: "create" }]);
    auth.isAdmin = false;
    renderSource();
    const value = await screen.findByTestId("ctem-signal-source-assets-from-findings");
    expect(value).toHaveAttribute("data-mode", "create");
    expect(value).toHaveTextContent("Create in inventory");
    expect(screen.queryByRole("radio")).toBeNull();
    auth.isAdmin = true;
  });
});

describe("the Kind column width (lab retest of #3966, D1; UX round 1 on #3974, B1)", () => {
  // The table's 12 px size (IBM Plex Sans, measured in the lab: "Recálculo de casos" 104 px): 5.75 px a Latin glyph,
  // 12 px a CJK glyph, plus the 0.09 px letter spacing of the header font on every glyph (UX round 2 on #3974, B3).
  const glyphs = (text: string, spacing = 0) =>
    [...text].reduce((sum, ch) => sum + (/[\u3000-\u9fff\uff00-\uffef]/.test(ch) ? 12 : 5.75) + spacing, 0);
  const catalogs: Record<string, Record<string, string>> = { fr, es, ja };
  const everyLocale = (english: string) => [english, ...Object.values(catalogs).map((c) => c[english] ?? english)];

  it("holds every word of the kind labels whole, so a long label wraps between words, never mid-word", () => {
    // A label may take two lines (es "Recálculo de casos", UX round 2 on #3974, A2); no single word may be wider than
    // the column less its 24 px of cell padding.
    for (const english of Object.values(SOURCE_KIND_LABEL)) {
      for (const label of everyLocale(english)) {
        for (const word of label.split(/\s+/)) expect(glyphs(word) + 24, word).toBeLessThanOrEqual(SOURCE_KIND_COLUMN_WIDTH);
      }
    }
  });

  it("holds the Signals (30 days) header whole with its sort mark in every locale (UX round 2 on #3974, B3)", () => {
    // Label with the 0.09 px header letter spacing, the 4 px gap, the 16 px sort mark and the 24 px of padding.
    for (const header of everyLocale("Signals (30 days)")) {
      expect(glyphs(header, 0.09) + 4 + 16 + 24, header).toBeLessThanOrEqual(SOURCE_SHEET_COLUMN_WIDTH.count_30d);
    }
  });

  it("leaves Source at least 200 px at 1728 and 170 px at 1080 with Kind shown", () => {
    // The sheet is min(1080 px, 80vw) wide; its table is 35 px narrower (measured in the lab: 1045 px at 1728) and the
    // 104 px row actions column is taken first. At 1080 the Integrations and Last signal columns step aside
    // (hideBelow 4xl), Run as too (6xl).
    const actions = 104;
    const source = (sheet: number, keys: (keyof typeof SOURCE_SHEET_COLUMN_WIDTH)[]) =>
      sheet - 35 - actions - keys.reduce((sum, k) => sum + SOURCE_SHEET_COLUMN_WIDTH[k], 0);
    expect(source(1080, ["kind", "integration", "status", "count_30d", "last_signal_at"])).toBeGreaterThanOrEqual(200);
    expect(source(Math.round(1080 * 0.8), ["kind", "status", "count_30d"])).toBeGreaterThanOrEqual(170);
  });
});

describe("a sync source's integrations (UX round 1 on #3974, B2)", () => {
  it("names the connected integrations the path answer marks used, never No integration beside On", () => {
    const tenable = {
      provider: "tenable",
      kind: "sync" as const,
      integrations: [
        { id: "t1", name: "Lab sample corporate tenable", status: "connected", webhook_secret_set: false, last_delivery_at: null, used: true },
        { id: "t2", name: "Unused tenable", status: "connected", webhook_secret_set: false, last_delivery_at: null, used: false },
        { id: "t3", name: "Broken tenable", status: "error", webhook_secret_set: false, last_delivery_at: null, used: true },
      ],
    };
    expect(sourceIntegrationList(tenable, [])).toEqual(["Lab sample corporate tenable"]);
    // A platform line, when one exists, still wins.
    expect(sourceIntegrationList(tenable, [{ provider: "tenable", kind: "sync", integration_name: "Platform tenable" }])).toEqual([
      "Platform tenable",
    ]);
  });
});

describe("the routing matrix's source list (#4756 review)", () => {
  it("reads every added source page by page, unfiltered, never one page of the Sources table", async () => {
    const many = Array.from({ length: 450 }, (_, i) => ({ ...ADDED[1], integration_id: `a${i}`, name: `Aikido ${i}` }));
    const urls: string[] = [];
    get.mockImplementation(async (url: string) => {
      urls.push(url);
      const offset = Number(new URL(url, "http://x").searchParams.get("offset"));
      return { total: many.length, offset, limit: 200, sources: many.slice(offset, offset + 200) };
    });
    const every = await readEveryAddedSource();
    expect(every).toHaveLength(450);
    expect(urls).toHaveLength(3);
    expect(urls.every((u) => !/[?&](q|provider|state|kind)=/.test(u))).toBe(true);
  });
});

