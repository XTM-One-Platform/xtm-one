// SPDX-License-Identifier: Apache-2.0

/**
 * The other open cases that fix a CVE of this case with another update (#7356): one CVE patched by a different
 * update on each product line is one case per update, and each one names the others.
 */
import { Link as RouterLink } from "react-router-dom";
import { Link } from "@filigran/design-system";
import { IN_APP_LINK_CLASS } from "@/components/ui/in-app-link";
import type { CtemCaseSameFlaw } from "@/hooks/api/useCtemCasesApi";
import { useFormatter } from "@/i18n";
import { cn } from "@/lib/utils";

/** The CVEs named on one line; the case page lists them all. */
const NAMED_CVES = 3;

export function CaseSameFlawCases({ cases }: { cases: readonly CtemCaseSameFlaw[] | undefined }) {
  const { t_i18n } = useFormatter();
  if (!cases?.length) return null;
  return (
    <div className="flex min-w-0 flex-col gap-1 content-compact" data-testid="ctem-case-same-flaw">
      <p className="text-default-secondary">
        {t_i18n("{count, plural, one {Also fixed by another update, in this open case:} other {Also fixed by other updates, in these open cases:}}", { count: cases.length })}
      </p>
      <ul className="flex min-w-0 flex-col gap-1">
        {cases.map((other) => {
          const more = other.cves.length - NAMED_CVES;
          return (
            <li key={other.id} className="flex min-w-0 flex-wrap items-baseline gap-x-2">
              <Link asChild size="compact" className={cn("min-w-0 break-words", IN_APP_LINK_CLASS)}>
                <RouterLink to={`/ctem/cases/${other.id}`}>{other.title}</RouterLink>
              </Link>
              <span className="text-default-secondary">
                {other.cves.slice(0, NAMED_CVES).join(", ")}
                {more > 0 && <> {t_i18n("+{count} more", { count: more })}</>}
              </span>
            </li>
          );
        })}
      </ul>
    </div>
  );
}
