// SPDX-License-Identifier: Apache-2.0

/**
 * The visual language every CTEM Cases screen shares (dev-docs/ctem-cases.md
 * section 7.0): one hot tone per state and per priority (the shared outlined
 * ToneBadge, the hot hues of Work items and Tasks, #1267), owners as the DS Avatar,
 * "Unassigned" in secondary text, never a warning colour.
 */
import { Avatar, Icon, type IconName } from "@filigran/design-system";
import { useTriggerTabIndex } from "@/components/ui/row-target-context";
import { type HotTone, ToneBadge } from "@/components/ui/tone-badge";
import { TIP_WRAP_FOCUS_RING, Tip } from "@/components/ui/tooltip";
import { TruncatedText } from "@/components/ui/truncated-text";
import { type CtemCasePriority, type CtemCaseState, isClosedCaseState } from "@/hooks/api/useCtemCasesApi";
import { useFormatter } from "@/i18n";
import { ProviderLogo } from "@/components/ui/provider-logo";
import { CTEM_PRODUCT_INFO } from "@/lib/constants";
import { providerOfSystem } from "./integration-provider";
import { formatList } from "@/lib/format-list";

/**
 * One colour per status, everywhere (7.0, #1267, #1503), from the six hot tones:
 * new orange, waiting for decision red (a person is the blocker), the three
 * statuses agents work in (analyzing, remediating, validating) blue, mitigated,
 * watching yellow (still watched, with the DS eye icon), resolved green,
 * accepted risk neutral.
 */
const CASE_STATE_TONE: Record<CtemCaseState, HotTone> = {
  new: "orange",
  analyzing: "blue",
  waiting_decision: "red",
  remediating: "blue",
  validating: "blue",
  mitigated_watching: "yellow",
  resolved: "green",
  accepted_risk: "neutral",
};

/** English labels, translated where drawn. */
export const CASE_STATE_LABEL: Record<CtemCaseState, string> = {
  new: "New",
  analyzing: "Analyzing",
  waiting_decision: "Waiting for decision",
  remediating: "Remediating",
  validating: "Validating",
  mitigated_watching: "Mitigated, watching",
  resolved: "Resolved",
  accepted_risk: "Accepted risk",
};

/** One colour per priority: critical red, high orange, medium yellow, low green. */
const CASE_PRIORITY_TONE: Record<CtemCasePriority, HotTone> = {
  critical: "red",
  high: "orange",
  medium: "yellow",
  low: "green",
};

export const CASE_PRIORITY_LABEL: Record<CtemCasePriority, string> = {
  critical: "Critical",
  high: "High",
  medium: "Medium",
  low: "Low",
};

/** Higher first: the sort value of a priority. */
export const CASE_PRIORITY_RANK: Record<CtemCasePriority, number> = { critical: 4, high: 3, medium: 2, low: 1 };

/**
 * The DS icon every state carries inside its badge, before the label, so the
 * badge keeps the left edge and baseline of its siblings (UX round 2 of #857,
 * B1) and every state chip reads with its icon (#1679, point 5).
 */
const CASE_STATE_ICON: Record<CtemCaseState, IconName> = {
  new: "circle-plus",
  analyzing: "search",
  waiting_decision: "clock",
  remediating: "wrench",
  validating: "shield-check",
  mitigated_watching: "eye",
  resolved: "circle-check",
  accepted_risk: "scale",
};

export function CaseStateChip({ state }: { state: CtemCaseState }) {
  const { t_i18n } = useFormatter();
  const icon = CASE_STATE_ICON[state];
  return (
    <ToneBadge tone={CASE_STATE_TONE[state]} icon={icon ? <Icon name={icon} size={16} aria-hidden /> : undefined}>
      {t_i18n(CASE_STATE_LABEL[state])}
    </ToneBadge>
  );
}

/** A severity in words (a detection rule's level, a finding's severity). @i18n-keys */
const CASE_SEVERITY_LABEL = {
  critical: "Critical",
  high: "High",
  // A severity key of its own: "Medium" is a time horizon in fr / es / ja (UX R1 B2 on #5346).
  medium: "Medium severity",
  low: "Low",
} as const satisfies Record<CtemCasePriority, string>;

/**
 * THE severity chip of the CTEM surface (critical / high / medium / low): the hot tone of the case
 * priority chip, so a severity reads in the same colour wherever it is drawn (Sam, 13 Dec 2026). A
 * page never draws a severity as a plain fact chip (guard: cases-shared-chips.test.ts).
 */
export function CaseSeverityChip({ severity, testId }: { severity: CtemCasePriority; testId?: string }) {
  const { t_i18n } = useFormatter();
  return (
    <ToneBadge tone={CASE_PRIORITY_TONE[severity]} icon={<Icon name="activity" size={16} aria-hidden />} data-testid={testId}>
      {t_i18n(CASE_SEVERITY_LABEL[severity])}
    </ToneBadge>
  );
}

/**
 * THE integration chip of the CTEM surface: the provider's logo and the system's name, wherever a
 * card names the integration a change, a ticket or a push went to (Sam, 13 Dec 2026). The provider
 * is resolved from the name when the event carries none; an unknown one keeps the generic mark.
 */
export function CaseIntegrationChip({ system, provider, testId }: { system: string; provider?: string | null; testId?: string }) {
  const key = provider || providerOfSystem(system);
  return (
    <ToneBadge
      tone="neutral"
      icon={key ? <ProviderLogo provider={key} decorative className="size-4" /> : <Icon name="network" size={16} aria-hidden />}
      data-testid={testId}
      className="max-w-full"
    >
      <TruncatedText text={system} />
    </ToneBadge>
  );
}

