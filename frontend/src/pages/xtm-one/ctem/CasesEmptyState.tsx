// SPDX-License-Identifier: Apache-2.0

/**
 * The empty Cases list and board (#7336): "No open case", then one neutral line that says what keeps the signals out
 * of a case, with one link to act (`held-signals.ts`). A case comes from any kind of exposure, so nothing here speaks
 * of software or vulnerabilities. The counts are read only when an empty list is drawn, never with a list of cases.
 */
import { Icon } from "@filigran/design-system";
import { Link } from "react-router-dom";

import { useCtemSignalCounts } from "@/hooks/api/useCtemSignalsApi";
import { useAuth } from "@/hooks/useAuth";
import { useFormatter } from "@/i18n";
import { BUTTON_ROLE_FOCUS_RING } from "@/lib/button-role";
import { exactCount, formatCount } from "@/lib/number-format";
import { cn } from "@/lib/utils";

import { signalsGuidance, signalsWaiting, type SignalsGuidance } from "./held-signals";
import { ExactSentence } from "./loop/ExactSentence";

/** What each line says: `{shown}` is the count drawn, compact or exact; `count` only picks the plural. @i18n-keys */
const SENTENCE = {
  criticality_unknown:
    "{count, plural, one {{shown} signal is on the watchlist because the criticality of its asset is unknown.} other {{shown} signals are on the watchlist because the criticality of their assets is unknown.}}",
  below_severity_floor:
    "{count, plural, one {{shown} signal is on the watchlist because its severity is below your exposure policy.} other {{shown} signals are on the watchlist because their severity is below your exposure policy.}}",
  below_scope_threshold:
    "{count, plural, one {{shown} signal is on the watchlist because the criticality of its asset is below your scope threshold.} other {{shown} signals are on the watchlist because the criticality of their assets is below your scope threshold.}}",
  policy:
    "{count, plural, one {{shown} signal is on the watchlist because of a rule of your exposure policy.} other {{shown} signals are on the watchlist because of a rule of your exposure policy.}}",
  watchlist: "{count, plural, one {{shown} signal is on the watchlist.} other {{shown} signals are on the watchlist.}}",
  unmatched: "{count, plural, one {{shown} signal is unmatched.} other {{shown} signals are unmatched.}}",
  no_signal: "No signal received yet.",
} as const satisfies Record<SignalsGuidance["kind"], string>;

/** The link of each line. @i18n-keys */
const ACTION = {
  criticality_unknown: "Set asset criticality",
  below_severity_floor: "Open the exposure policy",
  below_scope_threshold: "Open the exposure policy",
  policy: "Open the exposure policy",
  watchlist: "Show the watchlist",
  unmatched: "Show the unmatched signals",
  no_signal: "Connect a source",
} as const satisfies Record<SignalsGuidance["kind"], string>;

/** The link of a line whose action is an administrator's, for anyone else. @i18n-keys */
const READER_ACTION = {
  criticality_unknown: "Show these assets",
  no_signal: "Show the signal sources",
} as const;
const READER_ACTIONS: Partial<Record<SignalsGuidance["kind"], string>> = READER_ACTION;

function useSignalsGuidance(): { guidance: SignalsGuidance | null; clear: boolean } {
  const { data } = useCtemSignalCounts(["state", "reason_code"], undefined, { poll: false });
  if (!data?.rows) return { guidance: null, clear: false };
  const guidance = signalsGuidance(data.rows);
  return { guidance, clear: guidance === null && !signalsWaiting(data.rows) };
}

function GuidanceLine({ guidance }: { guidance: SignalsGuidance }) {
  const { t_i18n, intl } = useFormatter();
  const { isAdmin } = useAuth();
  const { kind, count, href } = guidance;
  const action = isAdmin ? ACTION[kind] : (READER_ACTIONS[kind] ?? ACTION[kind]);
  const say = (shown: string) => t_i18n(SENTENCE[kind], { count, shown });
  return (
    <p className="content-compact text-default-secondary" data-testid="ctem-cases-empty-guidance">
      <ExactSentence text={say(formatCount(intl.locale, count))} exact={say(exactCount(intl.locale, count))} />{" "}
      <Link to={href} className={cn("font-medium text-accent hover:underline", BUTTON_ROLE_FOCUS_RING)}>
        {t_i18n(action)}
      </Link>
    </p>
  );
}

/** The empty Cases list when every product answered and case opening is on. */
export function CasesEmptyState({ label }: { label: string }) {
  const { guidance } = useSignalsGuidance();
  return (
    <div className="space-y-1 px-4 py-10 text-center content-compact text-default-secondary" data-testid="ctem-cases-empty">
      <p>{label}</p>
      {guidance && <GuidanceLine guidance={guidance} />}
    </div>
  );
}

/** The empty board: the green mark only when signals were received and none is held or waiting. */
export function CasesBoardEmptyState({ label }: { label: string }) {
  const { guidance, clear } = useSignalsGuidance();
  return (
    <div className="space-y-1">
      <p className="flex items-center gap-2 content-base text-default-secondary" data-testid="ctem-cases-board-empty">
        {clear && <Icon name="circle-check" size={16} className="shrink-0 text-feedback-success-primary" aria-hidden />}
        {label}
      </p>
      {guidance && <GuidanceLine guidance={guidance} />}
    </div>
  );
}
