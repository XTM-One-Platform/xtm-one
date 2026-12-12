// SPDX-License-Identifier: Apache-2.0

/**
 * One asset group of CTEM > Inventory `/ctem/inventory/asset-groups/:id` (#1556): what the group is (its fields,
 * its source and when its source last answered its members), then its member assets as the asset table, read from
 * the server one page at a time (`GET /assets?group=<id>`), each row opening its asset. The members its source named
 * that the inventory does not hold yet are counted, never dropped silently.
 */
import { useState } from "react";
import { useNavigate, useParams } from "react-router-dom";
import { Icon } from "@filigran/design-system";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { DataTable, type DataTableColumn } from "@/components/ui/data-table";
import { EntityPageHeader } from "@/components/ui/entity-page-header";
import { NotFoundState } from "@/components/ui/not-found-state";
import { TruncatedText } from "@/components/ui/truncated-text";
import { useAssetGroup, useCanonicalAssets, useDeleteAssetGroups, type CanonicalAssetSummary } from "@/hooks/api/useOrganizationAssetsApi";
import { useToast } from "@/components/ui/toast";
import { useAuth } from "@/hooks/useAuth";
import { useFormatter } from "@/i18n";
import { AssetSection, Fact } from "./ctem/AssetOverview";
import { ScopedFindingsSection, ScopedOpenCasesSection } from "./ctem/AssetScopeSections";
import { AssetGroupOwnerFact } from "./ctem/AssetGroupOwnerFact";
import { InventoryDeleteAction } from "./ctem/InventoryDeleteAction";
import { InventoryEntryDialog, type EntryDialogMode } from "./ctem/InventoryEntryDialog";
import { isSyncedRow } from "./ctem/inventory-entries";
import { INVENTORY_PATH, assetCategory, assetCategoryLabel, assetFieldLabel, criticalityShortLabel, sourceLabel } from "./ctem/inventory";
import { CategoryMark, SourceLogo } from "./ctem/inventory-icons";

/** The member table opens at 25 rows, the platform's page size; the picker changes it. */
const MEMBERS_PAGE_SIZE = 25;
const GROUPS_TAB = `${INVENTORY_PATH}/asset-groups`;

/** The exposure of a group, as the Asset groups tab words it. @i18n-keys */
const EXPOSURE_LABELS = { yes: "Internet-facing", no: "Not internet-facing", unknown: "Exposure unknown" } as const;

/* The library glyph handed to NotFoundState (no direct lucide-react import, src/no-direct-lucide-import.test.ts). */
const GroupGlyph = ({ className }: { className?: string }) => <Icon name="custom/asset-groups" size={16} className={className} />;

