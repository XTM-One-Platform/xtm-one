// SPDX-License-Identifier: Apache-2.0

/**
 * The other open cases that fix a CVE of this case with another update (#7356): one CVE patched by a different
 * update on each product line is one case per update, and each one names the others.
 */
import { Link } from "react-router-dom";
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
        {t_i18n("{count, plural, one {Another open case fixes the same CVE with a different update:} other {Other open cases fix the same CVEs with different updates:}}", { count: cases.length })}
      </p>
      <ul className="flex min-w-0 flex-col gap-1">
        {cases.map((other) => {
          const more = other.cves.length - NAMED_CVES;
          return (
            <li key={other.id} className="flex min-w-0 flex-wrap items-baseline gap-x-2">
              <Link to={`/ctem/cases/${other.id}`} className={cn("min-w-0 break-words hover:underline", IN_APP_LINK_CLASS)}>
                {other.title}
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