export function CasePriorityChip({ priority }: { priority: CtemCasePriority }) {
  const { t_i18n } = useFormatter();
  return <ToneBadge tone={CASE_PRIORITY_TONE[priority]}>{t_i18n(CASE_PRIORITY_LABEL[priority])}</ToneBadge>;
}

/**
 * The "to validate" marker of a case whose running version OpenCTI cannot
 * place (#2004): the case keeps its members, priority and SLA; the version is
 * validated first. Neutral, so it never reads as a priority or a state. The
 * reason is the DS tooltip, on hover and on keyboard focus, never the native
 * title (UX round 1 B1 on #2007). Only while the case is open: a closed case
 * (mitigated and watching, resolved, accepted risk) is not worked, so it is
 * never "to validate" (#2731).
 */
export function CaseToValidateChip({ unverified, state }: { unverified?: boolean; state: CtemCaseState }) {
  const { t_i18n } = useFormatter();
  const tabIndex = useTriggerTabIndex();
  if (!unverified || isClosedCaseState(state)) return null;
  return (
    <Tip content={t_i18n("Running version not verified: validate it before acting on the case.")}>
      <span tabIndex={tabIndex} className={`inline-flex shrink-0 ${TIP_WRAP_FOCUS_RING}`} data-testid="ctem-case-to-validate">
        <ToneBadge tone="neutral">{t_i18n("To validate")}</ToneBadge>
      </span>
    </Tip>
  );
}

/**
 * What one product's failed read means, in plain words (#1852), by the reason
 * the API sends in `details_unavailable_reasons`. Never says the reader lacks
 * access: a rejected token or a missing connection is the platform's to fix.
 */
function reasonSentence(t_i18n: (key: string, values?: Record<string, string>) => string, reason: string | undefined, product: string): string | null {
  switch (reason) {
    case "rejected":
      return t_i18n("{product} rejected your sign-in token, so open exposures there may be missing.", { product });
    case "too_large":
      return t_i18n("{product} could not answer because the query was too large, so open exposures there may be missing.", { product });
    case "timeout":
      return t_i18n("{product} did not answer in time, so open exposures there may be missing.", { product });
    case "not_connected":
      return t_i18n("No {product} connection could be used for this read, so open exposures there may be missing.", { product });
    default:
      return null;
  }
}

/**
 * The sentence of an empty Cases list or board (#12139): "No open exposure"
 * is an all-clear only when every product answered the read. When the list
 * carries `details_unavailable`, the sentence names each product that could
 * not be read and why (#1852: `reasons`, one sentence per known reason; the
 * products with no known reason share the ICU plural sentence), and `unread`
 * lets the board draw a warning icon.
 */
export function useCasesEmptyLabel(
  detailsUnavailable: readonly string[] | undefined,
  reasons?: Readonly<Record<string, string>>,
): { label: string; unread: boolean } {
  const { t_i18n, intl } = useFormatter();
  const products = detailsUnavailable ?? [];
  if (products.length === 0) return { label: t_i18n("No open exposure on your software"), unread: false };
  // The API sends product ids ("openaev"): show their display names.
  const name = (p: string) => CTEM_PRODUCT_INFO[p]?.name ?? p;
  const sentences: string[] = [];
  const unexplained: string[] = [];
  for (const p of products) {
    const sentence = reasonSentence(t_i18n, reasons?.[p], name(p));
    if (sentence) sentences.push(sentence);
    else unexplained.push(name(p));
  }
  if (unexplained.length > 0) {
    sentences.push(
      t_i18n(
        "{count, plural, one {{products} could not be read, so open exposures there may be missing.} other {{products} could not be read, so open exposures there may be missing.}}",
        { products: formatList(unexplained, intl.locale), count: unexplained.length },
      ),
    );
  }
  return { label: sentences.join(" "), unread: true };
}

/**
 * A team owning a case (#2577; alone since #5271): the DS users icon and the team name on one
 * line, cut with an ellipsis, under ONE tooltip that names the team in full and says what a team
 * owner means (UX r1 B1 on #2587: no TruncatedText tooltip inside the Tip).
 */
function CaseOwnerTeam({ name }: { name: string }) {
  const { t_i18n } = useFormatter();
  const tabIndex = useTriggerTabIndex();
  return (
    <Tip content={t_i18n("{team}: the team owns this case, every member sees it as theirs.", { team: name })}>
      <span
        tabIndex={tabIndex}
        className={`inline-flex min-w-0 max-w-full items-center gap-2 ${TIP_WRAP_FOCUS_RING}`}
        data-testid="ctem-case-owner-team"
      >
        <Icon name="users" size={16} className="shrink-0 text-default-secondary" aria-hidden />
        <span className="min-w-0 truncate">{name}</span>
      </span>
    </Tip>
  );
}

/**
 * The ONE owner of a case (#5271), on one line: a team (the DS users icon and its name) or a
 * person (the DS Avatar and their name), else "Unassigned" in secondary text. *team* wins: a case
 * a team owns has no person owner.
 */
export function CaseOwner({ name, team = null }: { name: string | null | undefined; team?: string | null }) {
  const { t_i18n } = useFormatter();
  if (team) return <CaseOwnerTeam name={team} />;
  if (!name) return <span className="text-default-secondary">{t_i18n("Unassigned")}</span>;
  return (
    <span className="flex min-w-0 items-center gap-2">
      <Avatar name={name} size="sm" />
      <TruncatedText text={name} />
    </span>
  );
}
