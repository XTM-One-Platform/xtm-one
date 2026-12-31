// The sources of one trigger path managed from the Sources tab (#1445): exclusion rules and the side panel.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { renderWithProviders } from "@/testing/providers";
import type { CtemSignalPath } from "@/hooks/api/useCtemSignalsApi";
import { SignalPathSettings } from "./SignalPathSettings";
import { canExclude, connectTarget, connectedProviders, passSourceRunsOn, pathStatus, profilePassPaths, sourceState } from "./signal-sources";

const state = vi.hoisted(() => ({
  admin: true,
  saved: [] as unknown[],
  /** What the "Use on this path" switch asked (#6987), and what the server answers: the state read back, or a refusal. */
  used: [] as unknown[],
  useAnswer: null as null | { used: boolean } | Error,
  created: [] as unknown[],
  hooksOf: {} as Record<string, { repo: string; target: string }[]>,
  /** The integrations the attack surface pass declares (#3934): Shodan prod by default. */
  passIntegration: "i-shodan",
}));

vi.mock("@/hooks/useAuth", () => ({ useAuth: () => ({ isAdmin: state.admin }) }));
vi.mock("@/hooks/api/useAuthApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useAuthApi")>()),
  useAuthConfig: () => ({ data: { base_url: "https://one.example" } }),
}));
vi.mock("@/hooks/api/useIntegrationApi", () => ({
  useSendGitHubWebhookSecret: () => ({ mutateAsync: () => Promise.resolve({}) }),
  useGitHubWebhooks: () => ({ data: { webhooks: [] } }),
  useGitHubWebhooksOf: (ids: string[]) => Object.fromEntries(ids.map((id) => [id, state.hooksOf[id]])),
  useCreateGitHubWebhook: () => ({ isPending: false, mutate: (body: unknown) => state.created.push(body) }),
  useCompleteGitHubWebhookEvents: () => ({ isPending: false, mutate: () => undefined }),
  usePingGitHubWebhook: () => ({ isPending: false, mutate: () => undefined }),
  useDeleteGitHubWebhook: () => ({ isPending: false, mutate: () => undefined }),
  useIntegrationElements: () => ({ data: { elements: [] } }),
  useGenerateGitHubWebhookSecret: () => ({ isPending: false, mutate: () => undefined }),
  useIntegrations: () => ({
    data: [
      { id: "i-shodan", name: "Shodan prod", provider: "shodan", status: "connected" },
      { id: "i-opencrq", name: "OpenCRQ risk", provider: "opencrq", status: "connected" },
      { id: "i-gh-1", name: "GitHub Filigran", provider: "github", status: "connected" },
      { id: "i-gh-2", name: "GitHub Labs", provider: "github", status: "connected" },
    ],
  }),
}));
vi.mock("@/hooks/api/useOrganizationContextApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useOrganizationContextApi")>()),
  useOrganizationContext: () => ({
    data: {
      version: 3,
      profile: {
        name: "Acme",
        owned_domains: ["acme.example"],
        attack_surface: { enabled: true, integration: state.passIntegration, integrations: [], cadence_hours: 24, stale_after_days: 30 },
        signal_sources: { excluded: { new_exposure: ["gti:pass"] } },
      },
    },
  }),
  usePatchOrganizationContext: () => ({ isPending: false, mutate: (body: unknown) => state.saved.push(body) }),
}));

vi.mock("@/hooks/api/useCtemSignalsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useCtemSignalsApi")>()),
  useSetCtemSourceUse: () => ({
    isPending: false,
    mutate: (body: { used: boolean }, opts: { onSuccess: (answer: { used: boolean }) => void; onError: (err: Error) => void }) => {
      state.used.push(body);
      if (state.useAnswer instanceof Error) opts.onError(state.useAnswer);
      else opts.onSuccess(state.useAnswer ?? { used: body.used });
    },
  }),
}));

const EXPOSURE: CtemSignalPath = {
  id: "new_exposure",
  label: "New exposure",
  default_lens: "outside",
  listener: false,
  counts: {},
  total: 0,
  configured: true,
  status: "enabled",
  sources: [
    { provider: "shodan", kind: "pass", event: "A new host or port", bound: true, available: true, also_feeds: ["stale_asset", "surface_drift"] },
    { provider: "gti", kind: "pass", event: "A new host or port", bound: false, excluded: true, available: true, also_feeds: ["stale_asset"] },
    { provider: "censys", kind: "listener", event: "A new host", bound: false },
  ],
};
const OTHERS: CtemSignalPath[] = [
  { ...EXPOSURE, id: "stale_asset", label: "Stale or orphaned asset", sources: [] },
  { ...EXPOSURE, id: "surface_drift", label: "Attack-surface drift", sources: [] },
];

function open(path: CtemSignalPath = EXPOSURE) {
  const paths = [path, ...OTHERS];
  const view = renderWithProviders(
    <MemoryRouter>
      <SignalPathSettings path={path} paths={paths} connected={connectedProviders(paths)} />
    </MemoryRouter>,
  );
  // #2506: the panel is a table; each row opens its configuration from its Configure button.
  for (const button of screen.queryAllByTestId("ctem-path-source-configure")) fireEvent.click(button);
  return view;
}

