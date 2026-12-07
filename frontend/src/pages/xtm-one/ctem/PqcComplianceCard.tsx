// SPDX-License-Identifier: Apache-2.0

/**
 * Post-quantum compliance card of the Governance & Risk page (#3975): each
 * dated requirement (NIST SP 800-52r2, the Chrome ECDSA P-256 authority
 * deadline, NIST IR 8547, NSA CNSA 2.0) with its deadline, its status read by
 * the backend, the open endpoints it covers and the readiness cases that carry
 * them, plus the evidence export for an audit.
 *
 * Every figure comes from GET /ctem-cases/pqc-compliance; nothing is
 * recomputed here. Design: dev-docs/ctem-attack-surface.md (post-quantum
 * compliance).
 */
import { Icon } from "@filigran/design-system";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { useToast } from "@/components/ui/toast";
import { DataTable, type DataTableColumn } from "@/components/ui/data-table";
import { TruncatedText } from "@/components/ui/truncated-text";
import { type PqcComplianceRequirement, useCtemPqcCompliance, useExportPqcComplianceEvidence } from "@/hooks/api/useCtemCasesApi";
import { useFormatter } from "@/i18n";
import { downloadErrorDescription } from "@/lib/download-error";
import { formatCount } from "@/lib/number-format";
import { HeroCard, NotConfiguredFrame } from "./stage-heroes";
import { PQC_STATUS_LABELS, PQC_STATUS_ORDER, PQC_STATUS_VARIANTS, pqcDeadlineLine, pqcNothingRead, pqcOpenCases } from "./pqc-compliance";

