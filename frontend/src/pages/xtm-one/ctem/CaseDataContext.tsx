// SPDX-License-Identifier: Apache-2.0

/**
 * "Data context" on a post-quantum case page (#3879): how long the data behind
 * each asset group of the case must stay confidential, suggested from the
 * labels a data-security platform (Microsoft Purview) puts on the data stores,
 * with the stores and labels behind each value. The owner checks or changes the
 * values and confirms: only then are they written to the case's OpenCRQ
 * harvest now, decrypt later scenario, which prices the case and orders the
 * post-quantum cases. Data stores that map to no asset are listed, never
 * guessed. Drawn on cryptography migration cases only.
 */
import { useState } from "react";
import { Chip } from "@filigran/design-system";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { SettingsField, SettingsFieldGrid, settingsFieldHintId, settingsFieldLabelId } from "@/components/ui/settings-form";
import { TruncatedText } from "@/components/ui/truncated-text";
import {
  useConfirmCtemCaseDataContext,
  useSuggestCtemCaseDataContext,
  type CtemCaseDataContext,
  type CtemDataContextConfirmedGroup,
  type CtemDataContextGroupSuggestion,
  type CtemDataContextSuggestion,
} from "@/hooks/api/useCtemCasesApi";
import { useFormatter } from "@/i18n";
import { CASE_SECTION_ICON, CaseCardTitleText, CaseEmptyLine, CaseIcon } from "./case-icons";

/** The remediation kind whose cases price harvest now, decrypt later (backend ctem_data_context_loop.APPLIES_TO). */
const DATA_CONTEXT_KIND = "migrate_cryptography";

/** The longest lifetime or horizon a value may take, in years (backend ctem_data_context.MAX_YEARS). */
const MAX_YEARS = 100;

/** Where a suggested lifetime comes from. @i18n-keys */
const LIFETIME_SOURCE_LABEL = {
  retention: "From a retention label",
  default: "Default for its classification",
  none: "No label sets a lifetime",
} as const;

/** What matched a data store to the assets. @i18n-keys */
const MATCHED_ON_LABEL = {
  cloud_resource_id: "Matched on the cloud resource id",
  fqdn: "Matched on the host name (FQDN)",
  hostname: "Matched on the host name",
  name: "Matched on the resource name",
} as const;

/** The outcome of a suggestion that recorded nothing, drawn inline. @i18n-keys */
const SUGGEST_OUTCOME_LABEL = {
  no_provider: "No data-security platform is connected: the lifetime stays as entered in OpenCRQ.",
  not_applicable: "Only a cryptography migration case takes a data context.",
  error: "The data-security platform could not be read. Try again.",
} as const;

type SuggestOutcome = keyof typeof SUGGEST_OUTCOME_LABEL;

/** A value typed by the owner, as years in range, or null when empty or out of range. */
export function parseYears(raw: string): number | null {
  const text = raw.trim();
  if (!text) return null;
  const years = Number(text);
  return Number.isFinite(years) && years >= 0 && years <= MAX_YEARS ? years : null;
}

/** The groups the owner confirms: every group whose lifetime is set; a group left empty is left out. */
export function confirmedGroups(
  groups: Record<string, CtemDataContextGroupSuggestion>,
  values: Record<string, { lifetime: string; horizon: string }>,
): { groups: CtemDataContextConfirmedGroup[]; invalid: string[] } {
  const out: CtemDataContextConfirmedGroup[] = [];
  const invalid: string[] = [];
  for (const [id, group] of Object.entries(groups)) {
    const value = values[id] ?? { lifetime: "", horizon: "" };
    if (!value.lifetime.trim()) continue;
    const lifetime = parseYears(value.lifetime);
    const horizon = parseYears(value.horizon);
    if (lifetime == null || horizon == null) {
      invalid.push(id);
      continue;
    }
    out.push({ group_id: id, sensitivity_lifetime_years: lifetime, decryption_horizon_years: horizon, classification: group.classification });
  }
  return { groups: out, invalid };
}

