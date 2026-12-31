// SPDX-License-Identifier: Apache-2.0

/**
 * One check of a case (#7475), as its own block: who ran it, what it says, when, on what, and the page of its original
 * proof. The page comes from the server: a check without a reliable one, or whose platform the viewer cannot read,
 * draws no button.
 */
import { Icon, Link, type IconName } from "@filigran/design-system";
import { Link as RouterLink } from "react-router-dom";
import MarkdownText from "@/components/custom-dashboard/charts/MarkdownText";
import { Button } from "@/components/ui/button";
import { ProviderLogo } from "@/components/ui/provider-logo";
import { ToneBadge, type HotTone } from "@/components/ui/tone-badge";
import { TruncatedText } from "@/components/ui/truncated-text";
import type { CtemCaseCheckLink, CtemCaseSummary } from "@/hooks/api/useCtemCasesApi";
import { useFormatter } from "@/i18n";
import { safeExternalUrl } from "@/lib/utils";
import { CASE_FACT_ICON, CaseIcon } from "./case-icons";
import { BY_PERSON, CHECKS_SHOWN, checkLacked, isExposureProof } from "./case-validation";
import { CaseDetailsDisclosure } from "./CaseDetailsDisclosure";
import { caseDateOptions } from "./GateDecisionRecord";
import { validationProviderKey, validationProviderName } from "./validation-provider";
import { namedRunGroups, splitValidationNote, validationProgress, validationScopeLine } from "./validation-sample";

type Check = NonNullable<CtemCaseSummary["validations"]>[number];

/**
 * The result word of an initial exposure proof (#4802): the read that found the weakness before any fix,
 * never a re-test, so a failed proof reads as the exposure it confirms. @i18n-keys
 */
const EXPOSURE_RESULT_LABEL = {
  failed: "Exposure confirmed",
  pending: "Pending",
  inconclusive: "Inconclusive",
} as const;

/** The result word of a validation reference, translated where drawn. @i18n-keys */
const RESULT_LABEL = {
  passed: "Passed",
  not_exposed: "Not exposed",
  failed: "Failed",
  pending: "Pending",
  inconclusive: "Inconclusive",
} as const;

/** The badge word of a re-test whose platform never confirmed that it started (#6849). @i18n-keys */
const START_NOT_CONFIRMED = { label: "Start not confirmed" } as const;

const RESULT_TONE: Record<keyof typeof RESULT_LABEL, HotTone> = {
  passed: "green",
  not_exposed: "green",
  failed: "red",
  pending: "yellow",
  // A pass that proves nothing (#1692): no verdict colour.
  inconclusive: "neutral",
};

/**
 * The word of an inconclusive pass, with the result the check reported (#2466):
 * "clean but not proof" never reads like "failed" or "no data". @i18n-keys
 */
const REPORTED_INCONCLUSIVE_LABEL = {
  passed: "Passed, not conclusive",
  not_exposed: "Not exposed, not conclusive",
} as const;

/** The result a validation reference is drawn with: an exposure proof that is not conclusive confirms nothing (#6700). */
function shownResult<V extends { result: string; conclusive?: boolean | null; evidence_type?: string }>(v: V): V["result"] | "inconclusive" {
  return isExposureProof(v) && v.result === "failed" && v.conclusive === false ? "inconclusive" : v.result;
}

/** The badge word of a validation reference: the reported result kept on an inconclusive pass (#2466). */
function resultLabel(v: { result: string; reported_result?: string; evidence_type?: string; run?: { state?: string; reported?: string } | null }): string | null {
  if (validationProgress(v) === "unconfirmed") return START_NOT_CONFIRMED.label;
  // The platform itself answered "inconclusive" (#6849): nothing passed.
  if (v.result === "inconclusive" && v.run?.reported === "inconclusive") return RESULT_LABEL.inconclusive;
  if (isExposureProof(v) && v.result in EXPOSURE_RESULT_LABEL) return EXPOSURE_RESULT_LABEL[v.result as keyof typeof EXPOSURE_RESULT_LABEL];
  if (v.result === "inconclusive" && v.reported_result && v.reported_result in REPORTED_INCONCLUSIVE_LABEL) {
    return REPORTED_INCONCLUSIVE_LABEL[v.reported_result as keyof typeof REPORTED_INCONCLUSIVE_LABEL];
  }
  return v.result in RESULT_LABEL ? RESULT_LABEL[v.result as keyof typeof RESULT_LABEL] : null;
}