export function PqcComplianceCard() {
  const { t_i18n, intl } = useFormatter();
  const { toast } = useToast();
  const { data, isError } = useCtemPqcCompliance();
  const exporter = useExportPqcComplianceEvidence();
  const requirements = data?.requirements ?? [];
  const nothingRead = pqcNothingRead(requirements);

  // Fixed layout, two-line rows (UX round 1 of #3981, B1): Requirement takes the free
  // width, every other column has its own, and each line is cut with an ellipsis and the
  // shared tooltip instead of wrapping to a third line.
  const columns: DataTableColumn<PqcComplianceRequirement>[] = [
    {
      key: "requirement",
      header: "Requirement",
      cell: (r) => (
        <div className="flex min-w-0 flex-col" data-testid={`ctem-pqc-requirement-${r.key}`}>
          <TruncatedText text={r.title} className="font-medium" />
          <TruncatedText text={r.authority} className="content-caption text-default-secondary" />
        </div>
      ),
      sortValue: (r) => r.title.toLowerCase(),
      csv: (r) => `${r.authority}: ${r.title}`,
    },
    {
      key: "reference",
      header: "Reference",
      cell: (r) => r.reference,
      csv: (r) => r.reference,
      exportOnly: true,
    },
    {
      key: "deadline",
      header: "Deadline",
      cell: (r) => (
        <div className="flex min-w-0 flex-col" data-testid={`ctem-pqc-deadline-${r.key}`}>
          <TruncatedText text={intl.formatDate(r.deadline, { dateStyle: "medium", timeZone: "UTC" })} className="tabular-nums" />
          {r.status !== "ready" && r.status !== "no_data" && (
            <TruncatedText text={pqcDeadlineLine(r.days_left, t_i18n)} className="content-caption text-default-secondary" />
          )}
        </div>
      ),
      sortValue: (r) => r.deadline,
      csv: (r) => r.deadline,
      hideable: true,
      width: 168,
    },
    {
      key: "status",
      header: "Status",
      cell: (r) => (
        <div className="flex min-w-0 flex-col items-start">
          <Badge variant={PQC_STATUS_VARIANTS[r.status]} className="whitespace-nowrap" data-testid={`ctem-pqc-status-${r.key}`}>
            {t_i18n(PQC_STATUS_LABELS[r.status])}
          </Badge>
          {r.partial && (
            <TruncatedText text={t_i18n("Partial: read again on the next pass")} className="max-w-full content-caption text-default-secondary" />
          )}
        </div>
      ),
      sortValue: (r) => PQC_STATUS_ORDER.indexOf(r.status),
      csv: (r) => t_i18n(PQC_STATUS_LABELS[r.status]),
      width: 176,
    },
    {
      key: "open_endpoints",
      header: "Open endpoints",
      align: "right",
      cell: (r) => (
        <div className="tabular-nums">
          {formatCount(intl.locale, r.open_endpoints)}
          {r.accepted_endpoints > 0 && (
            <div className="content-caption text-default-secondary">
              {t_i18n("{count, plural, one {# accepted} other {# accepted}}", { count: r.accepted_endpoints })}
            </div>
          )}
        </div>
      ),
      sortValue: (r) => r.open_endpoints,
      csv: (r) => r.open_endpoints,
      firstSort: "desc",
      hideable: true,
      // Wide enough for the longest header (fr "Points de terminaison ouverts").
      width: 216,
      // A narrow card keeps Requirement and Cases readable: the count steps aside, still
      // sorted and exported.
      hideBelow: "4xl",
    },
    {
      key: "cases",
      header: "Cases",
      hideable: true,
      width: 200,
      cell: (r) => {
        const openCases = pqcOpenCases(r);
        if (openCases.length === 0) return <span className="text-default-secondary">{t_i18n("None open")}</span>;
        return (
          <div className="flex min-w-0 flex-col" data-testid={`ctem-pqc-cases-${r.key}`}>
            <TruncatedText text={openCases.map((g) => g.group).join(", ")} />
            <TruncatedText
              text={t_i18n("{count, plural, one {# open case} other {# open cases}}", { count: openCases.length })}
              className="content-caption text-default-secondary"
            />
          </div>
        );
      },
      sortValue: (r) => pqcOpenCases(r).length,
      csv: (r) => r.case_ids.join(" "),
    },
  ];

  const exportEvidence = () =>
    exporter.mutate(undefined, {
      onSuccess: ({ filename }) => toast({ title: t_i18n("Evidence exported"), description: filename, variant: "success" }),
      onError: (err) =>
        toast({ title: t_i18n("Download failed"), description: downloadErrorDescription(err, null, t_i18n), variant: "error" }),
    });

  return (
    <HeroCard
      title={t_i18n("Post-quantum compliance")}
      hint={t_i18n(
        "Each dated requirement against the TLS endpoints the readiness pass read: a requirement is at risk when open debt remains within a year of its deadline",
      )}
      testId="ctem-pqc-compliance"
      chips={
        data && !nothingRead ? (
          <Button
            type="button"
            size="sm"
            variant="outline"
            className="gap-1.5"
            onClick={exportEvidence}
            disabled={exporter.isPending}
            data-testid="ctem-pqc-compliance-export"
          >
            <Icon name="download" size={16} aria-hidden />
            {t_i18n("Export evidence")}
          </Button>
        ) : null
      }
    >
      {isError ? (
        <NotConfiguredFrame reason={t_i18n("The post-quantum compliance could not be read")} testId="ctem-pqc-compliance-error" />
      ) : !data ? null : nothingRead ? (
        <NotConfiguredFrame
          reason={t_i18n("No TLS endpoint read yet: the requirements are judged after the first post-quantum readiness pass")}
          testId="ctem-pqc-compliance-empty"
        />
      ) : (
        <DataTable
          framed={false}
          layout="fixed"
          rowLines={2}
          rows={requirements}
          columns={columns}
          rowKey={(r) => r.key}
          rowHref={(r) => {
            const first = pqcOpenCases(r)[0];
            return first?.case_id ? `/ctem/cases/${first.case_id}` : undefined;
          }}
          searchFields={(r) => [r.title, r.authority, ...r.groups.map((g) => g.group)]}
          searchPlaceholder={t_i18n("Search requirement")}
          filters={[
            {
              key: "status",
              label: "Status",
              values: (r) => [r.status],
              options: PQC_STATUS_ORDER.map((s) => ({ value: s, label: t_i18n(PQC_STATUS_LABELS[s]) })),
              // An ordinal scale: the most urgent status first, as the server sorts.
              ordered: true,
            },
          ]}
          defaultPageSize={10}
          urlKey="pqc_"
          exportName="ctem-pqc-compliance"
          emptyLabel={t_i18n("No requirement")}
          rowTestId="ctem-pqc-requirement-row"
        />
      )}
    </HeroCard>
  );
}