/** The rows of the table by provider, in the order of the path's sources. */
function rowsBy(path: CtemSignalPath = EXPOSURE) {
  const rows = screen.getAllByTestId("ctem-path-source-row");
  return (path.sources ?? []).map((s) => rows.find((r) => r.getAttribute("data-provider") === s.provider) as HTMLElement);
}

/** The opened configuration of one source, by provider. */
function configOf(provider: string): HTMLElement {
  return screen.getAllByTestId("ctem-path-source").find((c) => c.getAttribute("data-provider") === provider) as HTMLElement;
}

beforeEach(() => {
  state.admin = true;
  state.saved = [];
  state.used = [];
  state.useAnswer = null;
  state.passIntegration = "i-shodan";
});

describe("per path exclusion rules (#1445)", () => {
  it("reads an excluded source as excluded, its provider still connected, and never offers to connect it", () => {
    const only = { sources: [{ provider: "gti", kind: "pass" as const, event: "", bound: false, excluded: true, available: true }] };
    expect(pathStatus(only)).toBe("not_connected");
    expect(connectedProviders([only]).has("gti")).toBe(true);
    expect(sourceState(only.sources[0], new Set(["gti"]))).toBe("excluded");
    expect(connectTarget(only)).toBeNull();
    expect(canExclude(only.sources[0])).toBe(true);
    expect(canExclude({ provider: "censys", kind: "listener", event: "", bound: false })).toBe(false);
  });
});

describe("the paths a Settings pass stops (#2784)", () => {
  it("lists every path one of whose sources is that pass, and no other", () => {
    const paths = [EXPOSURE, ...OTHERS, { ...EXPOSURE, id: "coverage_gap", label: "Blind spot", sources: [{ provider: "opencrq", kind: "pass" as const, event: "", bound: true }] }];
    expect(profilePassPaths(paths, "attack_surface")).toEqual([{ path: "new_exposure", label: "New exposure" }]);
    expect(profilePassPaths(paths, "evidence_health")).toEqual([{ path: "coverage_gap", label: "Blind spot" }]);
  });
});

