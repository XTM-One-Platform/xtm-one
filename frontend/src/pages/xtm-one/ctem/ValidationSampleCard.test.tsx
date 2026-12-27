// SPDX-License-Identifier: Apache-2.0

import { fireEvent, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { renderWithProviders } from "@/testing/providers";
import type { AssetGroupRecord } from "@/hooks/api/useInventoryApi";
import { ValidationSampleCard } from "./ValidationSampleCard";
import { openaevGroups, samplesOf, validationProgress, validationScopeLine } from "./validation-sample";

const state = vi.hoisted(() => ({ samples: [] as unknown[], imported: [] as unknown[], refetch: vi.fn(), importResult: { plan: { counts: { new: 1 }, error: null as string | null, error_reason: null as string | null }, applied: true } }));
const toasts = vi.hoisted(() => ({ calls: [] as { title: string; description?: string; variant?: string }[] }));
vi.mock("@/components/ui/toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/components/ui/toast")>()),
  useToast: () => ({ toast: (t: { title: string; description?: string; variant?: string }) => toasts.calls.push(t) }),
}));
vi.mock("@/hooks/useAuth", () => ({ useAuth: () => ({ isAdmin: true }) }));
vi.mock("@/hooks/useModuleBaseUrls", () => ({ useModuleBaseUrls: () => ({ openaev: "https://aev.example" }) }));
vi.mock("@/hooks/api/useOrganizationContextApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useOrganizationContextApi")>()),
  useOrganizationContext: () => ({ data: { version: 3, profile: { name: "Acme", primary_assets: [], validation_sample_groups: state.samples } } }),
  usePatchOrganizationContext: () => ({ isPending: false, mutate: () => undefined }),
  useRefreshOpenAevAssetGroups: () => ({
    isPending: false,
    refresh: (options: { onSuccess?: (result: unknown) => unknown }) => {
      state.imported.push("openaev-asset-groups");
      void options.onSuccess?.(state.importResult);
    },
  }),
}));
const group = (over: Partial<AssetGroupRecord>): AssetGroupRecord =>
  ({ id: "row", row_version: 1, name: "Windows sample", description: "", environment: "", internet_facing: "", owner: "", tags: [], products: [], source: "openaev", external_id: "g-1", member_count: 1, ...over }) as AssetGroupRecord;
vi.mock("@/hooks/api/useInventoryApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useInventoryApi")>()),
  useAssetGroups: () => ({ isSuccess: true, refetch: state.refetch, data: { items: [group({}), group({ id: "r2", source: "manual", external_id: "", name: "By hand" })] } }),
}));

