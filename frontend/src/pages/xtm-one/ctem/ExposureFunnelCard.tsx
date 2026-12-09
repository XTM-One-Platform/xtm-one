// SPDX-License-Identifier: Apache-2.0

/**
 * The exposure funnel of the home (#4492, Sam, 9 Dec 2026): every signal the
 * loop received down to the ones in an open case, then the open cases split
 * into waiting for a decision and in work, the closed cases in a note beside.
 * The stages are read from the signal states (`exposure-funnel.ts`), so each
 * nests in the one before it and each drop is the difference; the definitions
 * sit behind the "i" of the title. Every band is split the same way, by signal
 * source (default), lens or signal type (trigger path), and every figure opens
 * the list it counts.
 */
import { useState } from "react";
import { Link } from "react-router-dom";

import { Card, CardContent } from "@/components/ui/card";
import { InfoTip } from "@/components/ui/info-tip";
import { SegmentedFilter } from "@/components/ui/segmented-filter";
import { Tip } from "@/components/ui/tooltip";
import { useCtemCasesOverview } from "@/hooks/api/useCtemCasesApi";
import { useCtemSignalCounts, useCtemSignalPaths } from "@/hooks/api/useCtemSignalsApi";
import { useFormatter } from "@/i18n";
import { BUTTON_ROLE_FOCUS_RING } from "@/lib/button-role";
import { CTEM_PRODUCT_INFO, INTEGRATION_PROVIDER_NAMES } from "@/lib/constants";
import { formatCount } from "@/lib/number-format";
import { cn } from "@/lib/utils";

import { casesListHref } from "./cases-due";
import {
  buildExposureFunnel,
  caseBranch,
  EXPOSURE_FUNNEL_BREAKDOWNS,
  OTHER_KEY,
  type ExposureFunnelBreakdown,
  type ExposureFunnelStageKey,
} from "./exposure-funnel";
import { SIGNALS_TABLE_URL_KEY, signalsHref } from "./loop/signals-route";

/** The stage names and what each holds. @i18n-keys */
const STAGE_LABEL: Record<ExposureFunnelStageKey, string> = {
  signals: "Signals",
  in_scope: "In scope",
  validated: "Validated",
  in_case: "In an open case",
};

/** What drops before each stage. @i18n-keys */
const DROP_LABEL: Record<Exclude<ExposureFunnelStageKey, "signals">, string> = {
  in_scope: "not new or out of scope",
  validated: "to validate or on the watchlist",
  in_case: "confirmed, no open case",
};

/** The switch of the breakdown. @i18n-keys */
const BREAKDOWN_LABEL: Record<ExposureFunnelBreakdown, string> = {
  source: "By source",
  lens: "By lens",
  trigger_path: "By signal type",
};

/** The lens names. @i18n-keys */
const LENS_LABEL: Record<string, string> = { inside: "Inside", outside: "Outside", world: "World" };

/** The list each stage opens: the Signals tab on the state that best names it. */
const STAGE_HREF: Record<ExposureFunnelStageKey, string> = {
  signals: signalsHref(),
  in_scope: signalsHref({ state: "to_validate" }),
  validated: signalsHref({ state: "confirmed" }),
  in_case: signalsHref({ state: "case_opened" }),
};

/** One fill per breakdown line, in order; the last one is the summed Other line. */
const LINE_FILL = [
  "var(--color-accent)",
  "#60a5fa",
  "#2dd4bf",
  "#f472b6",
  "#fbbf24",
  "var(--color-feedback-neutral-primary)",
];

const LINK = cn("rounded-sm hover:underline", BUTTON_ROLE_FOCUS_RING);

/** The Signals list on one breakdown line: the table filters on a source or a trigger path; a lens or Other has no filter. */
function lineHref(breakdown: ExposureFunnelBreakdown, line: string): string | null {
  if (line === OTHER_KEY || breakdown === "lens") return null;
  if (breakdown === "trigger_path") return signalsHref({ path: line });
  return `${signalsHref()}?${SIGNALS_TABLE_URL_KEY}f_source=${encodeURIComponent(line)}`;
}

/** The bar height of a stage: the square root of its share, so 50,000 and 1,000 both stay visible. */
function barPct(total: number, first: number): number {
  if (first <= 0 || total <= 0) return 0;
  return Math.max(6, Math.round(Math.sqrt(total / first) * 100));
}

