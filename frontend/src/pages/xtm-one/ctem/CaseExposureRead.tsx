// SPDX-License-Identifier: Apache-2.0
/**
 * The Exposure tile of the case header as a button (#5355): it opens a compact panel with what the
 * agent read to state its exposure verdict, as it recorded it on the case (`exposure_read`, written
 * with the `Verdict scoping:` note): the sources read with when and over which period, the result
 * of each, and the sources it could not read with why. A verdict recorded before #5355 carries no
 * record: the panel says the sources were not recorded, never reads them from the note's words.
 */
import type { ReactNode } from "react";
import { InfoPopover } from "@/components/ui/info-popover";
import type { CtemCaseExposureRead } from "@/hooks/api/useCtemCasesApi";
import { useFormatter } from "@/i18n";
import { BUTTON_ROLE_FOCUS_RING } from "@/lib/button-role";
import { formatShortDateTimeIntl } from "@/lib/relative-time";
import { cn } from "@/lib/utils";
import { CaseIcon } from "./case-icons";
import { FACT_TILE_CLASS } from "./fact-tile";

/** The tile, a button opening the panel; its face is drawn by the caller. */
export function CaseExposureTile({ read, label, children }: { read: CtemCaseExposureRead | null | undefined; label: string; children: ReactNode }) {
  const { t_i18n, intl } = useFormatter();
  const sources = read?.sources ?? [];
  const unreadable = read?.unreadable ?? [];
  const when = (iso: string | null) => (iso ? formatShortDateTimeIntl(intl, iso) : null);
  return (
    <InfoPopover
      label={t_i18n("{label}: what was read", { label })}
      icon={
        <>
          {children}
          {/* It opens something: a chevron says so, as a select does. */}
          <CaseIcon name="chevron-down" className="text-default-secondary" />
        </>
      }
      heading={t_i18n("What was read for exposure")}
      headingAside={read?.at ? <span className="content-caption text-default-secondary">{when(read.at)}</span> : undefined}
      width={360}
      align="start"
      triggerClassName={cn(
        "flex min-w-0 items-center gap-2 px-3 py-2 text-left transition-colors hover:bg-elevation-hover",
        FACT_TILE_CLASS,
        BUTTON_ROLE_FOCUS_RING,
      )}
      popoverClassName="p-3"
      triggerTestId="ctem-case-exposure-read"
      popoverTestId="ctem-case-exposure-read-panel"
    >
      <div className="flex flex-col gap-3 content-compact">
        {!read?.recorded ? (
          <p className="text-default-secondary" data-testid="ctem-case-exposure-read-none">
            {t_i18n("Sources not recorded: this verdict was written before the agent recorded what it read. The case notes say how it was reached.")}
          </p>
        ) : (
          <>
            <section className="flex flex-col gap-1" aria-label={t_i18n("Sources read")}>
              <p className="font-medium">{t_i18n("{count, plural, one {# source read} other {# sources read}}", { count: sources.length })}</p>
              {sources.length > 0 && (
                <ul className="flex flex-col gap-1.5">
                  {sources.map((s, i) => {
                    const at = when(s.read_at);
                    const freshness = [s.window ? t_i18n("over {window}", { window: s.window }) : null, at ? t_i18n("read {time}", { time: at }) : null].filter(Boolean).join(", ");
                    return (
                      <li key={`${s.name}-${i}`} className="flex min-w-0 flex-col" data-testid="ctem-case-exposure-source">
                        <span className="min-w-0 break-words">
                          <span className="font-medium">{s.name}</span>
                          {": "}
                          {s.result}
                        </span>
                        {freshness && <span className="content-caption text-default-secondary">{freshness}</span>}
                      </li>
                    );
                  })}
                </ul>
              )}
            </section>
            {unreadable.length > 0 && (
              <section className="flex flex-col gap-1" aria-label={t_i18n("Sources not readable")}>
                <p className="font-medium">{t_i18n("{count, plural, one {# source not readable} other {# sources not readable}}", { count: unreadable.length })}</p>
                <ul className="flex flex-col gap-1.5">
                  {unreadable.map((u, i) => (
                    <li key={`${u.name}-${i}`} className="min-w-0 break-words" data-testid="ctem-case-exposure-unreadable">
                      <span className="font-medium">{u.name}</span>
                      {": "}
                      <span className="text-default-secondary">{u.reason}</span>
                    </li>
                  ))}
                </ul>
              </section>
            )}
          </>
        )}
      </div>
    </InfoPopover>
  );
}