/** The localized reason of a refused confirmation, by its status (never the raw backend detail). */
export function confirmRefusal(error: unknown, t_i18n: (id: string) => string): string {
  const status = (error as { status?: number } | null)?.status;
  if (status === 422) return t_i18n("The case links no single OpenCRQ harvest now, decrypt later scenario: link one in OpenCRQ, then confirm.");
  if (status === 502) return t_i18n("OpenCRQ refused the write: nothing was confirmed. Try again.");
  return t_i18n("The data context could not be confirmed. Try again.");
}

function initialValues(groups: Record<string, CtemDataContextGroupSuggestion>): Record<string, { lifetime: string; horizon: string }> {
  return Object.fromEntries(
    Object.entries(groups).map(([id, g]) => [
      id,
      { lifetime: g.sensitivity_lifetime_years == null ? "" : String(g.sensitivity_lifetime_years), horizon: String(g.decryption_horizon_years ?? 8) },
    ]),
  );
}

function GroupEvidence({ id, group }: { id: string; group: CtemDataContextGroupSuggestion }) {
  const { t_i18n } = useFormatter();
  const [open, setOpen] = useState(false);
  const listId = `ctem-case-data-context-evidence-${id}`;
  return (
    <div className="flex flex-col gap-2">
      <Button
        type="button"
        variant="ghost"
        size="sm"
        className="h-9 self-start px-0 text-accent"
        aria-expanded={open}
        aria-controls={listId}
        onClick={() => setOpen((o) => !o)}
        data-testid="ctem-case-data-context-evidence-toggle"
      >
        {open
          ? t_i18n("Hide the data behind it")
          : t_i18n("{count, plural, one {Show the data store behind it} other {Show the # data stores behind it}}", { count: group.evidence.length })}
      </Button>
      {open && (
        <ul id={listId} className="flex flex-col gap-2" data-testid="ctem-case-data-context-evidence">
          {group.evidence.map((e, i) => (
            <li key={`${e.store_id ?? e.store}-${i}`} className="flex min-w-0 flex-col gap-1 content-base">
              <span className="flex min-w-0 flex-wrap items-baseline gap-x-2">
                <TruncatedText text={e.store} className="font-medium" />
                <span className="text-default-secondary">{t_i18n(MATCHED_ON_LABEL[e.matched_on as keyof typeof MATCHED_ON_LABEL] ?? MATCHED_ON_LABEL.name)}</span>
              </span>
              {e.assets.length > 0 && (
                <span className="text-default-secondary">{t_i18n("Assets: {names}", { names: e.assets.join(", ") })}</span>
              )}
              {e.labels.length > 0 && (
                <span className="flex flex-wrap items-center gap-1">
                  {e.labels.map((l) => (
                    <Chip key={`${l.kind}:${l.name}`} label={l.name} className="shrink-0" />
                  ))}
                </span>
              )}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

function SuggestionForm({ caseId, suggestion }: { caseId: string; suggestion: CtemDataContextSuggestion }) {
  const { t_i18n } = useFormatter();
  const confirm = useConfirmCtemCaseDataContext(caseId);
  const [values, setValues] = useState(() => initialValues(suggestion.groups));
  const entries = Object.entries(suggestion.groups);
  const { groups, invalid } = confirmedGroups(suggestion.groups, values);
  const error = confirm.error ? confirmRefusal(confirm.error, t_i18n) : null;
  const set = (id: string, key: "lifetime" | "horizon", value: string) => setValues((v) => ({ ...v, [id]: { ...(v[id] ?? { lifetime: "", horizon: "" }), [key]: value } }));

  return (
    <div className="flex flex-col gap-4">
      <ul className="flex flex-col gap-4">
        {entries.map(([id, group]) => {
          const lifetimeId = `ctem-case-data-context-lifetime-${id}`;
          const horizonId = `ctem-case-data-context-horizon-${id}`;
          const value = values[id] ?? { lifetime: "", horizon: "" };
          const lifetimeBad = value.lifetime.trim() !== "" && parseYears(value.lifetime) == null;
          const horizonBad = parseYears(value.horizon) == null;
          const source = group.lifetime_source ?? "none";
          return (
            <li key={id} className="flex min-w-0 flex-col gap-3 rounded-sm border border-elevation-subtle-soft p-3" data-testid="ctem-case-data-context-group">
              <span className="flex min-w-0 flex-wrap items-center gap-2">
                <TruncatedText text={group.group_name || id} className="font-medium" />
                {group.classification ? (
                  <span className="inline-flex" data-testid="ctem-case-data-context-classification">
                    <Chip label={group.classification} className="shrink-0" />
                  </span>
                ) : (
                  <span className="text-default-secondary">{t_i18n("No sensitivity label")}</span>
                )}
              </span>
              <SettingsFieldGrid>
                <SettingsField
                  id={lifetimeId}
                  label={t_i18n("Sensitivity lifetime (years)")}
                  helper={`${t_i18n(LIFETIME_SOURCE_LABEL[source])}. ${t_i18n("Empty: this group is left out of the confirmation.")}`}
                  error={lifetimeBad ? t_i18n("Enter a number of years between 0 and 100.") : undefined}
                  info={t_i18n("How long the data behind this group must stay confidential, in years, for example 10. The longest lifetime of the confirmed groups is written to the OpenCRQ scenario.")}
                >
                  <Input
                    id={lifetimeId}
                    type="number"
                    inputMode="decimal"
                    min={0}
                    max={MAX_YEARS}
                    value={value.lifetime}
                    aria-labelledby={settingsFieldLabelId(lifetimeId)}
                    aria-invalid={lifetimeBad ? true : undefined}
                    aria-describedby={settingsFieldHintId(lifetimeId)}
                    onChange={(e) => set(id, "lifetime", e.target.value)}
                    disabled={confirm.isPending}
                    data-testid="ctem-case-data-context-lifetime"
                  />
                </SettingsField>
                <SettingsField
                  id={horizonId}
                  label={t_i18n("Decryption horizon (years)")}
                  helper={t_i18n("When a quantum computer could decrypt today's traffic, in years from now.")}
                  error={horizonBad ? t_i18n("Enter a number of years between 0 and 100.") : undefined}
                  info={t_i18n("The years until harvested traffic could be decrypted, for example 8. The shortest horizon of the confirmed groups is written to the OpenCRQ scenario.")}
                >
                  <Input
                    id={horizonId}
                    type="number"
                    inputMode="decimal"
                    min={0}
                    max={MAX_YEARS}
                    value={value.horizon}
                    aria-labelledby={settingsFieldLabelId(horizonId)}
                    aria-invalid={horizonBad ? true : undefined}
                    aria-describedby={settingsFieldHintId(horizonId)}
                    onChange={(e) => set(id, "horizon", e.target.value)}
                    disabled={confirm.isPending}
                    data-testid="ctem-case-data-context-horizon"
                  />
                </SettingsField>
              </SettingsFieldGrid>
              {group.evidence.length > 0 && <GroupEvidence id={id} group={group} />}
            </li>
          );
        })}
      </ul>
      <div className="flex flex-col items-end gap-1">
        <Button
          type="button"
          disabled={confirm.isPending || groups.length === 0 || invalid.length > 0}
          aria-busy={confirm.isPending ? true : undefined}
          onClick={() => confirm.mutate({ groups })}
          data-testid="ctem-case-data-context-confirm"
        >
          {t_i18n("Confirm and price in OpenCRQ")}
        </Button>
        {error && (
          <p role="alert" className="content-compact text-feedback-error-primary" data-testid="ctem-case-data-context-confirm-error">
            {error}
          </p>
        )}
      </div>
    </div>
  );
}

export function CaseDataContext({ caseId, remediationKind, dataContext }: { caseId: string; remediationKind: string; dataContext: CtemCaseDataContext | null | undefined }) {
  const { t_i18n, intl } = useFormatter();
  const suggest = useSuggestCtemCaseDataContext(caseId);
  if (remediationKind !== DATA_CONTEXT_KIND) return null;

  const suggestion = dataContext?.suggestion ?? null;
  const confirmation = dataContext?.confirmation ?? null;
  const outcome = suggest.data && suggest.data.status in SUGGEST_OUTCOME_LABEL ? (suggest.data.status as SuggestOutcome) : suggest.error ? "error" : null;
  const groupCount = suggestion ? Object.keys(suggestion.groups).length : 0;
  const years = (n: number) => t_i18n("{count, plural, one {# year} other {# years}}", { count: n });

  return (
    <Card data-testid="ctem-case-data-context">
      <CardHeader>
        <CardTitle>
          <CaseCardTitleText icon={CASE_SECTION_ICON.data_context}>{t_i18n("Data context")}</CaseCardTitleText>
        </CardTitle>
      </CardHeader>
      <CardContent className="content-base flex flex-col gap-4">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <p className="min-w-0 flex-1 text-default-secondary">
            {t_i18n("How long the data behind each asset group must stay confidential, read from the data-security labels. Nothing reaches OpenCRQ before you confirm.")}
          </p>
          <Button
            type="button"
            variant="secondary"
            className="shrink-0"
            disabled={suggest.isPending}
            aria-busy={suggest.isPending ? true : undefined}
            onClick={() => suggest.mutate()}
            data-testid="ctem-case-data-context-suggest"
          >
            {suggestion ? t_i18n("Read the labels again") : t_i18n("Suggest from data labels")}
          </Button>
        </div>

        {outcome && (
          <p className="text-default-secondary" role="status" data-testid={`ctem-case-data-context-${outcome}`}>
            {t_i18n(SUGGEST_OUTCOME_LABEL[outcome])}
          </p>
        )}

        {confirmation && (
          <p className="flex items-center gap-2" data-testid="ctem-case-data-context-confirmed">
            <CaseIcon name="circle-check" className="text-default-secondary" />
            <span className="min-w-0">
              {confirmation.at
                ? t_i18n("Confirmed on {date}: OpenCRQ prices {lifetime} of sensitivity against a decryption horizon of {horizon}.", {
                    date: intl.formatDate(confirmation.at, { dateStyle: "medium" }),
                    lifetime: years(confirmation.inputs.sensitivity_lifetime_years),
                    horizon: years(confirmation.inputs.decryption_horizon_years),
                  })
                : t_i18n("Confirmed: OpenCRQ prices {lifetime} of sensitivity against a decryption horizon of {horizon}.", {
                    lifetime: years(confirmation.inputs.sensitivity_lifetime_years),
                    horizon: years(confirmation.inputs.decryption_horizon_years),
                  })}
            </span>
          </p>
        )}

        {suggestion?.warning && (
          <p className="text-default-secondary" data-testid="ctem-case-data-context-warning">
            {t_i18n("Part of the data-security platform could not be read: the suggestion may miss data stores.")}
          </p>
        )}

        {suggestion && groupCount > 0 && <SuggestionForm key={suggestion.at ?? suggestion.read_at ?? "suggestion"} caseId={caseId} suggestion={suggestion} />}

        {suggestion && groupCount === 0 && (
          <CaseEmptyLine icon={CASE_SECTION_ICON.data_context} testId="ctem-case-data-context-nothing-mapped">
            {t_i18n("No labelled data store maps to an asset of this case.")}
          </CaseEmptyLine>
        )}

        {suggestion && suggestion.not_mapped.length > 0 && (
          <div className="flex flex-col gap-2" data-testid="ctem-case-data-context-not-mapped">
            <span className="font-medium">
              {t_i18n("{count, plural, one {# data store not mapped} other {# data stores not mapped}}", { count: suggestion.not_mapped.length })}
            </span>
            <ul className="flex flex-col gap-1">
              {suggestion.not_mapped.map((s, i) => (
                <li key={`${s.store_id ?? s.store}-${i}`} className="flex min-w-0 flex-wrap items-center gap-2">
                  <TruncatedText text={s.store} />
                  {s.labels.length > 0 ? (
                    s.labels.map((l) => <Chip key={l} label={l} className="shrink-0" />)
                  ) : (
                    <span className="text-default-secondary">{t_i18n("No label")}</span>
                  )}
                </li>
              ))}
            </ul>
          </div>
        )}
      </CardContent>
    </Card>
  );
}