/**
 * The note of a validation run (#4805, change 9): a structured note (bold outcome, fact bullets) as safe markdown,
 * the outcome and three bullets shown, the rest behind Details; a plain note as it was typed, on one line.
 */
function ValidationNote({ note }: { note: string }) {
  const parts = splitValidationNote(note);
  if (!parts.structured) {
    return (
      <span className="min-w-0 text-default-secondary" data-testid="ctem-case-validation-note">
        <TruncatedText text={note} />
      </span>
    );
  }
  return (
    <div className="flex min-w-0 flex-col gap-1" data-testid="ctem-case-validation-note" data-structured="">
      <MarkdownText text={parts.head} className="[&_p]:my-0 [&_ul]:my-0" htmlAsText />
      {parts.rest && (
        <CaseDetailsDisclosure toggleTestId="ctem-case-validation-note-toggle" panelTestId="ctem-case-validation-note-details">
          <MarkdownText text={parts.rest} className="[&_p]:my-0 [&_ul]:my-0" htmlAsText testId="ctem-case-validation-note-rest" />
        </CaseDetailsDisclosure>
      )}
    </div>
  );
}

/** What a pass the case was reopened after still says (#7343): of no device, or not of some. @i18n-keys */
const BEFORE_REOPENING_HINT = {
  whole: "The case was reopened after this check, so it no longer proves the fix.",
  some: "The case was reopened for some of its devices after this check, so it no longer proves the fix on them.",
} as const;

/** What a person's own validation rests on, as they gave it: a link when it is a web address (#7345). */
function PersonReference({ reference }: { reference: string }) {
  const { t_i18n } = useFormatter();
  const href = safeExternalUrl(reference);
  const text = t_i18n("Reference: {ref}", { ref: reference });
  return (
    <span className="flex min-w-0" data-testid="ctem-case-validation-reference">
      {href ? (
        <Link href={href} external externalLabel={t_i18n("(opens in a new tab)")} className="break-all">
          {text}
        </Link>
      ) : (
        <TruncatedText text={text} />
      )}
    </span>
  );
}

/** The icon of each result, before its word (#1679, point 5). */
const RESULT_ICON: Record<keyof typeof RESULT_LABEL, IconName> = {
  passed: "circle-check",
  not_exposed: "shield-check",
  failed: "circle-x",
  pending: "clock",
  inconclusive: "circle-question-mark",
};

/**
 * The DS emblems of the modules a validation can come from; every other provider draws
 * its Integrations catalog logo, the generic integration glyph when it has none (#4603).
 */
const PROVIDER_ICON = { openaev: "custom/openaev", opencti: "custom/opencti" } as const;

/** The mark before a validation provider's name: the module emblem, else the catalog logo. */
function ValidationProviderMark({ provider }: { provider: string }) {
  const key = validationProviderKey(provider);
  if (key && key in PROVIDER_ICON) return <CaseIcon name={PROVIDER_ICON[key as keyof typeof PROVIDER_ICON]} />;
  return <ProviderLogo provider={key ?? provider} decorative className="h-4 w-4 shrink-0" />;
}

/** The button that opens the scenario of a check or of the case, naming what it opens (#2468, #7475). */
export function OpenScenarioButton({ href, platform, testId }: { href: string; platform: string; testId: string }) {
  const { t_i18n } = useFormatter();
  return <OpenButton href={href} label={t_i18n("Open scenario in {platform}", { platform: validationProviderName(platform) })} testId={testId} />;
}

