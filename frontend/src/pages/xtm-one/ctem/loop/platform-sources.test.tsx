// The platform signal sources (#2434): switch, run-as, status and reason per source; Set up opens the enable dialog.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { renderWithProviders } from "@/testing/providers";
import type { CtemPlatformSource, CtemSignalPath } from "@/hooks/api/useCtemSignalsApi";
import { SignalPathSettings } from "./SignalPathSettings";
import { connectedProviders, pathStatus, pathStatusLabel } from "./signal-sources";
import { ADDED_SOURCE_STATE_LABEL, feedsOfPath, PATH_FEED_STATE_LABEL, pathFeedState, SOURCE_STATE_TONE, sourcePathState } from "./signals-sources-model";
import { enableRefusalText, isProvisioned, PLATFORM_SOURCE_REASON, platformSourceReason } from "./platform-sources";

const state = vi.hoisted(() => ({
  admin: true,
  sources: [] as CtemPlatformSource[],
  enabled: [] as unknown[],
  disabled: [] as unknown[],
  refuse: null as null | { code: string; params: Record<string, string> },
}));

vi.mock("@/hooks/useAuth", () => ({ useAuth: () => ({ isAdmin: state.admin }) }));
vi.mock("@/hooks/api/useIntegrationApi", () => ({ useIntegrations: () => ({ data: [] }) }));
vi.mock("@/hooks/api/useAuthApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useAuthApi")>()),
  useUsers: () => ({ data: [{ id: "u-1", email: "soc@acme.example", full_name: "SOC lead", is_active: true }] }),
  // The run-as name is read from the person directory (#5130).
  useUserDirectoryByIds: () => ({ data: [{ id: "u-1", email: "soc@acme.example", full_name: "SOC lead" }] }),
  useModuleRunAsCandidates: () => ({
    data: [
      { id: "u-1", name: "SOC lead", email: "soc@acme.example", is_self: false, selectable: true, reason: null },
      { id: "u-2", name: "Intern", email: "intern@acme.example", is_self: false, selectable: false, reason: "no_integration" },
    ],
    isError: false,
  }),
}));
vi.mock("@/hooks/api/useOrganizationContextApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useOrganizationContextApi")>()),
  useOrganizationContext: () => ({ data: { version: 1, profile: { name: "Acme" } } }),
  usePatchOrganizationContext: () => ({ isPending: false, mutate: () => undefined }),
}));
vi.mock("@/hooks/api/useCtemSignalsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useCtemSignalsApi")>()),
  useCtemPlatformSources: () => ({ data: { sources: state.sources } }),
  useEnableCtemPlatformSource: () => ({
    isPending: false,
    mutate: (body: unknown, opts: { onSuccess?: () => void; onError?: (e: unknown) => void }) => {
      state.enabled.push(body);
      if (state.refuse) opts.onError?.(Object.assign(new Error("refused"), { status: 400, detail: state.refuse }));
      else opts.onSuccess?.();
    },
  }),
  useDisableCtemPlatformSource: () => ({ isPending: false, mutate: (id: string) => state.disabled.push(id) }),
}));

function source(over: Partial<CtemPlatformSource> = {}): CtemPlatformSource {
  return {
    id: null,
    provider: "openaev",
    kind: "listener",
    integration_id: "i-oaev",
    integration_name: "OpenAEV test",
    integration_connected: true,
    enabled: false,
    run_as_user_id: null,
    status: "off",
    reason: null,
    reason_code: null,
    reason_params: {},
    checked_at: null,
    ...over,
  };
}

