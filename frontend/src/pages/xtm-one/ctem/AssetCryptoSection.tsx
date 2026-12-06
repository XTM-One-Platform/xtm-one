// SPDX-License-Identifier: Apache-2.0

/**
 * "Cryptography" section of an inventory asset (#3976 slice 5): the cryptographic
 * components the discovery sources stored on the asset (Tenable, Wiz,
 * CrowdStrike, Cloudflare, an imported CBOM), each with whether a quantum
 * computer breaks it, the quantum-vulnerable first. Every value comes from the
 * asset read (`crypto`); nothing is recomputed here. Design:
 * dev-docs/ctem-attack-surface.md (cryptographic inventories).
 */
import { DataTable, type DataTableColumn } from "@/components/ui/data-table";
import { ToneBadge } from "@/components/ui/tone-badge";
import { TruncatedText } from "@/components/ui/truncated-text";
import type { AssetCrypto, AssetCryptoComponent } from "@/hooks/api/useOrganizationAssetsApi";
import { useFormatter } from "@/i18n";
import { AssetSection } from "./AssetOverview";
import { CRYPTO_KIND_LABEL, QUANTUM_VERDICT_LABEL, QUANTUM_VERDICT_TONE, VERDICT_ORDER, componentName } from "./asset-crypto";
import { sourceLabel } from "./inventory";
import { SourceLogo } from "./inventory-icons";

export function AssetCryptoSection({ crypto, isLoading }: { crypto: AssetCrypto | undefined; isLoading: boolean }) {
  const { t_i18n, intl } = useFormatter();
  const items = crypto?.items ?? [];
  const vulnerable = crypto?.counts.quantum_vulnerable_yes ?? 0;
  const date = (value: string | null) => (value ? intl.formatDate(value, { dateStyle: "medium" }) : "");

  const columns: DataTableColumn<AssetCryptoComponent>[] = [
    {
      key: "name",
      header: "Component",
      cell: (c) => (
        <div className="flex min-w-0 flex-col">
          <TruncatedText text={componentName(c)} className="max-w-[18rem] font-medium" />
          {c.certificate && <TruncatedText text={c.certificate} className="max-w-[18rem] content-caption text-default-secondary" />}
        </div>
      ),
      csv: (c) => componentName(c),
      sortValue: (c) => c.name.toLowerCase(),
    },
    {
      key: "kind",
      header: "Kind",
      cell: (c) => t_i18n(CRYPTO_KIND_LABEL[c.kind]),
      csv: (c) => c.kind,
      sortValue: (c) => c.kind,
    },
    {
      key: "quantum",
      header: "Quantum",
      cell: (c) => (
        <ToneBadge tone={QUANTUM_VERDICT_TONE[c.quantum_vulnerable]} className="whitespace-nowrap">
          {t_i18n(QUANTUM_VERDICT_LABEL[c.quantum_vulnerable])}
        </ToneBadge>
      ),
      csv: (c) => c.quantum_vulnerable,
      sortValue: (c) => VERDICT_ORDER.indexOf(c.quantum_vulnerable),
    },
    {
      key: "location",
      header: "Location",
      cell: (c) => <TruncatedText text={c.location ?? ""} className="max-w-[12rem] font-mono" />,
      csv: (c) => c.location,
      sortValue: (c) => (c.location ?? "").toLowerCase(),
      hideable: true,
      hideBelow: "4xl",
    },
    {
      key: "source",
      header: "Source",
      cell: (c) => (
        <span className="inline-flex items-center gap-1.5" title={sourceLabel(t_i18n, c.source)}>
          <SourceLogo source={c.source} />
          <TruncatedText text={sourceLabel(t_i18n, c.source)} className="max-w-[10rem]" />
        </span>
      ),
      csv: (c) => c.source,
      sortValue: (c) => c.source,
      hideable: true,
    },
    {
      key: "read_at",
      header: "Last seen",
      cell: (c) => date(c.read_at),
      csv: (c) => c.read_at,
      sortValue: (c) => c.read_at ?? "",
      hideable: true,
      hideBelow: "4xl",
    },
  ];

  return (
    <AssetSection
      id="asset-crypto"
      title={t_i18n("Cryptography")}
      count={crypto?.total}
      empty={!isLoading && items.length === 0}
      emptyLabel={t_i18n("No cryptographic component known on this asset yet.")}
    >
      {vulnerable > 0 && (
        <p className="pb-3 content-compact text-default-secondary" data-testid="ctem-asset-crypto-vulnerable">
          {t_i18n("{count, plural, one {# component a quantum computer would break} other {# components a quantum computer would break}}", {
            count: vulnerable,
          })}
        </p>
      )}
      <DataTable<AssetCryptoComponent>
        rows={items}
        columns={columns}
        rowKey={(c) => `${c.source}|${c.kind}|${c.name}|${c.key_size ?? ""}|${c.location ?? ""}|${c.certificate ?? ""}`}
        searchFields={(c) => [c.name, c.certificate ?? null, c.location ?? null, sourceLabel(t_i18n, c.source)]}
        defaultPageSize={25}
        noFilters="One asset's cryptographic components, served whole up to their cap."
        exportName="ctem-asset-crypto"
        isLoading={isLoading && !crypto}
        emptyLabel={t_i18n("No cryptographic component known on this asset yet.")}
        rowTestId="ctem-asset-crypto-row"
      />
    </AssetSection>
  );
}
