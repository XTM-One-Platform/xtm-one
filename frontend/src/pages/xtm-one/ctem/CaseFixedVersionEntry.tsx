// SPDX-License-Identifier: Apache-2.0

/** The fixed version a person recorded on the case (#7345): who, when, where they read it, and what a source names beside it. */
import type { CtemCaseFixedVersionEntry } from "@/hooks/api/useCtemCasesApi";
import { useFormatter } from "@/i18n";
import { formatList } from "@/lib/format-list";

export function CaseFixedVersionEntry({
  entry,
  personName,
}: {
  entry: CtemCaseFixedVersionEntry | undefined;
  personName: (id: string) => string | null;
}) {
  const { t_i18n, intl } = useFormatter();
  const mine = entry?.person;
  if (!entry || !mine) return null;
  return (
    <div className="flex flex-col gap-0.5" data-testid="ctem-case-fixed-version-entry">
      <p className="break-words">
        {t_i18n("Fixed version of {product}: {version}, recorded by {name} on {date}. Read in: {source}", {
          product: mine.product ?? "",
          version: mine.version,
          name: personName(mine.by) ?? t_i18n("a person"),
          date: intl.formatDate(mine.at, { dateStyle: "medium" }),
          source: mine.source ?? "",
        })}
      </p>
      {entry.named_by_sources.length > 0 && (
        <p className="content-compact text-default-secondary" data-testid="ctem-case-fixed-version-sources">
          {t_i18n("A connected source names {versions}.", { versions: formatList(entry.named_by_sources, intl.locale) })}
        </p>
      )}
    </div>
  );
}
