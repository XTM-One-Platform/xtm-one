// SPDX-License-Identifier: Apache-2.0

/**
 * "Cryptographic components" on a post-quantum case page (#3976 slice 5b): the
 * components the discovery sources (Tenable, Wiz, CrowdStrike, Cloudflare, an
 * imported CBOM) stored on the case's assets, each with its asset, whether a
 * quantum computer breaks it, its key size and its source, the
 * quantum-vulnerable first. Every value comes from the case read (`crypto`),
 * matched on the assets the viewer sees; nothing is recomputed here. Nothing
 * renders on another kind of case or when no component is stored.
 */
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { DataTable, type DataTableColumn } from "@/components/ui/data-table";
import { ToneBadge } from "@/components/ui/tone-badge";
import { TruncatedText } from "@/components/ui/truncated-text";
import type { AssetCrypto, AssetCryptoComponent } from "@/hooks/api/useOrganizationAssetsApi";
import { useFormatter } from "@/i18n";
import { CRYPTO_KIND_LABEL, QUANTUM_VERDICT_LABEL, QUANTUM_VERDICT_TONE, VERDICT_ORDER, componentName } from "./asset-crypto";
import { CASE_SECTION_ICON, CaseCardTitleText } from "./case-icons";
import { sourceLabel } from "./inventory";
import { SourceLogo } from "./inventory-icons";

export function CaseCryptoComponents({ crypto }: { crypto: AssetCrypto | null | undefined }) {
  const { t_i18n } = useFormatter();
  if (!crypto || crypto.items.length === 0) return null;
  const vulnerable = crypto.counts.quantum_vulnerable_yes ?? 0;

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
      key: "asset",
      header: "Asset",
      cell: (c) => <TruncatedText text={c.asset} className="max-w-[14rem]" />,
      csv: (c) => c.asset,
      sortValue: (c) => c.asset.toLowerCase(),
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
      key: "kind",
      header: "Kind",
      cell: (c) => t_i18n(CRYPTO_KIND_LABEL[c.kind]),
      csv: (c) => c.kind,
      sortValue: (c) => c.kind,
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
      // The last column takes the free width; the others stay on one line beside it (#2750, #4188).
      fill: true,
    },
  ];

  return (
    <Card data-testid="ctem-case-crypto" className="flex flex-col">
      <CardHeader>
        <CardTitle>
          <CaseCardTitleText icon={CASE_SECTION_ICON.crypto}>{t_i18n("Cryptographic components")}</CaseCardTitleText>
        </CardTitle>
      </CardHeader>
      <CardContent className="flex flex-1 flex-col gap-3 content-base">
        <p className="text-default-secondary" data-testid="ctem-case-crypto-summary">
          {vulnerable > 0
            ? t_i18n("{count, plural, one {# component a quantum computer would break} other {# components a quantum computer would break}}", { count: vulnerable })
            : t_i18n("No component on these assets is known to be quantum-vulnerable.")}
        </p>
        <DataTable<AssetCryptoComponent>
          fill
          framed={false}
          rows={crypto.items}
          columns={columns}
          rowKey={(c) => `${c.asset}|${c.source}|${c.kind}|${c.name}|${c.key_size ?? ""}|${c.location ?? ""}|${c.certificate ?? ""}`}
          searchFields={(c) => [c.name, c.asset, c.certificate ?? null, sourceLabel(t_i18n, c.source)]}
          noFilters="The case's cryptographic components, served whole up to their cap."
          defaultPageSize={10}
          exportName="ctem-case-crypto"
          urlKey="cr_"
          totalAll={crypto.total}
          emptyLabel={t_i18n("No cryptographic component on these assets.")}
          rowTestId="ctem-case-crypto-row"
        />
      </CardContent>
    </Card>
  );
}
