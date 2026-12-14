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
import { useCallback, useRef, useState } from "react";
import { Link } from "react-router-dom";

import { Card, CardContent } from "@/components/ui/card";
import { InfoTip } from "@/components/ui/info-tip";
import { SegmentedFilter } from "@/components/ui/segmented-filter";
import { useCtemCasesOverview } from "@/hooks/api/useCtemCasesApi";
import { useCtemSignalCounts, useCtemSignalPaths } from "@/hooks/api/useCtemSignalsApi";
import { useFormatter } from "@/i18n";
import { BUTTON_ROLE_FOCUS_RING } from "@/lib/button-role";
import { CTEM_PRODUCT_INFO, INTEGRATION_PROVIDER_NAMES } from "@/lib/constants";
import { formatCount } from "@/lib/number-format";
import { cn } from "@/lib/utils";

import {
  buildExposureFunnel,
  caseBranch,
  dropLabelLeft,
  EXPOSURE_FLOW_BAND,
  EXPOSURE_FLOW_HEIGHT,
  EXPOSURE_FLOW_TOP,
  EXPOSURE_FUNNEL_BREAKDOWNS,
  exposureFlowLayout,
  exposureHairlinePath,
  exposureLinePath,
  exposureStrandPath,
  BRANCH_HREF,
  OTHER_KEY,
  STAGE_HREF,
  type ExposureFunnelBreakdown,
  type ExposureFunnelStageKey,
} from "./exposure-funnel";
import { SIGNALS_TABLE_URL_KEY, signalsHref } from "./loop/signals-route";

/** The stage names and what each holds. @i18n-keys */
const STAGE_LABEL = {
  signals: "Signals",
  in_scope: "In scope",
  validated: "Validated",
  in_case: "In an open case",
} as const;

/** What drops before each stage. @i18n-keys */
const DROP_LABEL = {
  in_scope: "new or out of scope",
  validated: "to validate or on the watchlist",
  in_case: "confirmed, no open case",
} as const;

/** The switch of the breakdown. @i18n-keys */
const BREAKDOWN_LABEL = {
  source: "By source",
  lens: "By lens",
  trigger_path: "By signal type",
} as const;

/** The lens names. @i18n-keys */
const LENS_LABEL = { inside: "Inside", outside: "Outside", world: "World" } as const;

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

/** The width of the flow box, measured before the first paint and on every resize. */
function useFlowWidth() {
  const observer = useRef<ResizeObserver | null>(null);
  const [width, setWidth] = useState(0);
  const attach = useCallback((node: HTMLDivElement | null) => {
    observer.current?.disconnect();
    observer.current = null;
    if (!node) return;
    const first = Math.round(node.getBoundingClientRect().width);
    if (first > 0) setWidth(first);
    if (typeof ResizeObserver === "undefined") return;
    const next = new ResizeObserver((entries) => {
      const measured = Math.round(entries[0]?.contentRect.width ?? 0);
      if (measured > 0) setWidth(measured);
    });
    next.observe(node);
    observer.current = next;
  }, []);
  return { attach, width };
}

/** Width the flow is laid out at before its box is measured (tests, first render). */
const FLOW_FALLBACK_WIDTH = 900;