describe("the OpenCTI listener on with no organization monitored (#7504)", () => {
  const listener = { provider: "opencti", kind: "listener" as const, event: "A report or incident names one of your tracked organizations", bound: true, no_organization_monitored: true };
  const path: CtemSignalPath = {
    id: "third_party_event",
    label: "Third-party event",
    default_lens: "outside",
    listener: true,
    counts: {},
    total: 0,
    configured: true,
    status: "enabled",
    sources: [listener],
  };
  const show = () => {
    state.sources = [
      source({ id: "s-1", provider: "opencti", integration_id: "i-octi", integration_name: "OpenCTI", enabled: true, run_as_user_id: "u-1", status: "waiting", reason_code: "no_organization_monitored", fix_route: "/ctem/inventory/business?card=tracked_organizations" }),
    ];
    renderWithProviders(
      <MemoryRouter>
        <SignalPathSettings path={path} paths={[path]} connected={connectedProviders([path])} />
      </MemoryRouter>,
    );
    fireEvent.click(screen.getByTestId("ctem-path-source-row"));
  };

  it("says what is missing and leads to it, never Off, an error or Set up", () => {
    state.admin = true;
    show();
    expect(pathStatus(path)).toBe("enabled");
    expect(screen.getByTestId("ctem-path-source-state").textContent).toBe("No organization monitored");
    expect(screen.getByTestId("ctem-platform-source-status").textContent).toBe("No organization monitored");
    expect(screen.getByTestId("ctem-platform-source-reason").textContent).toBe(
      "The source is on, but no tracked organization is monitored yet: it has nothing to watch. Turn on the monitoring of a tracked organization.",
    );
    expect(screen.getByTestId("ctem-platform-source-organizations").getAttribute("href")).toBe("/ctem/inventory/business?card=tracked_organizations");
    // The card header leads to the organizations too: the source is on, there is nothing to start.
    expect(screen.getByTestId("ctem-path-sources-organizations").textContent).toBe("Open tracked organizations");
    expect(screen.queryByTestId("ctem-path-sources-start")).toBeNull();
    expect(screen.queryByTestId("ctem-path-source-set-up")).toBeNull();
  });

  it("gives a reader the reason with no instruction and no link they cannot follow", () => {
    state.admin = false;
    show();
    expect(screen.getByTestId("ctem-platform-source-reason").textContent).toBe(
      "The source is on, but no tracked organization is monitored yet: it has nothing to watch.",
    );
    expect(screen.queryByTestId("ctem-platform-source-organizations")).toBeNull();
    expect(screen.queryByTestId("ctem-path-sources-organizations")).toBeNull();
    state.admin = true;
  });

  it("reads the same word on the path page and the source page, until an organization is monitored", () => {
    const integrations = [{ id: "i-octi", name: "OpenCTI", status: "connected", webhook_secret_set: true, last_delivery_at: null, used: true }];
    const waiting = [{ ...listener, integrations }];
    expect(feedsOfPath({ id: path.id, sources: waiting }, []).map(pathFeedState)).toEqual(["no_organization"]);
    const added = { provider: "opencti", paused: false, status: "connected", paths: [path.id] };
    expect(sourcePathState(added, path.id, waiting)).toBe("no_organization");
    expect(sourcePathState(added, path.id, [{ ...listener, no_organization_monitored: false }])).toBe("reading");
    // The source itself waits when all its paths do; a path taken off it still reads Not used here (UX round 1 on #7512).
    const held = { ...added, state: "no_organization" as const };
    expect(sourcePathState(held, path.id, waiting)).toBe("no_organization");
    expect(sourcePathState({ ...held, excluded_paths: [path.id] }, path.id, waiting)).toBe("excluded");
    expect(ADDED_SOURCE_STATE_LABEL.no_organization).toBe(PATH_FEED_STATE_LABEL.no_organization);
    expect(SOURCE_STATE_TONE.no_organization).toBe("neutral");
  });
});

const PROVEN: CtemSignalPath = {
  id: "proven_exploitable",
  label: "Proven exploitable",
  default_lens: "inside",
  listener: true,
  counts: {},
  total: 0,
  configured: false,
  status: "not_connected",
  sources: [{ provider: "openaev", kind: "listener", event: "A simulation proves an exposure", bound: false }],
};

/** #2506: the panel is a table; each row opens its configuration from its Configure button. */
function openConfigs() {
  for (const button of screen.queryAllByTestId("ctem-path-source-configure")) fireEvent.click(button);
}

function open() {
  const view = renderWithProviders(
    <MemoryRouter>
      <SignalPathSettings path={PROVEN} paths={[PROVEN]} connected={new Set(["openaev", ...connectedProviders([PROVEN])])} />
    </MemoryRouter>,
  );
  openConfigs();
  return view;
}

beforeEach(() => {
  state.admin = true;
  state.sources = [source()];
  state.enabled = [];
  state.disabled = [];
  state.refuse = null;
});