export default function CtemAssetGroupDetail() {
  const { t_i18n, intl } = useFormatter();
  const { isAdmin } = useAuth();
  const { id } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const group = useAssetGroup(id);
  // Page, page size and search all reach the API: the members are paged and searched on the server.
  const [members, setMembers] = useState({ index: 0, size: MEMBERS_PAGE_SIZE, search: "" });
  const page = useCanonicalAssets({
    q: members.search,
    offset: members.index * members.size,
    limit: members.size,
    filters: { group: id ? [id] : [] },
  });
  const [dialog, setDialog] = useState<EntryDialogMode | null>(null);
  const data = group.data;
  const { toast } = useToast();
  // Delete (#1729): a group entered by hand only; a synced group comes back with its sync.
  const remove = useDeleteAssetGroups();
  const onDelete = () => {
    if (!data) return;
    remove.mutate([data.id], {
      onSuccess: (out) => {
        if (out.refused.length > 0) {
          toast({ title: t_i18n("Nothing was deleted"), description: out.refused.map((r) => r.reason).join("\n"), variant: "error" });
          return;
        }
        toast({ title: t_i18n("Asset group deleted"), variant: "success" });
        navigate(GROUPS_TAB);
      },
      onError: (error) => toast({ title: t_i18n("Nothing was deleted"), description: error.message, variant: "error" }),
    });
  };

  if (group.isError && !data) {
    return (
      <NotFoundState
        icon={GroupGlyph}
        title="Asset group not found"
        description="This asset group does not exist any more: its source may have removed it, or it was deleted."
        actionLabel="Back to Inventory"
        onAction={() => navigate(GROUPS_TAB)}
        backTo={GROUPS_TAB}
        backLabel="Back to Inventory"
      />
    );
  }

  const unresolved = data?.unresolved_members ?? 0;
  const facts = data
    ? [
        <Fact key="source" mark={<SourceLogo source={data.source || "manual"} />} label={t_i18n("Source")} values={[sourceLabel(t_i18n, data.source || "manual")]} />,
        ...(data.members_synced_at
          ? [
              <Fact
                key="synced"
                icon="clock"
                label={t_i18n("Members last synced")}
                values={[intl.formatDate(data.members_synced_at, { dateStyle: "medium", timeStyle: "short" })]}
              />,
            ]
          : []),
        ...(data.environment ? [<Fact key="environment" icon="layers" label={t_i18n("Environment")} values={[assetFieldLabel(t_i18n, "environment", data.environment)]} />] : []),
        <Fact key="exposure" icon="earth" label={t_i18n("Exposure")} values={[t_i18n((EXPOSURE_LABELS as Record<string, string>)[data.internet_facing] ?? data.internet_facing)]} />,
        <AssetGroupOwnerFact key="owner" groupId={data.id} />,
        ...(data.products.length ? [<Fact key="tech" icon="layers" label={t_i18n("Software")} values={[data.products.join(", ")]} />] : []),
      ]
    : [];

  const columns: DataTableColumn<CanonicalAssetSummary>[] = [
    {
      key: "name",
      header: "Asset",
      cell: (a) => <TruncatedText text={a.name} className="max-w-[16rem] font-medium" />,
      csv: (a) => a.name,
      // The store answers by name: the one server sort.
      sortValue: (a) => a.name.toLowerCase(),
    },
    {
      key: "category",
      header: "Category",
      cell: (a) => (
        <span className="inline-flex min-w-0 items-center gap-1.5">
          <CategoryMark category={a.category} subcategory={a.subcategory} />
          <TruncatedText text={assetCategoryLabel(t_i18n, a)} className="max-w-[16rem]" />
        </span>
      ),
      csv: (a) => assetCategory(a),
      hideable: true,
    },
    {
      key: "criticality",
      header: "Criticality",
      cell: (a) => <span className="whitespace-nowrap">{criticalityShortLabel(t_i18n, a.criticality)}</span>,
      csv: (a) => a.criticality,
      hideable: true,
    },
    {
      key: "exposure",
      header: "Internet facing",
      cell: (a) => assetFieldLabel(t_i18n, "internet_facing", a.internet_facing),
      csv: (a) => a.internet_facing,
      hideable: true,
      hideBelow: "4xl",
    },
    {
      key: "sources",
      header: "Sources",
      cell: (a) => (
        <span className="inline-flex min-w-0 items-center gap-1.5">
          {a.sources.map((source) => (
            <SourceLogo key={source} source={source} />
          ))}
          <TruncatedText text={a.sources.map((source) => sourceLabel(t_i18n, source)).join(", ")} className="max-w-[10rem]" />
        </span>
      ),
      csv: (a) => a.sources.join(" "),
      hideable: true,
    },
  ];

  return (
    <div className="space-y-4">
      <EntityPageHeader
        backTo={GROUPS_TAB}
        backLabel="Back to Inventory"
        icon={<Icon name="custom/asset-groups" size={20} aria-hidden />}
        title={data?.name ?? ""}
        hint={data?.description || undefined}
        hintLabel={t_i18n("About this asset group")}
        actions={
          isAdmin && data ? (
            <>
              <Button variant="secondary" size="sm" onClick={() => setDialog({ kind: "update", id: data.id })} data-testid="ctem-asset-group-update">
                {t_i18n("Update")}
              </Button>
              {!isSyncedRow(data) && (
                <InventoryDeleteAction
                  name={data.name}
                  title={t_i18n("Delete the asset group \"{name}\"?", { name: data.name })}
                  description={t_i18n("This asset group was entered by hand: it is deleted and its assets stay in the inventory without it.")}
                  pending={remove.isPending}
                  onConfirm={onDelete}
                  testId="ctem-asset-group-delete"
                />
              )}
            </>
          ) : undefined
        }
      />
      <InventoryEntryDialog section="asset_groups" mode={dialog} onOpenChange={(o) => !o && setDialog(null)} />

      {data && (
        <Card className="p-4" data-testid="ctem-asset-group-overview">
          <div className="grid grid-cols-1 gap-x-6 gap-y-4 md:grid-cols-2 xl:grid-cols-4">{facts}</div>
        </Card>
      )}

      {/* #5204: the open cases and the findings on the group's assets come before the list of its assets. */}
      {id && <ScopedOpenCasesSection scope={{ assetGroup: id }} emptyLabel={t_i18n("No open case on the assets of this group.")} />}
      <ScopedFindingsSection scope="asset-groups" id={id} emptyLabel={t_i18n("No finding on the assets of this group.")} />

      <AssetSection
        id="asset-group-members"
        title={t_i18n("Assets")}
        count={data?.member_count}
        actions={
          unresolved > 0 ? (
            <span className="content-caption text-default-secondary" data-testid="ctem-asset-group-unresolved">
              {t_i18n(
                "{count, plural, one {# more member its source names is not in the inventory yet} other {# more members its source names are not in the inventory yet}}",
                { count: unresolved },
              )}
            </span>
          ) : undefined
        }
        empty={!group.isLoading && !page.isLoading && (data?.member_count ?? 0) === 0}
        emptyLabel={t_i18n("No asset of the inventory is in this group yet.")}
      >
        <DataTable<CanonicalAssetSummary>
          rows={page.data?.items ?? []}
          columns={columns}
          rowKey={(a) => a.id}
          rowHref={(a) => `${INVENTORY_PATH}/assets/${a.id}`}
          server={{ total: page.data?.total ?? 0 }}
          onStateChange={(state) => setMembers({ index: state.page, size: state.pageSize, search: state.search })}
          defaultPageSize={MEMBERS_PAGE_SIZE}
          searchPlaceholder={t_i18n("Search assets by name")}
          noFilters="One group's assets, searched and paged on the server; the Assets list filters by group."
          exportName="ctem-asset-group-assets"
          isLoading={page.isLoading && !page.data}
          isError={page.isError}
          onRetry={() => void page.refetch()}
          emptyLabel={t_i18n("No asset of the inventory is in this group yet.")}
          noResultsLabel={t_i18n("No asset matches this search")}
          rowTestId="ctem-asset-group-member-row"
        />
      </AssetSection>
    </div>
  );
}