const t = (key: string, values?: Record<string, string | number>) => {
  // The en catalog's plural, enough to read the count back.
  const count = Number(values?.count ?? 0);
  const assets = count === 0 ? "no asset" : count === 1 ? "1 asset" : `${count} assets`;
  const verb = /\{(Validated|Runs|Planned) on/.exec(key)?.[1];
  if (verb) return `${verb} on ${assets}${values?.where ? ` (${values.where})` : ""}`;
  return key.replace("{label}", String(values?.label ?? "")).replace("{groups}", String(values?.groups ?? ""));
};

describe("validation sample groups (#3023)", () => {
  it("offers the OpenAEV groups of the inventory only", () => {
    const groups = openaevGroups([group({}), group({ source: "manual", external_id: "" })]);
    expect([...groups.keys()]).toEqual(["g-1"]);
  });

  it("saves one entry per platform set, with the group's name, and none for the 3-asset default", () => {
    const groups = openaevGroups([group({})]);
    expect(samplesOf({ Windows: "g-1", Linux: "none" }, groups, [])).toEqual([{ platform: "Windows", asset_group_id: "g-1", name: "Windows sample" }]);
    expect(samplesOf({}, groups, [])).toEqual([]);
  });

  it("keeps the saved name of a group absent from the inventory, the inventory name first (#3037)", () => {
    const groups = openaevGroups([group({})]);
    const saved = [
      { platform: "Windows" as const, asset_group_id: "g-1", name: "Old Windows name" },
      { platform: "Linux" as const, asset_group_id: "g-2", name: "Linux sample" },
    ];
    expect(samplesOf({ Windows: "g-1", Linux: "g-2", MacOS: "g-3" }, groups, saved)).toEqual([
      { platform: "Windows", asset_group_id: "g-1", name: "Windows sample" },
      { platform: "Linux", asset_group_id: "g-2", name: "Linux sample" },
      { platform: "MacOS", asset_group_id: "g-3", name: "" },
    ]);
  });

  it("shows the group with its member count and a link to OpenAEV, the 3-asset default elsewhere", () => {
    state.samples = [{ platform: "Windows", asset_group_id: "g-1", name: "Windows sample" }];
    renderWithProviders(<ValidationSampleCard />);
    const rows = screen.getByTestId("ctem-cases-configuration.validation-sample.rows");
    expect(rows.textContent).toContain("Windows sample");
    expect(rows.textContent).toContain("1 asset");
    expect(screen.getByRole("link", { name: "Open Windows sample in OpenAEV" }).getAttribute("href")).toBe("https://aev.example/admin/asset_groups/g-1");
    expect(rows.textContent).toContain("None: the agent samples 3 assets");
    expect(rows.textContent).toContain("Generic");
    expect(rows.textContent).toContain("macOS");
  });

  it("imports the OpenAEV asset groups on demand while editing, then reads the groups again (#3051)", async () => {
    state.samples = [];
    state.imported = [];
    renderWithProviders(<ValidationSampleCard />);
    expect(screen.queryByTestId("ctem-cases-configuration.validation-sample.refresh")).toBeNull();
    fireEvent.click(screen.getByTestId("ctem-cases-configuration.validation-sample.edit"));
    fireEvent.click(screen.getByRole("button", { name: "Refresh from OpenAEV" }));
    expect(state.imported).toEqual(["openaev-asset-groups"]);
    await waitFor(() => expect(state.refetch).toHaveBeenCalled());
    await waitFor(() => expect(toasts.calls[toasts.calls.length - 1]?.variant).toBe("success"));
  });

  it("reports a refresh OpenAEV could not read as an error, the groups not read again (#3051)", async () => {
    state.samples = [];
    state.refetch.mockClear();
    toasts.calls = [];
    state.importResult = { plan: { counts: { new: 0 }, error: "forbidden", error_reason: "Grant the asset group read permission" }, applied: false };
    renderWithProviders(<ValidationSampleCard />);
    fireEvent.click(screen.getByTestId("ctem-cases-configuration.validation-sample.edit"));
    fireEvent.click(screen.getByRole("button", { name: "Refresh from OpenAEV" }));
    await waitFor(() => expect(toasts.calls).toEqual([{ title: "OpenAEV asset groups were not refreshed", description: "Grant the asset group read permission", variant: "error" }]));
    expect(state.refetch).not.toHaveBeenCalled();
    state.importResult = { plan: { counts: { new: 1 }, error: null, error_reason: null }, applied: true };
  });

  it("reads where a validation ran, with its count", () => {
    expect(validationScopeLine({ asset_count: 1, scope: "sample", scope_label: "Windows sample" }, t)).toBe("Validated on 1 asset (sample: Windows sample)");
    expect(validationScopeLine({ asset_count: 84, scope: "default", scope_label: "All Windows x86_64" }, t)).toBe("Validated on 84 assets (All Windows x86_64)");
    expect(validationScopeLine({ asset_count: 4, scope: "case_assets" }, t)).toBe("Validated on 4 assets (case assets)");
    expect(validationScopeLine({ asset_count: 2, scope: "custom", scope_label: "web-01, web-02" }, t)).toBe("Validated on 2 assets (assets named: web-01, web-02)");
    expect(validationScopeLine({ scope: "sample" }, t)).toBeNull();
  });

  it("never reads as validated before there is a result (#6849)", () => {
    const v = { asset_count: 1, scope: "custom", scope_label: "web-01" };
    const line = (entry: Parameters<typeof validationProgress>[0]) => validationScopeLine(v, t, validationProgress(entry));
    expect(line({ result: "pending", run: { state: "running" } })).toBe("Runs on 1 asset (assets named: web-01)");
    expect(line({ result: "pending" })).toBe("Runs on 1 asset (assets named: web-01)");
    expect(line({ result: "pending", run: { state: "unknown" } })).toBe("Planned on 1 asset (assets named: web-01)");
    expect(line({ result: "pending", run: { state: "launching" } })).toBe("Planned on 1 asset (assets named: web-01)");
    expect(line({ result: "passed", run: { state: "unknown" } })).toBe("Validated on 1 asset (assets named: web-01)");
    expect(validationScopeLine({ asset_count: 2 }, t, "running")).toBe("Runs on 2 assets");
    expect(validationScopeLine({ asset_count: 2 }, t, "unconfirmed")).toBe("Planned on 2 assets");
  });

  it("never repeats the scope word a label already opens with (#4805)", () => {
    expect(validationScopeLine({ asset_count: 3, scope: "case_assets", scope_label: "Case assets: 3 laptops" }, t)).toBe("Validated on 3 assets (3 laptops)");
    expect(validationScopeLine({ asset_count: 1, scope: "sample", scope_label: "Sample: lab-01" }, t)).toBe("Validated on 1 asset (lab-01)");
  });

  it("names the groups of a validation recorded before the scope fields (#3050)", () => {
    expect(validationScopeLine({ run_order: ["Windows workstations", " Linux servers "] }, t)).toBe("Scope not recorded (groups: Windows workstations, Linux servers)");
    expect(validationScopeLine({ run_order: [""] }, t)).toBeNull();
    expect(validationScopeLine({ run_order: [] }, t)).toBeNull();
  });
});