export function ExposureFunnelCard() {
  const { t_i18n, intl } = useFormatter();
  const [breakdown, setBreakdown] = useState<ExposureFunnelBreakdown>("source");
  const counts = useCtemSignalCounts(["state", breakdown]);
  const { data: overview } = useCtemCasesOverview();
  const { data: paths } = useCtemSignalPaths();
  const n = (value: number) => formatCount(intl.locale, value);

  const model = buildExposureFunnel(counts.data?.rows ?? [], breakdown);
  const first = model.stages[0]?.total ?? 0;
  const branch = caseBranch(overview?.counts);
  const lineLabel = (key: string): string => {
    if (key === OTHER_KEY) return t_i18n("Other");
    if (breakdown === "lens") return t_i18n(LENS_LABEL[key] ?? key);
    if (breakdown === "trigger_path") {
      const label = paths?.paths.find((p) => p.id === key)?.label;
      return label ? t_i18n(label) : key;
    }
    return CTEM_PRODUCT_INFO[key]?.name ?? INTEGRATION_PROVIDER_NAMES[key] ?? key;
  };

  const definitions = (
    <div className="space-y-1.5 content-compact">
      <p>{t_i18n("Each stage holds part of the one before it; each drop is the difference between two stages.")}</p>
      <p>
        <strong>{t_i18n("Signals")}</strong>: {t_i18n("every signal the loop received that you can see.")}
      </p>
      <p>
        <strong>{t_i18n("In scope")}</strong>: {t_i18n("the scope gate kept it for your organization (to validate, watchlist, confirmed or in a case); new and discarded signals drop.")}
      </p>
      <p>
        <strong>{t_i18n("Validated")}</strong>: {t_i18n("confirmed as a real exposure (confirmed or in a case); signals still to validate or on the watchlist drop.")}
      </p>
      <p>
        <strong>{t_i18n("In an open case")}</strong>: {t_i18n("joined a case that is still worked; confirmed signals not in a case yet and the signals of a closed case drop.")}
      </p>
      <p>{t_i18n("The branch counts cases, not signals: several signals share one case. Waiting for decision and in work add up to the open cases.")}</p>
    </div>
  );

  return (
    <Card className="flex h-full flex-col overflow-hidden" data-testid="ctem-exposure-funnel">
      <CardContent className="flex flex-1 flex-col gap-4 p-5">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-2">
            <h3 className="content-base font-semibold">{t_i18n("Exposure funnel")}</h3>
            <InfoTip content={definitions} label={t_i18n("How the exposure funnel is counted")} />
          </div>
          <SegmentedFilter
            size="sm"
            selection="radio"
            ariaLabel={t_i18n("Break the funnel down")}
            testId="ctem-exposure-funnel-breakdown"
            options={EXPOSURE_FUNNEL_BREAKDOWNS.map((key) => ({ key, label: BREAKDOWN_LABEL[key] }))}
            value={breakdown}
            onChange={setBreakdown}
          />
        </div>

        {counts.isError && !counts.data ? (
          <p className="content-compact text-default-secondary">
            {t_i18n("Signals could not be read.")}{" "}
            <button type="button" className={cn(LINK, "text-accent")} onClick={() => void counts.refetch()}>
              {t_i18n("Retry")}
            </button>
          </p>
        ) : first === 0 && !counts.isLoading ? (
          <p className="content-compact text-default-secondary" data-testid="ctem-exposure-funnel-empty">
            {t_i18n("No signal yet: connect a signal source and the funnel fills as signals come in.")}{" "}
            <Link to="/ctem/signals/sources" className={cn(LINK, "text-accent")}>
              {t_i18n("Signal sources")}
            </Link>
          </p>
        ) : (
          <div className="flex min-h-0 flex-1 gap-3" aria-busy={counts.isLoading}>
            {/* The four stages: count, name, drop, and the band split on the same lines. */}
            <ol className="grid min-w-0 flex-1 grid-cols-4 gap-3">
              {model.stages.map((stage) => (
                <li key={stage.key} className="flex min-w-0 flex-col gap-1.5" data-testid={`ctem-exposure-funnel-stage-${stage.key}`}>
                  <Link to={STAGE_HREF[stage.key]} className={cn(LINK, "flex flex-col")}>
                    <span className="text-xl font-semibold tabular-nums" data-testid={`ctem-exposure-funnel-total-${stage.key}`}>
                      {n(stage.total)}
                    </span>
                    <span className="content-compact text-default-secondary">{t_i18n(STAGE_LABEL[stage.key])}</span>
                  </Link>
                  <div className="flex min-h-24 flex-1 items-center">
                    <div
                      className="flex w-full flex-col overflow-hidden rounded-sm"
                      style={{ height: `${barPct(stage.total, first)}%` }}
                      aria-hidden="true"
                    >
                      {stage.byLine.map((value, i) =>
                        value > 0 ? (
                          <Tip key={model.lines[i]} content={`${lineLabel(model.lines[i])}: ${n(value)}`}>
                            <span className="block w-full" style={{ flexGrow: value, background: LINE_FILL[i % LINE_FILL.length] }} />
                          </Tip>
                        ) : null,
                      )}
                    </div>
                  </div>
                  {stage.drop != null && stage.key !== "signals" && (
                    <span className="content-caption text-default-secondary" data-testid={`ctem-exposure-funnel-drop-${stage.key}`}>
                      {t_i18n("-{count} {reason}", { count: n(stage.drop), reason: t_i18n(DROP_LABEL[stage.key]) })}
                    </span>
                  )}
                </li>
              ))}
            </ol>

            {/* The branch: open cases, waiting for a decision and in work; closed cases beside. */}
            <div className="flex w-52 shrink-0 flex-col justify-center gap-2" data-testid="ctem-exposure-funnel-branch">
              <Link to={"/ctem/cases"} className={cn(LINK, "rounded-sm border border-accent/40 p-3")}>
                <span className="block text-xl font-semibold tabular-nums" data-testid="ctem-exposure-funnel-open-cases">
                  {n(branch.open)}
                </span>
                <span className="content-compact text-default-secondary">{t_i18n("Open cases")}</span>
              </Link>
              <Link
                to={casesListHref({ state: "waiting_decision" })}
                className={cn(LINK, "border-l-2 border-feedback-error-primary pl-3")}
                data-testid="ctem-exposure-funnel-waiting"
              >
                <span className="font-semibold tabular-nums">{n(branch.waiting)}</span>{" "}
                <span className="content-compact text-default-secondary">{t_i18n("Waiting for decision")}</span>
              </Link>
              <Link
                to={"/ctem/cases"}
                className={cn(LINK, "border-l-2 border-feedback-info-primary pl-3")}
                data-testid="ctem-exposure-funnel-in-work"
              >
                <span className="font-semibold tabular-nums">{n(branch.inWork)}</span>{" "}
                <span className="content-compact text-default-secondary">{t_i18n("In work")}</span>
              </Link>
              <Link to={casesListHref({ state: "resolved" })} className={cn(LINK, "content-caption text-accent")}>
                {t_i18n("{resolved} resolved, {watching} watching, {accepted} accepted risk", {
                  resolved: n(branch.resolved),
                  watching: n(branch.watching),
                  accepted: n(branch.acceptedRisk),
                })}
              </Link>
            </div>
          </div>
        )}

        {model.lines.length > 0 && (
          <ul className="flex flex-wrap gap-x-4 gap-y-1" data-testid="ctem-exposure-funnel-legend">
            {model.lines.map((line, i) => {
              const swatch = <span className="h-2 w-2 rounded-full" style={{ background: LINE_FILL[i % LINE_FILL.length] }} aria-hidden="true" />;
              const text = (
                <>
                  {lineLabel(line)} <span className="tabular-nums">{n(model.stages[0].byLine[i])}</span>
                </>
              );
              const href = lineHref(breakdown, line);
              return (
                <li key={line} className="content-caption text-default-secondary">
                  {href ? (
                    <Link to={href} className={cn(LINK, "flex items-center gap-1.5")}>
                      {swatch}
                      {text}
                    </Link>
                  ) : (
                    <span className="flex items-center gap-1.5">
                      {swatch}
                      {text}
                    </span>
                  )}
                </li>
              );
            })}
          </ul>
        )}
      </CardContent>
    </Card>
  );
}
