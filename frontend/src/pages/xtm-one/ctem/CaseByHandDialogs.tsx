// SPDX-License-Identifier: Apache-2.0

/**
 * What a person writes on an open case from its page (#7345): a note, the fixed version, a move to a decision or to
 * validation, a validation result, a dismissal. Each goes through the case's own routes (`PATCH /ctem-cases/{id}`,
 * `POST /ctem-cases/{id}/validations`) and their state rules; which one a state takes is `case-actions.ts`.
 */
import { useState } from "react";
import { Radio, RadioGroup, Textarea } from "@filigran/design-system";
import { Button } from "@/components/ui/button";
import { Dialog, DialogBody, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { SettingsField, focusFirstInvalidField, settingsFieldHintId, settingsFieldLabelId } from "@/components/ui/settings-form";
import { useToast } from "@/components/ui/toast";
import {
  useRecordCtemCaseValidation,
  useUpdateCtemCase,
  type CtemCaseDetail,
  type CtemCaseFixRefused,
  type CtemCaseUpdate,
  type CtemCaseValidationInput,
} from "@/hooks/api/useCtemCasesApi";
import { useFormatter } from "@/i18n";
import { caseActionDef, isByHandAction, type ByHandAction, type CaseActionId } from "./case-actions";
import { BY_PERSON } from "./case-validation";

/** The remediation kinds a passing test never closes (backend `VERSION_REMEDIATIONS`). */
const CLOSED_BY_VERSION: ReadonlySet<string> = new Set(["patch", "upgrade"]);

export type ValidationAnswer = "installed" | "tested" | "exposed";

/** The validation the API takes for what a person says they checked (pure). */
export function validationBody(answer: ValidationAnswer, ref: string, note: string): CtemCaseValidationInput {
  return {
    provider: BY_PERSON,
    kind: "manual",
    ref: ref.trim(),
    result: answer === "exposed" ? "failed" : "passed",
    evidence_type: answer === "installed" ? "remediation" : "validation",
    note: note.trim() || undefined,
  };
}

/** What a recorded validation did to the case, in words. @i18n-keys */
const OUTCOME = {
  resolved: "The case is resolved.",
  test: "The case stays open: a passing test does not show that the fix is installed.",
  remediating: "The case is in remediation.",
  open: "The case stays open.",
} as const;

/** Which of these the case read after the write says (pure). */
export function validationOutcome(answer: ValidationAnswer, after: Pick<CtemCaseDetail, "state" | "remediation_kind">): (typeof OUTCOME)[keyof typeof OUTCOME] {
  if (after.state === "resolved") return OUTCOME.resolved;
  if (answer === "tested" && CLOSED_BY_VERSION.has(after.remediation_kind)) return OUTCOME.test;
  return after.state === "remediating" ? OUTCOME.remediating : OUTCOME.open;
}

/** Why the fixed version was refused, in words, by the code the API answers (`person_fix`). @i18n-keys */
const FIX_REFUSED = {
  invalid_version: "Enter a version number, for example 1.27.4.",
  named_by_source: "A connected source already names the fixed version: {version}.",
  limit: "The case cannot hold another fixed version for this product.",
  closed: "The case changed since you opened this form. Reload the page.",
  not_by_version: "The case changed since you opened this form. Reload the page.",
} as const satisfies Record<CtemCaseFixRefused["code"], string>;

/** The refusal of a fixed version the API answered with a code, null for any other error (pure). */
function fixRefused(err: Error): CtemCaseFixRefused | null {
  const detail = (err as { detail?: unknown }).detail as Partial<CtemCaseFixRefused> | null | undefined;
  return detail?.code && detail.code in FIX_REFUSED ? (detail as CtemCaseFixRefused) : null;
}

interface Form {
  text: string;
  product: string;
  version: string;
  source: string;
  answer: ValidationAnswer;
}

const EMPTY: Form = { text: "", product: "", version: "", source: "", answer: "installed" };

export function useCaseByHandDialogs(kase: CtemCaseDetail | undefined, caseId: string) {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const update = useUpdateCtemCase(caseId, { drawsErrors: true });
  const validate = useRecordCtemCaseValidation(caseId);
  const [action, setAction] = useState<ByHandAction | null>(null);
  const [form, setForm] = useState<Form>(EMPTY);
  const [formError, setFormError] = useState<string | null>(null);
  /** The refusal of the fixed version, on its own field. */
  const [versionError, setVersionError] = useState<string | null>(null);
  const set = (change: Partial<Form>) => setForm((held) => ({ ...held, ...change }));

  /** Open the dialog of *next*; false when it is not one of these actions. */
  const open = (next: CaseActionId): boolean => {
    if (!isByHandAction(next)) return false;
    setForm({ ...EMPTY, product: kase?.product_label ?? "" });
    setFormError(null);
    setVersionError(null);
    setAction(next);
    return true;
  };

  const pending = update.isPending || validate.isPending;
  const byVersion = CLOSED_BY_VERSION.has(kase?.remediation_kind ?? "");
  const onError = (err: Error) => {
    const refused = fixRefused(err);
    if (!refused) return setFormError(err.message);
    setVersionError(t_i18n(FIX_REFUSED[refused.code], { version: refused.fix ?? "" }));
    focusFirstInvalidField(["case-hand-version"]);
  };
  const write = (body: CtemCaseUpdate) =>
    update.mutate(body, {
      onSuccess: () => {
        setAction(null);
        toast({ title: t_i18n("Case updated"), variant: "success" });
      },
      onError,
    });

  const confirm = () => {
    setFormError(null);
    setVersionError(null);
    const text = form.text.trim();
    if (action === "note") write({ note: text });
    else if (action === "wait") write({ state: "waiting_decision", reason: text });
    else if (action === "validating") write({ state: "validating" });
    else if (action === "dismiss") write({ state: "resolved", resolution_kind: "dismissed", reason: text });
    else if (action === "fix") write({ fixed_version: form.version.trim(), fixed_version_product: form.product.trim(), fixed_version_source: form.source.trim() });
    else if (action === "validation")
      validate.mutate(validationBody(form.answer, form.source, form.text), {
        onSuccess: (after) => {
          setAction(null);
          toast({ title: t_i18n("Validation recorded"), description: t_i18n(validationOutcome(form.answer, after)), variant: "success" });
        },
        onError,
      });
  };

  const complete =
    action === "validating" ||
    (action === "fix" && Boolean(form.version.trim() && form.product.trim() && form.source.trim())) ||
    (action === "validation" && Boolean(form.source.trim())) ||
    ((action === "note" || action === "wait" || action === "dismiss") && Boolean(form.text.trim()));

  // What a failed check does by state (backend `case_status.after_validation`, `reopen_target`).
  const exposedText =
    kase?.state === "validating"
      ? t_i18n("The case stays open and goes back to remediation.")
      : kase?.state === "mitigated_watching"
        ? t_i18n("The case opens again.")
        : t_i18n(OUTCOME.open);

  const line = (id: string, value: string, change: (value: string) => void, maxLength: number, hinted = false) => (
    <Input
      id={id}
      aria-labelledby={settingsFieldLabelId(id)}
      aria-describedby={hinted ? settingsFieldHintId(id) : undefined}
      maxLength={maxLength}
      value={value}
      onChange={(e) => change(e.target.value)}
    />
  );
  const area = (maxLength: number, hinted = false) => (
    <Textarea
      id="case-hand-text"
      aria-labelledby={settingsFieldLabelId("case-hand-text")}
      aria-describedby={hinted ? settingsFieldHintId("case-hand-text") : undefined}
      rows={action === "note" ? 6 : 3}
      maxLength={maxLength}
      value={form.text}
      onChange={(e) => set({ text: e.target.value })}
    />
  );

  const title = action ? t_i18n(caseActionDef(action).label) : "";
  const dialog = (
    <Dialog open={action !== null} onOpenChange={(o) => !o && setAction(null)}>
      <DialogContent size="md" data-testid="ctem-case-hand-dialog">
        <DialogHeader>
          <DialogTitle>{title}</DialogTitle>
          <DialogDescription>{kase?.title}</DialogDescription>
        </DialogHeader>
        <DialogBody className="space-y-4">
          {action === "note" && (
            <SettingsField id="case-hand-text" label={t_i18n("Analysis or note")} helper={t_i18n("Kept in the history of the case with your name.")} required>
              {area(2000, true)}
            </SettingsField>
          )}
          {action === "wait" && (
            <SettingsField id="case-hand-text" label={t_i18n("What the case waits on")} required>
              {area(1000)}
            </SettingsField>
          )}
          {action === "validating" && (
            <p className="content-base">{t_i18n("The case waits for proof that the exposure is gone. Record a validation to close it.")}</p>
          )}
          {action === "dismiss" && (
            <SettingsField id="case-hand-text" label={t_i18n("Reason")} helper={t_i18n("The case closes without a fix. You can reopen it.")} required>
              {area(1000, true)}
            </SettingsField>
          )}
          {action === "fix" && (
            <>
              <SettingsField id="case-hand-product" label={t_i18n("Product")} required>
                {line("case-hand-product", form.product, (product) => set({ product }), 80)}
              </SettingsField>
              <SettingsField id="case-hand-version" label={t_i18n("Fixed version")} helper={t_i18n("The devices of the case are compared with it.")} error={versionError} required>
                {line(
                  "case-hand-version",
                  form.version,
                  (version) => {
                    setVersionError(null);
                    set({ version });
                  },
                  100,
                  true,
                )}
              </SettingsField>
              <SettingsField id="case-hand-source" label={t_i18n("Where you read it")} helper={t_i18n("A vendor advisory, a release note or a link.")} required>
                {line("case-hand-source", form.source, (source) => set({ source }), 500, true)}
              </SettingsField>
            </>
          )}
          {action === "validation" && (
            <>
              <SettingsField id="case-hand-answer" label={t_i18n("What was checked")} required>
                <RadioGroup
                  aria-labelledby={settingsFieldLabelId("case-hand-answer")}
                  value={form.answer}
                  onValueChange={(next) => set({ answer: next as ValidationAnswer })}
                  data-testid="ctem-case-hand-answer"
                >
                  <Radio value="installed" label={t_i18n("The fix is installed")} description={t_i18n("Checked on every device of the case. The case closes.")} />
                  <Radio
                    value="tested"
                    label={t_i18n("The test passed")}
                    description={byVersion ? t_i18n(OUTCOME.test) : t_i18n("A test shows that the exposure is gone. The case closes.")}
                  />
                  <Radio value="exposed" label={t_i18n("Still exposed")} description={exposedText} />
                </RadioGroup>
              </SettingsField>
              <SettingsField id="case-hand-source" label={t_i18n("Reference")} helper={t_i18n("A ticket, a change or a test report.")} required>
                {line("case-hand-source", form.source, (source) => set({ source }), 300, true)}
              </SettingsField>
              <SettingsField id="case-hand-text" label={t_i18n("Details")}>
                {area(1000)}
              </SettingsField>
            </>
          )}
          {formError && (
            <p className="content-compact text-feedback-error-primary" role="alert">
              {formError}
            </p>
          )}
        </DialogBody>
        <DialogFooter>
          <Button variant="outline" onClick={() => setAction(null)}>
            {t_i18n("Cancel")}
          </Button>
          <Button onClick={confirm} disabled={pending || !complete}>
            {title}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
  return { open, dialog };
}