function OpenButton({ href, label, testId }: { href: string; label: string; testId: string }) {
  const { t_i18n } = useFormatter();
  return (
    <Button variant="outline" size="sm" className="gap-1.5" asChild>
      <a href={href} target="_blank" rel="noopener noreferrer" data-testid={testId}>
        <Icon name="external-link" size={16} className="shrink-0" aria-hidden />
        {label}
        <span className="sr-only">{t_i18n("(opens in a new tab)")}</span>
      </a>
    </Button>
  );
}

/** The page one check opens: its proof, its device (never called the proof), or the agent run that read it. */
function CheckLink({ link }: { link: CtemCaseCheckLink }) {
  const { t_i18n } = useFormatter();
  if (link.opens === "run") {
    if (!link.url.startsWith("/operations/executions/")) return null;
    return (
      <Button variant="outline" size="sm" className="gap-1.5" asChild>
        <RouterLink to={link.url} data-testid="ctem-case-validation-open-run">
          <CaseIcon name="bot" />
          {t_i18n("Read by an agent")}
        </RouterLink>
      </Button>
    );
  }
  const href = safeExternalUrl(link.url);
  if (!href) return null;
  if (link.opens === "device") return <OpenButton href={href} label={t_i18n("Open device")} testId="ctem-case-validation-open-device" />;
  if (link.type === "scenario") return <OpenScenarioButton href={href} platform={link.platform} testId="ctem-case-validation-open" />;
  return <OpenButton href={href} label={t_i18n("Open in {platform}", { platform: validationProviderName(link.platform) })} testId="ctem-case-validation-open" />;
}

/** The checks of one step, newest first, each its own block; the ones past the first few fold. */
export function CaseChecks({ checks, label, remediationKind }: { checks: readonly Check[]; label: string; remediationKind?: string | null }) {
  const { t_i18n } = useFormatter();
  const older = checks.slice(CHECKS_SHOWN);
  const list = (rows: readonly Check[]) => (
    <ul className="flex min-w-0 flex-col gap-2" aria-label={label}>
      {rows.map((v, index) => (
        <CaseCheck key={`${v.at}-${index}`} v={v} remediationKind={remediationKind} />
      ))}
    </ul>
  );
  return (
    <>
      {list(checks.slice(0, CHECKS_SHOWN))}
      {older.length > 0 && (
        <CaseDetailsDisclosure
          label={t_i18n("{count, plural, one {Show # older check} other {Show # older checks}}", { count: older.length })}
          hideLabel={t_i18n("Hide older checks")}
          toggleTestId="ctem-case-validation-older-toggle"
        >
          {list(older)}
        </CaseDetailsDisclosure>
      )}
    </>
  );
}

