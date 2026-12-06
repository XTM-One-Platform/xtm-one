// Add software on an asset page (#4025): a hand-typed software is picked (or typed new) and attached at a version,
// `unknown` when empty; a new software is created first, then attached; a missing product marks the field invalid.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor } from "@testing-library/react";

import { Dialog } from "@/components/ui/dialog";
import { api } from "@/lib/api";
import { renderWithProviders } from "@/testing/providers";
import { AssetSoftwareDialog } from "./AssetSoftwareDialog";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn(), delete: vi.fn() },
}));

const get = vi.mocked(api.get);
const post = vi.mocked(api.post);

const KIBANA = { id: "sw-1", name: "Elastic Kibana", vendor: "elastic", product: "kibana", origin: "manual" };

function renderDialog(onClose = vi.fn()) {
  renderWithProviders(
    <Dialog open onOpenChange={() => undefined}>
      <AssetSoftwareDialog assetId="asset-1" assetName="web-01" onClose={onClose} />
    </Dialog>,
  );
  return onClose;
}

async function pick(label: string) {
  fireEvent.click(screen.getByRole("combobox", { name: /^Software/ }));
  fireEvent.click(await screen.findByRole("option", { name: new RegExp(label) }));
}

describe("AssetSoftwareDialog", () => {
  beforeEach(() => {
    get.mockReset().mockResolvedValue({ items: [KIBANA], total: 1, offset: 0, limit: 20 });
    post.mockReset();
  });

  it("offers only the software entered by hand", async () => {
    renderDialog();
    await waitFor(() => expect(get).toHaveBeenCalled());
    expect(String(get.mock.calls[0][0])).toContain("origin=manual");
  });

  it("attaches a picked software at the version typed", async () => {
    post.mockResolvedValue({ software_id: "sw-1", version: "8.15.0", added: true });
    const onClose = renderDialog();
    await waitFor(() => expect(get).toHaveBeenCalled());
    await pick("Elastic Kibana");
    fireEvent.change(screen.getByRole("textbox", { name: "Version" }), { target: { value: " 8.15.0 " } });
    fireEvent.click(screen.getByTestId("ctem-asset-software-save"));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(post).toHaveBeenCalledWith("/organization-context/software/sw-1/installations", { asset_id: "asset-1", version: "8.15.0" });
  });

  it("types a new software first, then attaches it with an unknown version", async () => {
    post.mockResolvedValueOnce({ id: "sw-new" }).mockResolvedValueOnce({ software_id: "sw-new", version: "unknown", added: true });
    const onClose = renderDialog();
    await pick("New software");
    fireEvent.change(screen.getByRole("textbox", { name: "Vendor" }), { target: { value: "Acme" } });
    fireEvent.change(screen.getByRole("textbox", { name: /Product/ }), { target: { value: "Gateway" } });
    fireEvent.click(screen.getByTestId("ctem-asset-software-save"));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(post.mock.calls).toEqual([
      ["/organization-context/software", { vendor: "Acme", product: "Gateway" }],
      ["/organization-context/software/sw-new/installations", { asset_id: "asset-1", version: "" }],
    ]);
  });

  it("marks the product invalid and writes nothing when a new software has no product", async () => {
    renderDialog();
    await pick("New software");
    fireEvent.click(screen.getByTestId("ctem-asset-software-save"));
    expect(screen.getByRole("textbox", { name: /Product/ }).getAttribute("aria-invalid")).toBe("true");
    expect(post).not.toHaveBeenCalled();
  });

  it("marks the picker invalid inline and writes nothing when no software is picked (UX round 1 B3, #4050)", async () => {
    renderDialog();
    await waitFor(() => expect(get).toHaveBeenCalled());
    fireEvent.click(screen.getByTestId("ctem-asset-software-save"));
    expect(screen.getByRole("combobox", { name: /^Software/ }).getAttribute("aria-invalid")).toBe("true");
    expect(screen.getByText("Pick a software, or type a new one.")).toBeInTheDocument();
    expect(post).not.toHaveBeenCalled();
  });

  it("attaches the software a failed first try created on retry, without creating it again (#4058)", async () => {
    post
      .mockResolvedValueOnce({ id: "sw-new" })
      .mockRejectedValueOnce(new Error("Asset not found"))
      .mockResolvedValueOnce({ software_id: "sw-new", version: "1.0", added: true });
    const onClose = renderDialog();
    await pick("New software");
    fireEvent.change(screen.getByRole("textbox", { name: "Vendor" }), { target: { value: "Acme" } });
    fireEvent.change(screen.getByRole("textbox", { name: /Product/ }), { target: { value: "Gateway" } });
    fireEvent.change(screen.getByRole("textbox", { name: "Version" }), { target: { value: "1.0" } });
    fireEvent.click(screen.getByTestId("ctem-asset-software-save"));
    expect(await screen.findByRole("alert")).toHaveTextContent("Asset not found");
    expect(onClose).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId("ctem-asset-software-save"));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(post.mock.calls).toEqual([
      ["/organization-context/software", { vendor: "Acme", product: "Gateway" }],
      ["/organization-context/software/sw-new/installations", { asset_id: "asset-1", version: "1.0" }],
      ["/organization-context/software/sw-new/installations", { asset_id: "asset-1", version: "1.0" }],
    ]);
  });

  it("creates a new software again when the names change after a failed attach", async () => {
    post
      .mockResolvedValueOnce({ id: "sw-new" })
      .mockRejectedValueOnce(new Error("Asset not found"))
      .mockResolvedValueOnce({ id: "sw-other" })
      .mockResolvedValueOnce({ software_id: "sw-other", version: "unknown", added: true });
    const onClose = renderDialog();
    await pick("New software");
    fireEvent.change(screen.getByRole("textbox", { name: /Product/ }), { target: { value: "Gateway" } });
    fireEvent.click(screen.getByTestId("ctem-asset-software-save"));
    expect(await screen.findByRole("alert")).toHaveTextContent("Asset not found");
    fireEvent.change(screen.getByRole("textbox", { name: /Product/ }), { target: { value: "Proxy" } });
    fireEvent.click(screen.getByTestId("ctem-asset-software-save"));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(post.mock.calls[2]).toEqual(["/organization-context/software", { vendor: "", product: "Proxy" }]);
  });

  it("keeps the dialog open with the server's refusal", async () => {
    post.mockRejectedValue(new Error("A synced software is attached by its sources"));
    const onClose = renderDialog();
    await waitFor(() => expect(get).toHaveBeenCalled());
    await pick("Elastic Kibana");
    fireEvent.click(screen.getByTestId("ctem-asset-software-save"));
    expect(await screen.findByRole("alert")).toHaveTextContent("A synced software is attached by its sources");
    expect(onClose).not.toHaveBeenCalled();
  });
});
