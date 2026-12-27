// SPDX-License-Identifier: Apache-2.0

/**
 * Why a threat is relevant to us (#5355, points 1, 2, 3 and 12): the panel the case header's
 * Relevance tile opens.
 *
 * - The score against its bar, and the rule that qualified the threat in plain words: the score at
 *   the bar, the PIR at the PIR bar, or exploited with our exposure proven.
 * - The six factors with their fixed weight, score and one-line reason, the decisive one marked,
 *   then the weighted sum and how it is rounded (half up, as the finalize step rounds it).
 * - Who scored it: the analyst agent, its run (linked) and the time.
 * - Input-quality caveats, from structured fields only (never a note's words): CVEs a source
 *   linked by a name match, and a decisive PIR whose question, owner or cadence is empty.
 *
 * Every figure is the case API's own (`scoping.relevance`, backend relevance_explained): nothing
 * is recomputed here.
 */
import { Fragment, type ReactNode } from "react";
import { Link as RouterLink } from "react-router-dom";
import { Link } from "@filigran/design-system";
import { DateTimeCell } from "@/components/ui/date-time-cell";
import { Dialog, DialogBody, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { IN_APP_LINK_CLASS } from "@/components/ui/in-app-link";
import { ToneBadge } from "@/components/ui/tone-badge";
import type { CtemCaseRelevance, CtemRelevanceRule } from "@/hooks/api/useCtemCasesApi";
import { useAuth } from "@/hooks/useAuth";
import { useFormatter } from "@/i18n";
import { formatList } from "@/lib/format-list";
import { exactCount, formatCount } from "@/lib/number-format";
import { profileFieldHref } from "@/lib/organization-profile-tabs";
import { cn } from "@/lib/utils";
import { RELEVANCE_FACTOR_LABEL } from "./relevance-factor-label";

/** The rule that qualified the threat, in plain words. @i18n-keys */
const RULE_TEXT = {
  score_bar: "Relevant because its score {score} reaches the bar of {bar}.",
  pir_bar: "Relevant because an intelligence requirement scores it {pir_score}, at or above its bar of {pir_bar}, whatever the overall score.",
  exploited_exposed: "Relevant because it is exploited in the wild and our exposure is proven, whatever the score.",
} as const satisfies Record<CtemRelevanceRule, string>;

/** The PIR policy fields a caveat names. @i18n-keys */
const PIR_FIELD = {
  question: "question (PIR field)",
  owner: "owner (PIR field)",
  review_cadence: "review cadence (PIR field)",
} as const;

const num = "w-16 pl-3 text-right tabular-nums";
/** The score column sizes to its widest cell ("Not applicable" in any language) and never wraps (UX #5367 B2). */
const scoreCol = "whitespace-nowrap pl-3 text-right tabular-nums";

type ListPart = { type: "element" | "literal"; value: string };
type ListFormatPartsCtor = new (
  locale: string,
  options: { style: "long"; type: "conjunction" },
) => { formatToParts: (items: readonly string[]) => ListPart[] };

/**
 * Join nodes in the viewer's language like formatList, keeping each node a node so a CVE id can sit
 * in its own nowrap span (UX #5367 B1). Falls back to ", " where Intl.ListFormat is missing.
 */
function listNodes(items: readonly ReactNode[], locale: string): ReactNode {
  const ListFormat = (Intl as unknown as { ListFormat?: ListFormatPartsCtor }).ListFormat;
  const slots = items.map((_, index) => `\u0001${index}\u0001`);
  let parts: ListPart[] | null;
  try {
    parts = ListFormat ? new ListFormat(locale, { style: "long", type: "conjunction" }).formatToParts(slots) : null;
  } catch {
    parts = null;
  }
  const sequence: ReactNode[] = parts
    ? parts.map((part) => (part.type === "element" ? items[slots.indexOf(part.value)] : part.value))
    : items.flatMap((item, index) => (index === 0 ? [item] : [", ", item]));
  return sequence.map((node, index) => <Fragment key={index}>{node}</Fragment>);
}

export function CaseRelevancePanel({
  open,
  onOpenChange,
  score,
  bar,
  relevance,
  caseId,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  score: number | null;
  bar: number | null;
  relevance: CtemCaseRelevance;
  caseId: string;
}) {
  const { t_i18n, intl } = useFormatter();
  const { isAdmin } = useAuth();
  const n = (value: number | null | undefined) => formatCount(intl.locale, value);
  const rule = relevance.rule;
  const ruleText = rule
    ? t_i18n(RULE_TEXT[rule], { score: n(score), bar: n(bar), pir_score: n(relevance.pir_score), pir_bar: n(relevance.pir_bar) })
    : relevance.relevant === true
      ? t_i18n("The analyst marked it relevant without recording the rule that qualified it.")
      : relevance.relevant === false
        ? t_i18n("Not relevant by any rule: the score is under its bar and no intelligence requirement reaches its own.")
        : t_i18n("No qualifying rule recorded.");
  const factors = relevance.factors;
  const scorer = relevance.scorer;
  const missing = relevance.pir?.missing ?? [];
  const cves = relevance.name_match_cves ?? [];
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-2xl" data-testid="ctem-case-relevance-panel">
        <DialogHeader>
          <DialogTitle>{t_i18n("Why this threat is relevant to us")}</DialogTitle>
          <DialogDescription data-testid="ctem-case-relevance-score">
            {score != null && bar != null ? t_i18n("Relevance {score} against a bar of {bar}.", { score: n(score), bar: n(bar) }) : t_i18n("No relevance score recorded.")}
          </DialogDescription>
        </DialogHeader>
        <DialogBody className="flex flex-col gap-4">
          <p className="content-base font-medium" data-testid="ctem-case-relevance-rule" data-rule={rule ?? "none"}>
            {ruleText}
            {rule && !relevance.rule_recorded && (
              <span className="content-caption font-normal text-default-secondary"> {t_i18n("(read from the figures: the analyst recorded no rule)")}</span>
            )}
          </p>
          {factors ? (
            <div className="rounded-sm layer-1 bg-elevation-default px-3 py-2">
              <table className="w-full border-collapse content-compact" data-testid="ctem-case-relevance-factors">
                <thead>
                  <tr className="content-caption uppercase tracking-wider text-default-secondary">
                    <th scope="col" className="pb-2 text-left font-normal">{t_i18n("Factor")}</th>
                    <th scope="col" className={cn(num, "pb-2 font-normal")}>{t_i18n("Weight")}</th>
                    <th scope="col" className={cn(scoreCol, "pb-2 font-normal")}>{t_i18n("Score")}</th>
                    <th scope="col" className="pb-2 pl-4 text-left font-normal">{t_i18n("Reason")}</th>
                  </tr>
                </thead>
                <tbody>
                  {factors.map((factor) => {
                    const decisive = factor.name === relevance.decisive;
                    return (
                      <tr key={factor.name} data-testid={`ctem-case-relevance-factor-${factor.name}`} data-decisive={decisive || undefined}>
                        <th scope="row" className="py-1 text-left align-top font-normal">
                          <span className="flex items-center gap-1.5 whitespace-nowrap">
                            <span className={cn(!factor.applicable && "text-default-secondary")}>{t_i18n(RELEVANCE_FACTOR_LABEL[factor.name] ?? factor.name)}</span>
                            {decisive && (
                              <ToneBadge tone="blue" data-testid="ctem-case-relevance-decisive">
                                {t_i18n("Decisive")}
                              </ToneBadge>
                            )}
                          </span>
                        </th>
                        <td className={cn(num, "py-1 align-top text-default-secondary")}>{t_i18n("{weight}%", { weight: n(factor.weight) })}</td>
                        <td
                          className={cn(scoreCol, "py-1 align-top", factor.applicable ? "font-semibold" : "font-normal text-default-secondary")}
                          data-testid={`ctem-case-relevance-score-${factor.name}`}
                          data-applicable={factor.applicable}
                        >
                          {factor.applicable ? n(factor.score) : t_i18n("Not applicable")}
                        </td>
                        <td className="py-1 pl-4 align-top break-words text-default-secondary">{factor.reason || t_i18n("No reason recorded")}</td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          ) : (
            <p className="content-compact text-default-secondary" data-testid="ctem-case-relevance-no-factors">
              {t_i18n("The analyst recorded this score before factors were kept: re-run scoping to see them.")}
            </p>
          )}
          {relevance.weighted_sum != null && score != null && (
            <p
              className={cn("content-compact", relevance.sum_matches ? "text-default-secondary" : "font-medium")}
              data-testid="ctem-case-relevance-sum"
              data-matches={relevance.sum_matches}
            >
              {relevance.sum_matches
                ? t_i18n("Weighted sum {sum}, rounded half up to {score}. A factor marked not applicable is left out and the others are reweighted.", {
                    sum: exactCount(intl.locale, relevance.weighted_sum),
                    score: n(score),
                  })
                : t_i18n("The weighted sum is {sum}, which does not round to the recorded score {score}: re-run scoping.", {
                    sum: exactCount(intl.locale, relevance.weighted_sum),
                    score: n(score),
                  })}
            </p>
          )}
          {scorer && (
            <p className="flex flex-wrap items-center gap-x-1.5 content-compact text-default-secondary" data-testid="ctem-case-relevance-scorer">
              <span>{t_i18n("Scored by {agent}", { agent: scorer.agent_name || t_i18n("an analyst agent") })}</span>
              {scorer.at && <DateTimeCell value={scorer.at} />}
              {scorer.run_id && (
                <Link asChild size="compact" className={IN_APP_LINK_CLASS}>
                  <RouterLink
                    to={`/operations/executions/${scorer.run_id}`}
                    state={{ backTo: `/ctem/cases/${caseId}`, backLabel: "Back to Case" }}
                    data-testid="ctem-case-relevance-run"
                  >
                    {t_i18n("Scoring run (relevance)")}
                  </RouterLink>
                </Link>
              )}
            </p>
          )}
          {(cves.length > 0 || missing.length > 0) && (
            <section className="flex flex-col gap-1" aria-label={t_i18n("Input quality")} data-testid="ctem-case-relevance-caveats">
              <h4 className="content-caption uppercase tracking-wider text-default-secondary">{t_i18n("Input quality")}</h4>
              {cves.length > 0 && (
                <p className="content-compact" data-testid="ctem-case-relevance-caveat-cves">
                  {intl.formatMessage(
                    {
                      id: "{count, plural, one {# CVE is} other {# CVEs are}} linked to this threat by a name match alone: {cves}. Check them before acting on them.",
                      defaultMessage: "{count, plural, one {# CVE is} other {# CVEs are}} linked to this threat by a name match alone: {cves}. Check them before acting on them.",
                    },
                    {
                      count: cves.length,
                      cves: listNodes(
                        cves.map((c) =>
                          intl.formatMessage(
                            { id: "{cve} (confidence {confidence})", defaultMessage: "{cve} (confidence {confidence})" },
                            {
                              cve: (
                                <span className="whitespace-nowrap" data-testid="ctem-case-relevance-cve">
                                  {c.cve}
                                </span>
                              ),
                              confidence: n(c.confidence),
                            },
                          ),
                        ),
                        intl.locale,
                      ),
                    },
                  )}
                </p>
              )}
              {missing.length > 0 && relevance.pir && (
                <p className="content-compact" data-testid="ctem-case-relevance-caveat-pir">
                  {relevance.pir.name
                    ? t_i18n("The intelligence requirement {name} has no {fields}: its score is less reliable.", {
                        name: relevance.pir.name,
                        fields: formatList(
                          missing.map((field) => t_i18n(PIR_FIELD[field])),
                          intl.locale,
                          "disjunction",
                        ),
                      })
                    : t_i18n("An intelligence requirement has no {fields}: its score is less reliable.", {
                        fields: formatList(
                          missing.map((field) => t_i18n(PIR_FIELD[field])),
                          intl.locale,
                          "disjunction",
                        ),
                      })}
                  {isAdmin && (
                    <>
                      {" "}
                      <Link asChild size="compact" className={IN_APP_LINK_CLASS}>
                        <RouterLink to={profileFieldHref("pir_ids")} data-testid="ctem-case-relevance-pir-link">
                          {t_i18n("Complete it")}
                        </RouterLink>
                      </Link>
                    </>
                  )}
                </p>
              )}
            </section>
          )}
        </DialogBody>
      </DialogContent>
    </Dialog>
  );
}
