// The Add source dialog and the sources already added (#6853): never offered as new, never routed again.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";

import { api } from "@/lib/api";
import { renderWithProviders } from "@/testing/providers";
import { AddSourceDialog } from "./AddSourceDialog";
import SignalPathPage from "./SignalPathPage";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn(), postForm: vi.fn() },
}));
vi.mock("@/hooks/useAuth", () => ({ useAuth: () => ({ isAdmin: true, user: { id: "u1" } }) }));

const held = vi.hoisted(() => ({ integrations: [] as { id: string; provider: string; name: string; status: string }[] }));
vi.mock("@/hooks/api/useIntegrationApi", () => ({ useIntegrations: () => ({ data: held.integrations }) }));

const get = vi.mocked(api.get);
const post = vi.mocked(api.post);

const integration = (id: string, status = "connected") => ({ id, provider: "aikido", name: `Aikido ${id}`, status });
const added = (id: string, over: Record<string, unknown> = {}) => ({
  provider: "aikido",
  integration_id: id,
  name: `Aikido ${id}`,
  status: "connected",
  state: "reading",
  paused: false,
  paths: ["path_a"],
  kinds: [],
  findings_30d: 0,
  ...over,
});
const OWN = added("", { provider: "xtm_one", name: "xtm_one", status: "" });
const PATHS = ["path_a", "path_b"].map((id) => ({ id, label: id, default_lens: "inside", listener: false, counts: {}, total: 0, configured: false, sources: [] }));
const provider = (key: string, needs: boolean) => ({
  provider: key,
  needs_integration: needs,
  kinds: [],
  paths: ["path_a", "path_b"],
  sources: [{ source_key: `${key}:pass`, kind: "pass", paths: ["path_a", "path_b"], suggested_paths: ["path_a"] }],
});

/** What the added sources read answers; a test may replace it to hold or refuse the read. */
let readAdded: (url: string) => Promise<unknown>;
const sourcesAre = (rows: Record<string, unknown>[]) => {
  readAdded = async (url) => {
    const params = new URL(url, "http://x").searchParams;
    const offset = Number(params.get("offset"));
    return { total: rows.length, offset, limit: 200, sources: rows.slice(offset, offset + Number(params.get("limit"))) };
  };
};

beforeEach(() => {
  vi.clearAllMocks();
  held.integrations = [integration("a1"), integration("a2")];
  sourcesAre([]);
  get.mockImplementation(async (url: string) => {
    if (url.startsWith("/ctem-signals/added-sources/catalog")) return { providers: [provider("aikido", true), provider("xtm_one", false)] };
    if (url.startsWith("/ctem-signals/added-sources")) return readAdded(url);
    if (url.startsWith("/ctem-signals/routes")) return { routes: [] };
    return { paths: PATHS };
  });
});

function Probe() {
  return <output data-testid="location">{useLocation().pathname}</output>;
}

const onAdded = vi.fn();
const onOpenChange = vi.fn();
const renderDialog = () =>
  renderWithProviders(
    <MemoryRouter initialEntries={["/ctem/signals/configuration/sources"]}>
      <AddSourceDialog open onOpenChange={onOpenChange} onAdded={onAdded} />
      <Probe />
    </MemoryRouter>,
  );
const tile = async (key: string) => {
  await screen.findAllByTestId("ctem-add-source-provider");
  return screen.getAllByTestId("ctem-add-source-provider").find((el) => el.getAttribute("data-provider") === key) as HTMLElement;
};
const openIntegrations = async () => {
  renderDialog();
  fireEvent.click(await tile("aikido"));
};
const box = (id: string) => screen.findByRole("checkbox", { name: `Aikido ${id}` });
const answer = (ids: string[], routes: () => Promise<unknown> = async () => ({ added: 1 })) =>
  post.mockImplementation(async (url: string) =>
    url === "/ctem-signals/added-sources" ? { added: ids.length, sources: ids.map((id) => ({ provider: "aikido", integration_id: id })) } : routes(),
  );