function CaseCheck({ v, remediationKind }: { v: Check; remediationKind?: string | null }) {
  const { t_i18n, intl } = useFormatter();
  const byPerson = v.provider === BY_PERSON;
  const result = shownResult(v);
  const label = resultLabel({ ...v, result });
  const lacked = checkLacked(v, remediationKind);
  const scopeLine = validationScopeLine(v, t_i18n, validationProgress(v));
  // A group the run names only by its raw id reads nothing: never a UUID on the page (#4805).
  const order = namedRunGroups(v.run_order);
  const overruled = v.before_reopening ? (v.before_reopening.devices?.length ? "some" : "whole") : null;
  // Older than the last reopening, whatever its result (#7475): no verdict colour, it says nothing of now.
  const past = v.earlier || overruled === "whole";
  return (
    <li className="flex min-w-0 flex-col gap-2 rounded-sm border border-elevation-subtle-soft p-3" data-testid="ctem-case-validation-run">
      <span className="flex flex-wrap items-center gap-x-2 gap-y-1">
        <span className="inline-flex items-center gap-1.5 font-medium" data-testid="ctem-case-validation-provider">
          {byPerson ? <CaseIcon name="user" /> : <ValidationProviderMark provider={v.provider} />}
          {byPerson ? t_i18n("Recorded by a person") : validationProviderName(v.provider)}
        </span>
        {v.earlier && v.step === "exposure" && isExposureProof(v) && (
          <span className="text-default-secondary" data-testid="ctem-case-validation-kind">
            {t_i18n("Exposure proof")}
          </span>
        )}
        {label ? (
          <ToneBadge
            tone={past ? "neutral" : RESULT_TONE[result as keyof typeof RESULT_LABEL]}
            icon={<CaseIcon name={validationProgress(v) === "unconfirmed" ? "triangle-alert" : RESULT_ICON[result as keyof typeof RESULT_LABEL]} />}
            data-testid="ctem-case-validation-result"
          >
            {t_i18n(label)}
          </ToneBadge>
        ) : (
          <ToneBadge tone="neutral" icon={<CaseIcon name={RESULT_ICON.inconclusive} />} data-testid="ctem-case-validation-result">
            {v.result}
          </ToneBadge>
        )}
        {overruled && !v.earlier && (
          <span className="text-default-secondary" data-testid="ctem-case-validation-before-reopening">
            {t_i18n("Before the reopening")}
          </span>
        )}
        {v.at && <span className="ml-auto whitespace-nowrap text-default-secondary">{intl.formatDate(v.at, caseDateOptions(v.at))}</span>}
      </span>
      {scopeLine && (
        <span className="inline-flex min-w-0 items-center gap-1.5" data-testid="ctem-case-validation-scope">
          <CaseIcon name="server" />
          <TruncatedText text={scopeLine} />
        </span>
      )}
      {byPerson && v.ref && <PersonReference reference={v.ref} />}
      {v.note && <ValidationNote note={v.note} />}
      {overruled && (
        <span className="text-default-secondary" data-testid="ctem-case-validation-reopened-hint">
          {t_i18n(BEFORE_REOPENING_HINT[overruled])}
        </span>
      )}
      {lacked && (
        <span className="text-default-secondary" data-testid="ctem-case-validation-hint">
          {lacked === "control"
            ? t_i18n("No control host is recorded as answering, so this check does not prove that the port is closed.")
            : byPerson
              ? t_i18n("A passing test does not show that the fix is installed.")
              : t_i18n("To make it conclusive, run a check that reads the running version on the asset: an authenticated scan or an agent.")}
        </span>
      )}
      {order.length > 0 && (
        <span className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1">
          <span className="inline-flex items-center gap-1.5 text-default-secondary">
            <CaseIcon name={CASE_FACT_ICON.order} />
            {t_i18n("Run order")}
          </span>
          <ol className="flex min-w-0 flex-wrap items-center gap-1.5" aria-label={t_i18n("Run order")} data-testid="ctem-case-validation-order">
            {order.map((group, step) => (
              <li key={`${group}-${step}`} className="min-w-0">
                {/* A cut group name is named whole by the shared tooltip, keyboard included (UX round 1 on #1708, B4). */}
                <ToneBadge tone="neutral" className="max-w-full">
                  <TruncatedText text={t_i18n("{step}. {group}", { step: step + 1, group })} />
                </ToneBadge>
              </li>
            ))}
          </ol>
        </span>
      )}
      {(v.link || v.device_link) && (
        <span className="flex min-w-0 flex-wrap items-center gap-2">
          {v.link && <CheckLink link={v.link} />}
          {v.device_link && <CheckLink link={v.device_link} />}
        </span>
      )}
      {v.restricted && (
        <span className="text-default-secondary" data-testid="ctem-case-validation-restricted">
          {t_i18n("You cannot read {platform}, so the record of this check is not shown.", { platform: validationProviderName(v.provider) })}
        </span>
      )}
    </li>
  );
}