describe("the sources side panel (#1445)", () => {
  it("lists every source with its state and the control that exists for it", () => {
    open();
    expect(rowsBy().map((r) => r.getAttribute("data-state"))).toEqual(["bound", "excluded", "not_connected"]);
    const [shodan, gti, censys] = [configOf("shodan"), configOf("gti"), configOf("censys")];
    expect(within(shodan).getByTestId("ctem-path-source-runs-on").textContent).toContain("Shodan prod");
    // #3934: the Integrations column names the integration the pass runs on, as Runs on does, never "No integration".
    const [shodanRow, , censysRow] = rowsBy();
    expect(within(shodanRow).getByTestId("ctem-path-source-integration-first").textContent).toBe("Shodan prod");
    expect(within(censysRow).getByTestId("ctem-path-source-integration").textContent).toBe("No integration");
    // #2740: the paths the pass feeds read as chips, this path first and marked.
    const feeds = within(shodan).getAllByTestId("ctem-path-source-feed");
    expect(feeds[0].getAttribute("data-current")).toBe("true");
    expect(feeds.map((f) => f.textContent).slice(1)).toEqual(["Stale or orphaned asset", "Attack-surface drift"]);
    expect(within(shodan).getByTestId("ctem-path-source-integrations")).toContainElement(within(shodan).getByTestId("ctem-path-source-pass"));
    expect(within(shodan).getByTestId("ctem-path-source-paths")).toContainElement(within(shodan).getByTestId("ctem-path-source-use"));
    expect(within(gti).getByTestId("ctem-path-source-use").getAttribute("aria-checked")).toBe("false");
    expect(within(censys).getByTestId("ctem-path-source-connect")).toBeTruthy();
    expect(within(censys).queryByTestId("ctem-path-source-use")).toBeNull();
  });

  it("says a connected pass with no integration of its provider is not set up, never No integration (#3934)", () => {
    // The pass declares an integration of another provider: nothing it runs on is a Shodan integration.
    state.passIntegration = "i-opencrq";
    open();
    const [shodanRow] = rowsBy();
    expect(within(shodanRow).getByTestId("ctem-path-source-integration").textContent).toBe("Pass not set up");
    expect(within(configOf("shodan")).getByTestId("ctem-path-source-runs-on").textContent).toBe("None");
    // Its settings stay one click away to set it up.
    expect(within(configOf("shodan")).getByTestId("ctem-path-source-settings")).toBeTruthy();
  });

  it("puts an excluded source back on the path, and says so once it is read back (#6987)", async () => {
    open();
    fireEvent.click(within(configOf("gti")).getByTestId("ctem-path-source-use"));
    expect(state.used).toEqual([{ trigger_path: "new_exposure", source_key: "gti:pass", used: true }]);
    // The server decides where the choice is stored: the panel no longer writes the profile lists.
    expect(state.saved).toHaveLength(0);
    expect(await screen.findByText("Source used on this path")).toBeTruthy();
  });

  it("never reports success when the state read back did not change (#6987)", async () => {
    state.useAnswer = { used: true };
    open();
    fireEvent.click(within(configOf("shodan")).getByTestId("ctem-path-source-use"));
    expect(await screen.findByText("The source was not changed on this path")).toBeTruthy();
    expect(screen.queryByText("Source taken off this path")).toBeNull();
  });

  it("shows why the server refused the switch (#6987)", async () => {
    state.useAnswer = new Error("No integration of this source is connected");
    open();
    fireEvent.click(within(configOf("gti")).getByTestId("ctem-path-source-use"));
    expect(await screen.findByText("The source was not changed on this path")).toBeTruthy();
    expect(screen.getByText("No integration of this source is connected")).toBeTruthy();
  });

  it("takes one source off this path without turning its pass off", () => {
    open();
    const shodan = configOf("shodan");
    fireEvent.click(within(shodan).getByTestId("ctem-path-source-use"));
    expect(state.used).toEqual([{ trigger_path: "new_exposure", source_key: "shodan:pass", used: false }]);
    // The pass stays on: its field is not sent at all.
    expect(state.saved).toHaveLength(0);
  });

  it("turns the evidence health pass off on the single connected OpenCRQ, naming it so the off holds (#1937)", () => {
    const decay: CtemSignalPath = {
      ...EXPOSURE,
      id: "coverage_gap",
      label: "Blind spot or coverage gap",
      sources: [{ provider: "opencrq", kind: "pass", event: "A scenario with no evidence", bound: true, available: true, also_feeds: ["stale_asset"] }],
    };
    open(decay);
    const row = screen.getByTestId("ctem-path-source");
    // None declared: the pass runs on the single connected OpenCRQ, and says so.
    expect(within(row).getByTestId("ctem-path-source-runs-on").textContent).toContain("OpenCRQ risk");
    // #3934: its row's Integrations column names the same integration.
    expect(screen.getByTestId("ctem-path-source-integration-first").textContent).toBe("OpenCRQ risk");
    const pass = within(row).getByTestId("ctem-path-source-pass");
    expect(pass.getAttribute("aria-checked")).toBe("true");
    fireEvent.click(pass);
    // #2784: the pass feeds two paths, so the off asks first and names both.
    expect(state.saved).toHaveLength(0);
    const list = screen.getByTestId("ctem-confirm-paths-off-list");
    expect(within(list).getAllByRole("listitem").map((li) => li.textContent)).toEqual(["Blind spot or coverage gap", "Stale or orphaned asset"]);
    fireEvent.click(screen.getByRole("button", { name: "Turn off" }));
    const body = state.saved[0] as { fields: Record<string, { enabled: boolean; integration: string }> };
    // `enabled: false` with none declared is the legacy default read as on: the off names the integration.
    expect(body.fields.evidence_health).toMatchObject({ enabled: false, integration: "i-opencrq" });
    expect(Object.keys(body.fields)).toEqual(["evidence_health"]);
  });

  it("asks before the scheduled pass goes off on several paths, and Cancel keeps it on (#2784)", () => {
    open();
    const shodan = configOf("shodan");
    fireEvent.click(within(shodan).getByTestId("ctem-path-source-pass"));
    expect(screen.getByText("Turn off the scheduled pass?")).toBeTruthy();
    const list = screen.getByTestId("ctem-confirm-paths-off-list");
    expect(within(list).getAllByRole("listitem")).toHaveLength(3);
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(state.saved).toHaveLength(0);
    expect(screen.queryByTestId("ctem-confirm-paths-off-list")).toBeNull();
    // The note under the chips names its switch.
    expect(within(shodan).getByTestId("ctem-path-source-shared").textContent).toContain("Turning off the scheduled pass stops all of them.");
  });

  it("turns a source off one path without asking: Use on this path stops one path alone (#2784)", () => {
    open();
    fireEvent.click(within(configOf("shodan")).getByTestId("ctem-path-source-use"));
    expect(screen.queryByTestId("ctem-confirm-paths-off-list")).toBeNull();
    expect(state.used).toHaveLength(1);
  });

  it("opens another path from its chip with the same source opened; the current chip is no button (#2784)", () => {
    const opened: string[] = [];
    const paths = [EXPOSURE, ...OTHERS];
    renderWithProviders(
      <MemoryRouter>
        <SignalPathSettings path={EXPOSURE} paths={paths} connected={connectedProviders(paths)} onOpenPath={(id) => opened.push(id)} />
      </MemoryRouter>,
    );
    fireEvent.click(rowsBy()[0]);
    const feeds = within(configOf("shodan")).getAllByTestId("ctem-path-source-feed");
    expect(feeds[0].tagName).toBe("SPAN");
    expect(feeds[0].getAttribute("aria-current")).toBe("true");
    const stale = within(configOf("shodan")).getByRole("button", { name: "Open Stale or orphaned asset" });
    fireEvent.click(stale);
    expect(opened).toEqual(["stale_asset"]);
  });

  it("shows a reader the same states without controls that write", () => {
    state.admin = false;
    open();
    expect(screen.getByTestId("ctem-path-sources-read-only")).toBeTruthy();
    for (const control of [...screen.getAllByTestId("ctem-path-source-use"), ...screen.getAllByTestId("ctem-path-source-pass")]) {
      expect(control.hasAttribute("disabled")).toBe(true);
    }
    fireEvent.click(screen.getAllByTestId("ctem-path-source-use")[0]);
    expect(state.used).toHaveLength(0);
  });

  it("gives a reader Connect on an integration source only, never on a profile pass (UX r1 #1461 B1)", () => {
    state.admin = false;
    const path: CtemSignalPath = {
      ...EXPOSURE,
      sources: [
        { provider: "gti", kind: "pass", event: "A new host or port", bound: false },
        { provider: "censys", kind: "listener", event: "A new host", bound: false },
      ],
    };
    open(path);
    const [gti, censys] = [configOf("gti"), configOf("censys")];
    expect(gti.getAttribute("data-state")).toBe("not_connected");
    expect(within(gti).queryByTestId("ctem-path-source-connect")).toBeNull();
    expect(within(censys).getByTestId("ctem-path-source-connect")).toBeTruthy();
    state.admin = true;
  });

  it("marks the current path chip by tone and a check, never by a longer label (UX r1 #2743 B1)", () => {
    open();
    const current = within(configOf("shodan")).getAllByTestId("ctem-path-source-feed")[0];
    expect(current.getAttribute("aria-current")).toBe("true");
    expect(current.querySelector(".sr-only")?.textContent).toBe("This path");
    expect(current.textContent).not.toContain("(this path)");
  });

  it("draws no empty Integrations section for a pass XTM One runs itself (UX r1 #2743 B2)", () => {
    const stale: CtemSignalPath = {
      ...EXPOSURE,
      id: "stale_asset",
      label: "Stale or orphaned asset",
      sources: [{ provider: "xtm_one", kind: "pass", event: "An asset no sync has seen", bound: true, available: true, also_feeds: ["surface_drift"] }],
    };
    open(stale);
    const row = configOf("xtm_one");
    expect(within(row).queryByTestId("ctem-path-source-integrations")).toBeNull();
    expect(within(row).getByTestId("ctem-path-source-paths")).toBeTruthy();
  });

  it("says why a sync's read failed in its opened row, with the page of its fix (#7331)", () => {
    const error = { integration_id: "i-9", enabled: true, reason: "", reason_code: "read_failed" as const, reason_params: { error: "HTTP 403" }, last_attempt_at: null, fix: "", fix_route: "/integrations" };
    const source = { provider: "defender", kind: "sync", event: "The Defender asset sync reads a vulnerability on one of your devices", bound: true, available: true, error_count: 1 };
    open({ ...EXPOSURE, sources: [{ ...source, errors: [error] }] } as CtemSignalPath);
    const row = configOf("defender");
    expect(within(row).getByTestId("ctem-path-source-fixes").textContent).toContain("Last read failed: HTTP 403");
    expect(within(row).getByTestId("ctem-path-source-fix").getAttribute("href")).toBe("/integrations");
  });

  it("tells who cannot fix a failed read to ask an administrator, with no link (#7331)", () => {
    const error = { integration_id: "i-9", enabled: true, reason: "", reason_code: "read_failed_ask" as const, reason_params: { error: "HTTP 403" }, last_attempt_at: null, fix: "", fix_route: "/ctem/signals" };
    const source = { provider: "defender", kind: "sync", event: "The Defender asset sync reads a vulnerability on one of your devices", bound: true, available: true, error_count: 1 };
    open({ ...EXPOSURE, sources: [{ ...source, errors: [error] }] } as CtemSignalPath);
    const row = configOf("defender");
    expect(within(row).getByTestId("ctem-path-source-fixes").textContent).toContain("Last read failed: HTTP 403. Ask an administrator");
    expect(within(row).queryByTestId("ctem-path-source-fix")).toBeNull();
  });

  it("puts every switch next to its label, the same component in every section (UX r1 #2743 B3)", () => {
    open();
    const shodan = configOf("shodan");
    for (const [id, label] of [
      ["ctem-path-source-pass", "Scheduled pass on"],
      ["ctem-path-source-use", "Use on this path"],
    ]) {
      const control = within(shodan).getByTestId(id);
      expect(control.closest("label")).toHaveTextContent(label);
      expect(within(shodan).getByTestId(`${id}-row`)).toContainElement(control);
    }
  });

  it("sits on the path page as its settings card: no dialog, no Close (#4686 slice 3b)", () => {
    open();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.queryByTestId("ctem-path-sources-close")).toBeNull();
    expect(screen.getByTestId("ctem-path-sources")).toHaveTextContent("Path settings");
  });

  it("names every integration feeding a GitHub listener, says No integration in words, and opens a row on a click anywhere (#2736)", () => {
    const code: CtemSignalPath = {
      ...EXPOSURE,
      id: "code_flaw",
      label: "Code or dependency flaw before production",
      default_lens: "inside",
      sources: [
        { provider: "github", kind: "listener", event: "A Dependabot alert is opened", bound: true },
        { provider: "aikido", kind: "listener", event: "A new issue", bound: false },
      ],
    };
    const paths = [code, ...OTHERS];
    renderWithProviders(
      <MemoryRouter>
        <SignalPathSettings path={code} paths={paths} connected={connectedProviders(paths)} />
      </MemoryRouter>,
    );
    const rows = screen.getAllByTestId("ctem-path-source-row");
    const github = rows.find((r) => r.getAttribute("data-provider") === "github") as HTMLElement;
    const aikido = rows.find((r) => r.getAttribute("data-provider") === "aikido") as HTMLElement;
    // A list in a narrow cell: the first name and +N, never a comma run (UX round 1 on #2741, B4).
    expect(within(github).getByTestId("ctem-path-source-integration-first").textContent).toBe("GitHub Filigran");
    expect(within(github).getByTestId("ctem-path-source-integration-more").textContent).toBe("+1");
    // The drawer names the source as the list chip does (UX advisory A1 on #2741); the Kind cell holds the kind word alone.
    expect(within(github).getByTestId("ctem-path-source-name").textContent).toBe("GitHub Dependabot");
    // The Kind column is one click away in Columns, never drawn by default (#2822).
    expect(within(github).queryByTestId("ctem-path-source-kind")).toBeNull();
    // A source not connected shows Connect on its row (#2822).
    expect(within(aikido).getByTestId("ctem-path-source-row-connect")).toBeTruthy();
    expect(within(aikido).getByTestId("ctem-path-source-integration").textContent).toBe("No integration");
    // A click on the name cell opens the row's configuration in place; the toggle is a chevron with aria-expanded.
    expect(screen.queryAllByTestId("ctem-path-source")).toHaveLength(0);
    fireEvent.click(within(github).getByTestId("ctem-path-source-name"));
    expect(screen.getAllByTestId("ctem-path-source")).toHaveLength(1);
    expect(within(github).getByTestId("ctem-path-source-configure").getAttribute("aria-expanded")).toBe("true");
  });

  const GH = (over: Partial<NonNullable<CtemSignalPath["sources"]>[number]> = {}) => ({
    provider: "github",
    kind: "listener" as const,
    key: "github:listener",
    event: "A Dependabot alert is opened",
    bound: true,
    webhook_events: ["dependabot_alert"],
    provider_webhook_events: ["code_scanning_alert", "dependabot_alert", "secret_scanning_alert"],
    integrations: [
      { id: "i-gh-1", name: "GitHub Filigran", status: "connected", webhook_secret_set: true, last_delivery_at: "2026-11-28T09:00:00Z", used: true },
      { id: "i-gh-2", name: "GitHub Labs", status: "connected", webhook_secret_set: false, last_delivery_at: null, used: true },
    ],
    ...over,
  });
  const codePath = (source: ReturnType<typeof GH>): CtemSignalPath => ({ ...EXPOSURE, id: "code_flaw", label: "Code flaw", sources: [source] });

  it("lists each integration of a webhook listener with its state, last delivery and its own switch, and writes the exclusion (#2736)", () => {
    const path = codePath(GH());
    open(path);
    const config = configOf("github");
    const rows = within(config).getAllByTestId("ctem-path-source-integration-row");
    expect(rows.map((r) => r.getAttribute("data-state"))).toEqual(["connected", "waiting"]);
    expect(within(rows[0]).getByTestId("ctem-path-source-integration-delivery").textContent).not.toContain("Never");
    expect(within(rows[1]).getByTestId("ctem-path-source-integration-delivery").textContent).toContain("Never");
    // The source reads its event on line 2 of the Source cell.
    expect(screen.getByTestId("ctem-path-source-event").textContent).toBe("A Dependabot alert is opened");
    fireEvent.click(within(rows[1]).getByTestId("ctem-path-source-integration-use"));
    const body = state.saved[0] as { fields: { signal_sources: Record<string, unknown> } };
    expect(body.fields.signal_sources.excluded_integrations).toEqual({ "github:listener": ["i-gh-2"] });
    // The other lists travel whole.
    expect(body.fields.signal_sources.excluded).toEqual({ new_exposure: ["gti:pass"] });
  });

  it("reads On only when a used integration can deliver: Waiting for webhook without a secret, On, no delivery yet before any (#2736)", () => {
    const waiting = codePath(GH({ integrations: [{ id: "i-gh-2", name: "GitHub Labs", status: "connected", webhook_secret_set: false, last_delivery_at: null, used: true }] }));
    const first = renderWithProviders(
      <MemoryRouter>
        <SignalPathSettings path={waiting} paths={[waiting, ...OTHERS]} connected={connectedProviders([waiting])} />
      </MemoryRouter>,
    );
    expect(screen.getByTestId("ctem-path-source-row").getAttribute("data-state")).toBe("waiting");
    expect(screen.getByTestId("ctem-path-source-state").textContent).toBe("Waiting for webhook");
    first.unmount();
    const fresh = codePath(GH({ integrations: [{ id: "i-gh-1", name: "GitHub Filigran", status: "connected", webhook_secret_set: true, last_delivery_at: null, used: true }] }));
    const second = renderWithProviders(
      <MemoryRouter>
        <SignalPathSettings path={fresh} paths={[fresh, ...OTHERS]} connected={connectedProviders([fresh])} />
      </MemoryRouter>,
    );
    expect(screen.getByTestId("ctem-path-source-state").textContent).toBe("On, no delivery yet");
    second.unmount();
    const allOff = codePath(GH({ integrations: [{ id: "i-gh-1", name: "GitHub Filigran", status: "connected", webhook_secret_set: true, last_delivery_at: null, used: false }] }));
    renderWithProviders(
      <MemoryRouter>
        <SignalPathSettings path={allOff} paths={[allOff, ...OTHERS]} connected={connectedProviders([allOff])} />
      </MemoryRouter>,
    );
    expect(screen.getByTestId("ctem-path-source-row").getAttribute("data-state")).toBe("off");
  });

  it("reads incomplete when a webhook leaves out its event, even after a delivery (#6860)", () => {
    const delivering = { id: "i-gh-1", name: "GitHub Filigran", status: "connected", webhook_secret_set: true, last_delivery_at: "2026-12-27T09:00:00Z", used: true };
    const path = codePath(
      GH({ integrations: [{ ...delivering, managed_webhooks: 1, incomplete_webhooks: [{ hook_id: 9, target: "acme", missing: ["secret_scanning_alert"] }] }] }),
    );
    open(path);
    expect(screen.getByTestId("ctem-path-source-state").textContent).toBe("Webhook incomplete");
    expect(screen.getByTestId("ctem-path-source-state").querySelector(".text-feedback-success-primary")).toBeNull();
    expect(screen.getByTestId("ctem-path-sources-missing").textContent).toContain("1 source with an incomplete webhook");
    expect(within(configOf("github")).getByTestId("ctem-path-source-webhook-incomplete").textContent).toContain("secret_scanning_alert");
  });

  it("draws a source's signals (30 days) compact with the exact value on hover (UX round 1 on #5234, B1)", () => {
    const path: CtemSignalPath = {
      ...EXPOSURE,
      sources: [
        { ...(EXPOSURE.sources ?? [])[0], count_30d: 4213 },
        { ...(EXPOSURE.sources ?? [])[1], count_30d: 87 },
      ],
    };
    open(path);
    const [busy, small] = rowsBy(path);
    const figure = within(busy).getByTestId("ctem-signal-path-settings-source-count");
    expect(figure).toHaveTextContent("4.2K");
    expect(figure).toHaveAttribute("title", "4,213");
    // A figure drawn whole carries no tooltip.
    const whole = within(small).getByTestId("ctem-signal-path-settings-source-count");
    expect(whole).toHaveTextContent("87");
    expect(whole).not.toHaveAttribute("title");
  });

  it("never reads a path Enabled when its webhook listeners wait for a webhook or are off (UX r1 #2796 B1)", () => {
    const conn = (secret: boolean, used = true) => ({ id: `i-${secret}-${used}`, name: "GitHub", status: "connected", webhook_secret_set: secret, last_delivery_at: null, used });
    const aikido = (integrations: ReturnType<typeof conn>[]) => ({ ...GH({ integrations }), provider: "aikido", key: "aikido:listener" });
    // The API's Enabled is demoted: waiting + off is Not set up, off alone is Off, one live listener beside them is partial.
    expect(pathStatus({ status: "enabled", sources: [GH({ integrations: [conn(false)] }), aikido([conn(true, false)])] })).toBe("not_set_up");
    expect(pathStatus({ status: "enabled", sources: [aikido([conn(true, false)])] })).toBe("off");
    expect(pathStatus({ status: "enabled", sources: [GH({ integrations: [conn(true)] }), aikido([conn(false)])] })).toBe("partly_enabled");
    expect(pathStatus({ status: "partly_enabled", sources: [GH({ integrations: [conn(false)] })] })).toBe("not_set_up");
    // Derived without an API status the same way; a listener that can deliver keeps Enabled.
    expect(pathStatus({ sources: [GH({ integrations: [conn(false)] })] })).toBe("not_set_up");
    expect(pathStatus({ status: "enabled", sources: [GH({ integrations: [conn(true)] })] })).toBe("enabled");
    // An older API without the integrations list keeps its status.
    expect(pathStatus({ status: "enabled", sources: [GH({ integrations: undefined })] })).toBe("enabled");
  });

  it("shows the one next step of an integration that does not deliver: create the GitHub webhook, or the steps by hand (#2822)", () => {
    state.created.length = 0;
    open(codePath(GH()));
    const config = configOf("github");
    // The integration with no secret gets its setup row; the delivering one none.
    const setups = within(config).getAllByTestId("ctem-path-source-webhook-setup");
    expect(setups.map((s) => s.getAttribute("data-integration"))).toEqual(["i-gh-2"]);
    // The explanation matches the state, never "runs while connected".
    expect(config.textContent).not.toContain("A live listener runs while its integration is connected.");
    fireEvent.change(within(setups[0]).getByTestId("ctem-path-source-webhook-target"), { target: { value: "acme" } });
    fireEvent.click(within(setups[0]).getByTestId("ctem-path-source-webhook-create"));
    expect(state.created).toEqual([
      { integrationId: "i-gh-2", repo: "acme", org: true, events: ["code_scanning_alert", "dependabot_alert", "secret_scanning_alert"], ensure_secret: true },
    ]);
    // By hand: the payload URL to copy, the events, the link to GitHub and Check delivery.
    fireEvent.click(within(setups[0]).getByTestId("ctem-path-source-webhook-by-hand"));
    const manual = within(setups[0]).getByTestId("ctem-path-source-webhook-manual");
    expect(manual.textContent).toContain("https://one.example/api/hooks/integrations/i-gh-2");
    expect(manual.textContent).toContain("code_scanning_alert, dependabot_alert, secret_scanning_alert");
    expect(within(manual).getByTestId("ctem-path-source-webhook-open-github").getAttribute("href")).toBe(
      "https://github.com/organizations/acme/settings/hooks/new",
    );
    expect(within(manual).getByTestId("ctem-path-source-webhook-check")).toBeTruthy();
  });

  it("says what is missing in the header: sources waiting for their webhook and not connected (#2822)", () => {
    const waiting = GH({ integrations: [{ id: "i-gh-2", name: "GitHub Labs", status: "connected", webhook_secret_set: false, last_delivery_at: null, used: true }] });
    const path: CtemSignalPath = { ...codePath(waiting), sources: [waiting, { provider: "aikido", kind: "listener", event: "A new issue", bound: false }] };
    renderWithProviders(
      <MemoryRouter>
        <SignalPathSettings path={path} paths={[path, ...OTHERS]} connected={connectedProviders([path])} />
      </MemoryRouter>,
    );
    expect(screen.getByTestId("ctem-path-sources-missing").textContent).toBe("1 source waiting for its webhook, 1 not connected");
    fireEvent.click(screen.getByTestId("ctem-path-sources-start"));
    expect(screen.getAllByTestId("ctem-path-source-webhook-setup")).toHaveLength(1);
  });

  it("offers Add an integration on the source, back to this source once created (#3040)", () => {
    open(codePath(GH()));
    const add = within(configOf("github")).getByTestId("ctem-path-source-integration-add");
    const href = add.getAttribute("href") ?? "";
    expect(href.startsWith("/integrations/new?provider=github&return=")).toBe(true);
    // The return names the path and the source, so the panel reopens on this row (UX round 1 on #3041, B1).
    const back = new URL(decodeURIComponent(href.split("return=")[1]), "https://one.example");
    expect(back.pathname).toBe("/");
    expect(back.searchParams.get("path")).toBe("code_flaw");
    expect(back.searchParams.get("source")).toBe("github:listener");
  });

  it("opens the source named by the page's URL with the panel (UX round 1 on #3041, B1)", () => {
    const path = codePath(GH());
    renderWithProviders(
      <MemoryRouter>
        <SignalPathSettings path={path} paths={[path, ...OTHERS]} connected={connectedProviders([path])} initialSource="github:listener" />
      </MemoryRouter>,
    );
    expect(within(configOf("github")).getByTestId("ctem-path-source-integration-add")).toBeTruthy();
  });

  it("warns under both integrations that receive the same organization (#3040)", () => {
    state.hooksOf = {
      "i-gh-1": [{ repo: "Org-One", target: "integration" }],
      "i-gh-2": [{ repo: "org-one", target: "integration" }],
    };
    try {
      open(codePath(GH()));
      const notes = within(configOf("github")).getAllByTestId("ctem-path-source-integration-overlap");
      expect(notes).toHaveLength(2);
      expect(notes[0].textContent).toContain("Org-One");
      // Each note sits in its own integration's block, right under that integration's row (UX round 1 on #3041, B2).
      const blocks = within(configOf("github")).getAllByTestId("ctem-path-source-integration-block");
      for (const block of blocks) {
        const row = within(block).getByTestId("ctem-path-source-integration-row");
        const note = within(block).getByTestId("ctem-path-source-integration-overlap");
        expect(row.nextElementSibling).toBe(note);
        expect(note.closest("[data-testid='ctem-path-source-integration-block']")?.getAttribute("data-integration")).toBe(row.getAttribute("data-integration"));
      }
    } finally {
      state.hooksOf = {};
    }
  });

  it("says a source taken off the path is not used here, never that no integration is used (#6998)", () => {
    open(codePath(GH({ bound: false, excluded: true, available: true })));
    const config = configOf("github");
    expect(config.getAttribute("data-state")).toBe("excluded");
    expect(within(config).getByTestId("ctem-path-source-honest-state").textContent).toBe("Not used on this path: it records nothing here.");
    // Its integrations keep their own switches on.
    for (const use of within(config).getAllByTestId("ctem-path-source-integration-use")) expect(use.getAttribute("aria-checked")).toBe("true");
  });

  it("keeps the line of every other state of a webhook source (#6998)", () => {
    const one = { id: "i-gh-1", name: "GitHub Filigran", status: "connected", webhook_secret_set: true, last_delivery_at: "2026-11-28T09:00:00Z", used: true };
    const line = (integration: typeof one) => {
      const view = open(codePath(GH({ integrations: [integration] })));
      const text = screen.getByTestId("ctem-path-source-honest-state").textContent;
      view.unmount();
      return text;
    };
    expect(line(one)).toBe("Each delivery from its integrations is recorded as it arrives.");
    expect(line({ ...one, used: false })).toBe("Off: no integration is used on it.");
    expect(line({ ...one, webhook_secret_set: false })).toBe("It records nothing until a signed webhook from one of its integrations reaches XTM One.");
    // Not connected: the Integrations section says it, alone.
    open(codePath(GH({ bound: false, integrations: [{ ...one, status: "disconnected" }] })));
    expect(screen.queryByTestId("ctem-path-source-honest-state")).toBeNull();
    expect(screen.getByTestId("ctem-path-source-not-connected")).toBeTruthy();
  });

  it("names the other paths that use the source, never the ones it could feed (#6998)", () => {
    const pass = (over: Partial<NonNullable<CtemSignalPath["sources"]>[number]>) => ({ ...(EXPOSURE.sources ?? [])[0], ...over });
    const note = (own: ReturnType<typeof pass>, stale: ReturnType<typeof pass>) => {
      const path = { ...EXPOSURE, sources: [own] };
      const paths = [path, { ...OTHERS[0], sources: [stale] }, { ...OTHERS[1], sources: [pass({ bound: false, excluded: true })] }];
      const view = renderWithProviders(
        <MemoryRouter>
          <SignalPathSettings path={path} paths={paths} connected={connectedProviders(paths)} />
        </MemoryRouter>,
      );
      fireEvent.click(screen.getByTestId("ctem-path-source-configure"));
      const text = screen.getByTestId("ctem-path-source-use-row").textContent;
      view.unmount();
      return text;
    };
    const off = pass({ bound: false, excluded: true });
    expect(note(pass({}), pass({}))).toContain("Other paths using it: Stale or orphaned asset.");
    expect(note(off, pass({}))).toContain("Other paths using it: Stale or orphaned asset.");
    expect(note(pass({}), off)).toContain("No other path uses it.");
    expect(note(off, off)).toContain("No other path uses it.");
  });

  it("names the integration of a pass a reader cannot open, from the path answer (#6998)", () => {
    const hidden = { id: "i-hidden", name: "Shodan team", status: "connected", webhook_secret_set: false, last_delivery_at: null, used: true };
    const surface = { attack_surface: { enabled: true, integration: "i-hidden", integrations: [], cadence_hours: 24, stale_after_days: 30 } } as never;
    expect(passSourceRunsOn({ provider: "shodan", kind: "pass", integrations: [hidden] }, surface, [])).toEqual(["Shodan team"]);
    expect(passSourceRunsOn({ provider: "opencrq", kind: "pass", integrations: [{ ...hidden, name: "OpenCRQ risk" }] }, {}, [])).toEqual(["OpenCRQ risk"]);
    expect(passSourceRunsOn({ provider: "opencrq", kind: "pass", integrations: [{ ...hidden, id: "oauth_default" }] }, {}, [])).toEqual([]);
  });

  it("counts the integrations not connected one by one in the header (#3040)", () => {
    const four = GH({
      integrations: [
        ...GH().integrations.map((i) => ({ ...i, webhook_secret_set: true, last_delivery_at: "2026-11-28T09:00:00Z" })),
        { id: "i-gh-3", name: "GitHub three", status: "disconnected", webhook_secret_set: false, last_delivery_at: null, used: true },
      ],
    });
    const path: CtemSignalPath = { ...codePath(four), sources: [four] };
    renderWithProviders(
      <MemoryRouter>
        <SignalPathSettings path={path} paths={[path, ...OTHERS]} connected={connectedProviders([path])} />
      </MemoryRouter>,
    );
    expect(screen.getByTestId("ctem-path-sources-missing").textContent).toBe("1 not connected");
  });

  it("lays every integration row on one shared grid, a disconnected row included (UX r1 #2796 B2)", () => {
    const path = codePath(GH({ integrations: [...GH().integrations, { id: "i-gh-3", name: "GitHub archive", status: "disconnected", webhook_secret_set: false, last_delivery_at: null, used: true }] }));
    open(path);
    const list = within(configOf("github")).getByTestId("ctem-path-source-integration-rows");
    // Every row, the disconnected one without a switch included, fills the same four cells of the shared grid.
    const rows = within(list).getAllByTestId("ctem-path-source-integration-row");
    expect(rows).toHaveLength(GH().integrations.length + 1);
    for (const row of rows) {
      expect(row.children).toHaveLength(4);
    }
  });
});