const routePosts = () => post.mock.calls.filter(([url]) => url === "/ctem-signals/routes").map(([, body]) => body);
const submit = async () => {
  fireEvent.click(screen.getByTestId("ctem-add-source-next"));
  fireEvent.click(await screen.findByTestId("ctem-add-source-submit"));
};

describe("the integration step", () => {
  it("ticks, disables, badges and links an added integration, lists it last and sends only the other one", async () => {
    sourcesAre([added("a1")]);
    answer(["a2"]);
    await openIntegrations();
    const first = await box("a1");
    expect(first).toBeDisabled();
    expect(first).toBeChecked();
    expect(first).toHaveAccessibleDescription("Already added");
    const link = screen.getByRole("link", { name: "Open the source Aikido a1" });
    expect(link).toHaveAttribute("href", "/ctem/signals/configuration/sources/aikido%3Aa1");
    expect(link).toHaveAccessibleDescription("Already added");
    expect(screen.getAllByRole("checkbox").map((el) => el.id)).toEqual(["ctem-add-source-integration-a2", "ctem-add-source-integration-a1"]);
    expect(screen.getByTestId("ctem-add-source-next")).toBeDisabled();
    fireEvent.click(await box("a2"));
    await submit();
    await waitFor(() => expect(routePosts()).toEqual([{ routes: [{ trigger_path: "path_a", source_key: "aikido:pass", integration_id: "a2" }] }]));
    expect(post).toHaveBeenCalledWith("/ctem-signals/added-sources", { sources: [{ provider: "aikido", integration_id: "a2" }] });
    expect(await screen.findByText("Source added")).toBeInTheDocument();
    expect(onAdded).toHaveBeenCalledWith([{ provider: "aikido", integration_id: "a2" }]);
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  it("says an added source is paused", async () => {
    sourcesAre([added("a1", { paused: true, state: "paused" })]);
    await openIntegrations();
    expect(await box("a1")).toHaveAccessibleDescription("Already added Paused");
  });

  it("makes connecting a new integration the main action when every one is added, with the way back", async () => {
    sourcesAre([added("a1"), added("a2")]);
    await openIntegrations();
    expect(await screen.findByText(/^Every .* integration is already added\./)).toBeInTheDocument();
    expect(screen.getByTestId("ctem-add-source-next")).toBeDisabled();
    expect(screen.getByTestId("ctem-add-source-connect").getAttribute("href")).toMatch(/^\/integrations\/new\?provider=aikido&return=/);
  });

  it("recognises an added source past the first page of 200", async () => {
    sourcesAre([...Array.from({ length: 250 }, (_, i) => added(`other-${i}`)), added("a2")]);
    await openIntegrations();
    expect(await box("a2")).toBeDisabled();
    expect(await box("a1")).toBeEnabled();
  });

  it("offers nothing while the added sources load", async () => {
    readAdded = () => new Promise(() => {});
    await openIntegrations();
    expect(await screen.findByTestId("ctem-add-source-loading")).toBeInTheDocument();
    expect(screen.queryByRole("checkbox")).toBeNull();
    expect(screen.getByTestId("ctem-add-source-next")).toBeDisabled();
  });

  it("offers nothing when the added sources cannot be read, and Retry reads them again", async () => {
    readAdded = async () => {
      throw new Error("down");
    };
    renderDialog();
    // The hook retries once before it answers an error.
    const error = await screen.findByTestId("ctem-add-source-added-error", {}, { timeout: 5000 });
    expect(await tile("xtm_one")).toBeDisabled();
    fireEvent.click(await tile("aikido"));
    expect(screen.queryByRole("checkbox")).toBeNull();
    expect(error).not.toBeInTheDocument();
    sourcesAre([added("a1")]);
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await box("a1")).toBeDisabled();
    expect(await box("a2")).toBeEnabled();
  });
});

describe("what the write answers", () => {
  it("claims no added source and writes no route when the server added none", async () => {
    answer([]);
    await openIntegrations();
    fireEvent.click(await box("a1"));
    await submit();
    expect(await screen.findByText("No source added")).toBeInTheDocument();
    expect(screen.getByText("1 source was already added: its paths were not changed.")).toBeInTheDocument();
    expect(screen.queryByText("Source added")).toBeNull();
    expect(routePosts()).toEqual([]);
    expect(onAdded).not.toHaveBeenCalled();
  });

  it("routes only the new one of two when someone else added the other meanwhile", async () => {
    answer(["a2"]);
    await openIntegrations();
    fireEvent.click(await box("a1"));
    fireEvent.click(await box("a2"));
    await submit();
    await waitFor(() => expect(routePosts()).toEqual([{ routes: [{ trigger_path: "path_a", source_key: "aikido:pass", integration_id: "a2" }] }]));
    expect(await screen.findByText("Source added")).toBeInTheDocument();
    expect(screen.getByText("1 source was already added: its paths were not changed.")).toBeInTheDocument();
  });

  it("says the source is added without its paths when the route write is refused", async () => {
    answer(["a1"], async () => {
      throw new Error("routes refused");
    });
    await openIntegrations();
    fireEvent.click(await box("a1"));
    await submit();
    expect(await screen.findByText("Source added")).toBeInTheDocument();
    // Whole text: the screen reader copy of the toast starts with "Notification" and must not match.
    expect(screen.getByText("The trigger paths were not set. Set them on the source page. routes refused")).toBeInTheDocument();
    expect(onAdded).not.toHaveBeenCalled();
  });
});

describe("the provider step", () => {
  it.each([
    [[] as string[], "Connected"],
    [["a1"], "1 of 2 added"],
    [["a1", "a2"], "All added"],
  ])("reads the added integrations %j as %s and stays clickable", async (ids, label) => {
    sourcesAre(ids.map((id) => added(id)));
    renderDialog();
    expect(await within(await tile("aikido")).findByText(label)).toBeInTheDocument();
    expect(await tile("aikido")).toBeEnabled();
  });

  it("never reads Connected for an integration that is not", async () => {
    held.integrations = [integration("a1", "error")];
    renderDialog();
    await waitFor(async () => expect(await tile("xtm_one")).toBeEnabled());
    expect(within(await tile("aikido")).queryByTestId("ctem-add-source-provider-badge")).toBeNull();
  });

  it("opens the source page of an added provider that takes no integration, never the paths step", async () => {
    sourcesAre([OWN]);
    renderDialog();
    await waitFor(async () => expect((await tile("xtm_one")).textContent).toContain("Already added"));
    fireEvent.click(await tile("xtm_one"));
    expect(screen.getByTestId("location").textContent).toBe("/ctem/signals/configuration/sources/xtm_one%3A");
    expect(screen.queryByTestId("ctem-add-source-paths")).toBeNull();
  });

  it("goes to the paths of a provider that takes no integration while it is not added", async () => {
    renderDialog();
    await waitFor(async () => expect(await tile("xtm_one")).toBeEnabled());
    fireEvent.click(await tile("xtm_one"));
    expect(await screen.findByTestId("ctem-add-source-paths")).toBeInTheDocument();
  });
});

describe("from a path page", () => {
  it("ticks that path and closes both dialogs once the source is added", async () => {
    answer(["a1"]);
    renderWithProviders(
      <MemoryRouter initialEntries={["/ctem/signals/configuration/paths/path_b"]}>
        <Routes>
          <Route path="/ctem/signals/configuration/paths/:pathId" element={<SignalPathPage />} />
        </Routes>
      </MemoryRouter>,
    );
    fireEvent.click((await screen.findAllByRole("button", { name: "Add integrations" }))[0]);
    fireEvent.click(await screen.findByTestId("ctem-path-add-new-source"));
    fireEvent.click(await tile("aikido"));
    fireEvent.click(await box("a1"));
    fireEvent.click(screen.getByTestId("ctem-add-source-next"));
    expect(await screen.findByRole("checkbox", { name: "path_b" })).toBeChecked();
    fireEvent.click(screen.getByTestId("ctem-add-source-submit"));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(routePosts()).toEqual([
      {
        routes: ["path_a", "path_b"].map((trigger_path) => ({ trigger_path, source_key: "aikido:pass", integration_id: "a1" })),
      },
    ]);
  });
});