export function ExposureFunnelCard() {
  const { t_i18n, intl } = useFormatter();
  const flow = useFlowWidth();
  // The measured width of each drop label (DOM scrollWidth, 13.aq), so the last one is kept inside the flow.
  const [labelWidths, setLabelWidths] = useState<Partial<Record<ExposureFunnelStageKey, number>>>({});
  const measureLabel = (key: ExposureFunnelStageKey) => (node: HTMLSpanElement | null) => {
    if (!node) return;
    const measured = node.scrollWidth;
    setLabelWidths((prev) => (prev[key] === measured ? prev : { ...prev, [key]: measured }));
  };
  const [breakdown, setBreakdown] = useState<ExposureFunnelBreakdown>("source");
  const counts = useCtemSignalCounts(["state", breakdown]);
  const { data: overview } = useCtemCasesOverview();
  const { data: paths } = useCtemSignalPaths();
  const n = (value: number) => formatCount(intl.locale, value);

  const model = buildExposureFunnel(counts.data?.rows ?? [], breakdown);
  const first = model.stages[0]?.total ?? 0;
  const readFailed = counts.isError && !counts.data;
  // No signal yet (Sam, 12 Dec 2026, #5185): the funnel is drawn as it is, every
  // stage at zero, and the hint to connect a source is a note in the header.
  const empty = first === 0 && !counts.isLoading && !readFailed;
  const branch = caseBranch(overview?.counts);
  const layout = exposureFlowLayout(model, flow.width || FLOW_FALLBACK_WIDTH);
  const lineLabel = (key: string): string => {
    if (key === OTHER_KEY) return t_i18n("Other");
    if (breakdown === "lens") return key in LENS_LABEL ? t_i18n(LENS_LABEL[key as keyof typeof LENS_LABEL]) : key;
    if (breakdown === "trigger_path") {
      const label = paths?.paths.find((p) => p.id === key)?.label;
      return label ? t_i18n(label) : key;
    }
    // A source several providers saw is stored joined (`shodan+censys`, #4013): name each provider.
    return key
      .split("+")
      .map((p) => CTEM_PRODUCT_INFO[p]?.name ?? INTEGRATION_PROVIDER_NAMES[p] ?? p)
      .join(" + ");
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
          <div className="flex flex-wrap items-center justify-end gap-3">
            {empty && (
              <p className="content-caption text-default-secondary" data-testid="ctem-exposure-funnel-empty">
                {t_i18n("No signal yet")}
                <span aria-hidden="true" className="mx-1.5">·</span>
                <Link to="/ctem/signals/configuration/sources" className={cn(LINK, "text-accent")}>
                  {t_i18n("Connect a signal source")}
                </Link>
              </p>
            )}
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
        </div>

        {readFailed ? (
          <p className="content-compact text-default-secondary">
            {t_i18n("Signals could not be read.")}{" "}
            <button type="button" className={cn(LINK, "text-accent")} onClick={() => void counts.refetch()}>
              {t_i18n("Retry")}
            </button>
          </p>
        ) : (
          <div className="flex min-h-0 flex-1 gap-3" aria-busy={counts.isLoading}>
            {/* The flow (Sam, 9 Dec 2026): one thin band split on the breakdown lines, narrowing at
                each stage; what a stage drops peels off as a thin strand to its label below. */}
            <div ref={flow.attach} className="relative min-w-0 flex-1" style={{ height: EXPOSURE_FLOW_HEIGHT }} data-testid="ctem-exposure-funnel-flow">
              <svg
                className="absolute inset-0 h-full w-full"
                viewBox={`0 0 ${layout.width} ${EXPOSURE_FLOW_HEIGHT}`}
                preserveAspectRatio="none"
                aria-hidden="true"
              >
                {empty && (
                  // The empty band: the funnel's outline, filled as signals come in.
                  <rect
                    x={0.75}
                    y={EXPOSURE_FLOW_TOP}
                    width={Math.max(layout.width - 1.5, 0)}
                    height={EXPOSURE_FLOW_BAND}
                    rx={4}
                    className="fill-none stroke-current text-default-secondary"
                    strokeOpacity={0.35}
                    strokeWidth={1.5}
                    strokeDasharray="4 4"
                    data-testid="ctem-exposure-funnel-empty-band"
                  />
                )}
                {model.lines.map((line, i) => {
                  const d = exposureLinePath(layout, model, i);
                  return d ? (
                    <path key={line} d={d} style={{ fill: LINE_FILL[i % LINE_FILL.length] }} data-testid={`ctem-exposure-funnel-band-${i}`}>
                      <title>{`${lineLabel(line)}: ${n(model.stages[0].byLine[i])}`}</title>
                    </path>
                  ) : null;
                })}
                {layout.steps.map((step) =>
                  step.labelY === null ? null : step.strand > 0 ? (
                    <path
                      key={step.key}
                      d={exposureStrandPath(layout, step, dropLabelLeft(step, labelWidths[step.key] ?? 0, layout.width))}
                      className="fill-feedback-neutral-secondary"
                      fillOpacity={0.55}
                      data-testid={`ctem-exposure-funnel-strand-${step.key}`}
                    />
                  ) : (
                    <path
                      key={step.key}
                      d={exposureHairlinePath(layout, step, dropLabelLeft(step, labelWidths[step.key] ?? 0, layout.width))}
                      className="fill-none stroke-current text-default-secondary"
                      strokeOpacity={0.6}
                      strokeWidth={1.5}
                      strokeDasharray="4 4"
                      data-testid={`ctem-exposure-funnel-strand-${step.key}`}
                    />
                  ),
                )}
              </svg>

              {/* The four stages: count and name above the band, each opening its list. */}
              <ol>
                {model.stages.map((stage, index) => {
                  const step = layout.steps[index];
                  return (
                    <li
                      key={stage.key}
                      className="absolute top-0"
                      style={{ left: step?.x ?? 0, width: Math.max(layout.pitch - 8, 0) }}
                      data-testid={`ctem-exposure-funnel-stage-${stage.key}`}
                    >
                      <Link to={STAGE_HREF[stage.key]} className={cn(LINK, "flex flex-col")}>
                        <span className="text-xl font-semibold tabular-nums" data-testid={`ctem-exposure-funnel-total-${stage.key}`}>
                          {n(stage.total)}
                        </span>
                        <span className="truncate content-compact text-default-secondary">{t_i18n(STAGE_LABEL[stage.key])}</span>
                      </Link>
                    </li>
                  );
                })}
              </ol>

              {/* What each stage dropped: count and reason at the end of its strand. */}
              {model.stages.map((stage, index) => {
                const step = layout.steps[index];
                if (!step || step.labelY === null || stage.drop == null || stage.key === "signals") return null;
                // Kept inside the flow box (#4492, retest FAIL of #4501): past the flow's right edge it moves
                // left on its own row; only a label wider than the whole flow is ellipsized.
                const left = dropLabelLeft(step, labelWidths[stage.key] ?? 0, layout.width);
                return (
                  <span
                    key={stage.key}
                    ref={measureLabel(stage.key)}
                    className="absolute flex h-5 items-center gap-1 overflow-hidden text-ellipsis whitespace-nowrap content-caption text-default-secondary"
                    style={{ left, top: step.labelY - 10, maxWidth: layout.width }}
                    data-testid={`ctem-exposure-funnel-drop-${stage.key}`}
                  >
                    <span className="font-semibold tabular-nums text-default-primary">{n(stage.drop)}</span>
                    {t_i18n(DROP_LABEL[stage.key])}
                  </span>
                );
              })}
            </div>

            {/* The branch: open cases, waiting for a decision and in work; closed cases beside. */}
            <div className="flex w-52 shrink-0 flex-col justify-center gap-2" data-testid="ctem-exposure-funnel-branch">
              <Link to={BRANCH_HREF.open} className={cn(LINK, "rounded-sm border border-accent/40 p-3")}>
                <span className="block text-xl font-semibold tabular-nums" data-testid="ctem-exposure-funnel-open-cases">
                  {n(branch.open)}
                </span>
                <span className="content-compact text-default-secondary">{t_i18n("Open cases")}</span>
              </Link>
              <Link
                to={BRANCH_HREF.waiting}
                className={cn(LINK, "border-l-2 border-feedback-error-primary pl-3")}
                data-testid="ctem-exposure-funnel-waiting"
              >
                <span className="font-semibold tabular-nums">{n(branch.waiting)}</span>{" "}
                <span className="content-compact text-default-secondary">{t_i18n("Waiting for decision")}</span>
              </Link>
              <Link
                to={BRANCH_HREF.inWork}
                className={cn(LINK, "border-l-2 border-feedback-info-primary pl-3")}
                data-testid="ctem-exposure-funnel-in-work"
              >
                <span className="font-semibold tabular-nums">{n(branch.inWork)}</span>{" "}
                <span className="content-compact text-default-secondary">{t_i18n("In work")}</span>
              </Link>
              <Link to={BRANCH_HREF.resolved} className={cn(LINK, "content-caption text-accent")}>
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