describe("platform source rules (#2434)", () => {
  it("knows which sources XTM One provisions", () => {
    expect(isProvisioned({ provider: "openaev", kind: "listener" })).toBe(true);
    expect(isProvisioned({ provider: "opencti", kind: "pir_playbook" })).toBe(true);
    expect(isProvisioned({ provider: "aikido", kind: "listener" })).toBe(false);
  });

  it("renders every reason code in words, never the English line", () => {
    const t = (key: string, values?: Record<string, string | number>) => key.replace(/\{(\w+)\}/g, (_, k) => String(values?.[k] ?? ""));
    expect(platformSourceReason({ reason_code: "run_as_no_integration", reason_params: { provider: "OpenCTI" } }, t)).toContain("no connected OpenCTI integration");
    expect(platformSourceReason({ reason_code: null, reason_params: {} }, t)).toBeNull();
    expect(enableRefusalText({ detail: { code: "no_webhook_secret", params: {} } }, t)).toBe(PLATFORM_SOURCE_REASON.no_webhook_secret);
    expect(enableRefusalText({ detail: "plain" }, t)).toBeNull();
  });
});

describe("the path panel (#2434)", () => {
  it("shows Off per integration, and Set up opens the enable dialog that provisions as the run-as", () => {
    open();
    const line = screen.getByTestId("ctem-platform-source");
    expect(within(line).getByTestId("ctem-platform-source-status").textContent).toBe("Off");
    fireEvent.click(screen.getByTestId("ctem-path-source-set-up"));
    const dialog = screen.getByTestId("ctem-platform-source-enable");
    const submit = within(dialog).getByTestId("ctem-platform-source-enable-submit");
    expect(submit).toBeDisabled();
  });

  it("a refused enable shows the reason on the run-as field, marked invalid", () => {
    state.sources = [source({ run_as_user_id: "u-1" })];
    state.refuse = { code: "run_as_no_integration", params: { provider: "OpenAEV" } };
    open();
    fireEvent.click(screen.getByTestId("ctem-path-source-set-up"));
    fireEvent.click(screen.getByTestId("ctem-platform-source-enable-submit"));
    expect(state.enabled).toEqual([{ provider: "openaev", kind: "listener", integration_id: "i-oaev", run_as_user_id: "u-1" }]);
    expect(screen.getByTestId("ctem-platform-source-refusal").textContent).toContain("no connected OpenAEV integration");
    expect(screen.getByLabelText("Act in OpenAEV as").getAttribute("aria-invalid")).toBe("true");
  });

  it("marks Run as required and explains it in an info bubble (UX round 1 on #2442, B2)", () => {
    open();
    fireEvent.click(screen.getByTestId("ctem-path-source-set-up"));
    const dialog = screen.getByTestId("ctem-platform-source-enable");
    expect(within(dialog).getByLabelText("Required").textContent).toBe("*");
    expect(within(dialog).getByLabelText("About this field")).toBeTruthy();
  });

  it("a source in error reads Error on its row and the path says how many sources are in error (B1)", () => {
    const errored: CtemSignalPath = {
      ...PROVEN,
      status: "error",
      sources: [{ provider: "openaev", kind: "listener", event: "A simulation proves an exposure", bound: false, error_count: 1 }],
    };
    state.sources = [source({ status: "error", reason_code: "provider_error", reason_params: { detail: "unreachable" } })];
    renderWithProviders(
      <MemoryRouter>
        <SignalPathSettings path={errored} paths={[errored]} connected={new Set(["openaev"])} />
      </MemoryRouter>,
    );
    openConfigs();
    // The path's own status reads on its page header (#4686 slice 3b), the same words.
    expect(pathStatus(errored)).toBe("error");
    expect(screen.getByTestId("ctem-path-source-state").textContent).toBe("Error");
    expect(screen.getByTestId("ctem-platform-source-status").textContent).toBe("Error");
  });

  it("a connected provider with its source off reads Not set up on the path, never Not connected (B1)", () => {
    const off: CtemSignalPath = {
      ...PROVEN,
      status: "not_set_up",
      sources: [{ provider: "openaev", kind: "listener", event: "A simulation proves an exposure", bound: false, not_set_up: true }],
    };
    renderWithProviders(
      <MemoryRouter>
        <SignalPathSettings path={off} paths={[off]} connected={new Set(["openaev"])} />
      </MemoryRouter>,
    );
    expect(pathStatusLabel(off, (s: string) => s)).toBe("Not set up");
    // One word per source, the path list's (A4 of #2436): a provisioned source with every line off reads Not set up.
    expect(screen.getByTestId("ctem-path-source-state").textContent).toBe("Not set up");
  });

  it("an enabled source shows its run-as and status; the switch off disables it", () => {
    state.sources = [source({ id: "s-1", enabled: true, run_as_user_id: "u-1", status: "connected" })];
    open();
    expect(screen.getByTestId("ctem-platform-source-run-as").textContent).toContain("SOC lead");
    expect(screen.getByTestId("ctem-platform-source-status").textContent).toBe("Connected");
    expect(screen.queryByTestId("ctem-path-source-set-up")).toBeNull();
    fireEvent.click(screen.getByTestId("ctem-platform-source-switch"));
    // One path fed: no dialog, the off is immediate.
    expect(screen.queryByTestId("ctem-confirm-paths-off-list")).toBeNull();
    expect(state.disabled).toEqual(["s-1"]);
  });

  it("Provisioned off on a source feeding 5 paths names the 5 paths first; Cancel keeps it on (#2784)", () => {
    const feeds = ["Proven exploitable", "Finding on an asset", "Exposure validated", "Control failed", "Detection gap"].map((label, i) => ({ path: `p${i}`, label }));
    state.sources = [source({ id: "s-1", enabled: true, run_as_user_id: "u-1", status: "connected", feeds })];
    open();
    fireEvent.click(screen.getByTestId("ctem-platform-source-switch"));
    expect(screen.getByText("Turn off OpenAEV test?")).toBeTruthy();
    const list = screen.getByTestId("ctem-confirm-paths-off-list");
    expect(within(list).getAllByRole("listitem").map((li) => li.textContent)).toEqual(feeds.map((f) => f.label));
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(state.disabled).toEqual([]);
    fireEvent.click(screen.getByTestId("ctem-platform-source-switch"));
    fireEvent.click(screen.getByRole("button", { name: "Turn off" }));
    expect(state.disabled).toEqual(["s-1"]);
  });

  it("Provisioned on never asks (#2784)", () => {
    state.sources = [source({ feeds: [{ path: "a", label: "A" }, { path: "b", label: "B" }] })];
    open();
    fireEvent.click(screen.getByTestId("ctem-platform-source-switch"));
    expect(screen.queryByTestId("ctem-confirm-paths-off-list")).toBeNull();
    expect(screen.getByTestId("ctem-platform-source-enable")).toBeTruthy();
  });

  it("asks who XTM One acts as in the module, and an enabled source can change it (#2650)", () => {
    state.sources = [source({ id: "s-1", enabled: true, run_as_user_id: "u-1", status: "connected" })];
    open();
    fireEvent.click(screen.getByTestId("ctem-platform-source-run-as-change"));
    const dialog = screen.getByTestId("ctem-platform-source-enable");
    expect(within(dialog).getAllByText("Act in OpenAEV as").length).toBeGreaterThan(0);
    fireEvent.click(within(dialog).getByTestId("ctem-platform-source-enable-submit"));
    expect(state.enabled).toEqual([{ provider: "openaev", kind: "listener", integration_id: "i-oaev", run_as_user_id: "u-1" }]);
  });

  it("an error reads its reason in words", () => {
    state.sources = [source({ id: "s-1", enabled: true, run_as_user_id: "u-1", status: "error", reason_code: "run_as_inactive", reason: "x" })];
    open();
    expect(screen.getByTestId("ctem-platform-source-status").textContent).toBe("Error");
    expect(screen.getByTestId("ctem-platform-source-reason").textContent).toBe(PLATFORM_SOURCE_REASON.run_as_inactive);
  });

  it("a reader sees the states without controls", () => {
    state.admin = false;
    state.sources = [];
    open();
    expect(screen.queryByTestId("ctem-path-source-set-up")).toBeNull();
    expect(screen.queryByTestId("ctem-platform-source-switch")).toBeNull();
  });
});
