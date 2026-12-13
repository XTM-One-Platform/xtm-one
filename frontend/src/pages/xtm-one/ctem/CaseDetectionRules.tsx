// SPDX-License-Identifier: Apache-2.0

/**
 * The detection rules of a case inside its Remediation flow (#5194; lifecycle since #5346): a rule the detection
 * desk drafted and nobody pushed is a chip labelled "Drafted" in the Fix chosen step; once a push deployed it, the
 * rule shows once, in the Production change step, on one line: its chip, technique, severity, the rule id the
 * integration returned and its state. A chip opens the rule in the chat's artifact dialog (highlighted source,
 * copy, download, Chat), with no chat round trip. No drafted copy is kept once it is deployed.
 */
import { useReducer } from "react";
import { Icon } from "@filigran/design-system";
import { ArtifactDialog } from "@/components/chat-panel/ArtifactPanel";
import { Button } from "@/components/ui/button";
import { TruncatedText } from "@/components/ui/truncated-text";
import type { CtemCaseDetectionRule } from "@/hooks/api/useCtemCasesApi";
import { useFormatter } from "@/i18n";
import { EMPTY_ARTIFACTS, artifactsReducer } from "@/pages/chat/artifacts";
import { useArtifactChat } from "@/pages/chat/useArtifactChat";
import { CASE_SECTION_ICON, CaseFactChip } from "./case-icons";
import { type DeployedRule, type RuleChipLabel, ruleChipLabels, ruleTitle } from "./case-mobilization";
import { CaseSeverityChip } from "./cases-shared";

function useRuleDialog() {
  const [state, dispatch] = useReducer(artifactsReducer, EMPTY_ARTIFACTS);
  const openChat = useArtifactChat();
  const open = (rule: CtemCaseDetectionRule) =>
    dispatch({ type: "loaded", fileId: rule.key ?? rule.filename, filename: rule.filename, content: rule.text, open: true });
  const dialog = (
    <ArtifactDialog
      state={state}
      placement="dialog"
      onOpen={(id) => dispatch({ type: "open", id })}
      onSelectVersion={(index) => dispatch({ type: "select-version", index })}
      onClose={() => dispatch({ type: "close" })}
      // A rule is no chat file (its key names the gap): the chat opens on its name and text.
      onChat={openChat ? (artifact, version) => void openChat({ filename: artifact.filename, content: version.content }) : undefined}
    />
  );
  return { open, dialog };
}

function RuleChip({
  rule,
  label = { title: ruleTitle(rule), technique: null, ordinal: null },
  onOpen,
}: {
  rule: CtemCaseDetectionRule;
  /** The name the chip and its accessible name read; the rule's title by default. */
  label?: RuleChipLabel;
  onOpen: (rule: CtemCaseDetectionRule) => void;
}) {
  const { t_i18n } = useFormatter();
  const { technique, ordinal } = label;
  // The brackets, comma and spacing of the suffix are catalog copy, so a locale writes its own (UX r2 B1 on #5370).
  const suffix =
    technique && ordinal !== null
      ? t_i18n("({technique}, {ordinal})", { technique, ordinal })
      : technique
        ? t_i18n("({technique})", { technique })
        : ordinal !== null
          ? t_i18n("({ordinal})", { ordinal })
          : null;
  return (
    <Button
      type="button"
      variant="outline"
      size="sm"
      className="gap-1.5"
      data-testid="ctem-case-detection-rule"
      aria-label={
        suffix ? t_i18n("Open {title} {suffix}", { title: label.title, suffix }) : t_i18n("Open {filename}", { filename: label.title })
      }
      onClick={() => onOpen(rule)}
    >
      <Icon name={CASE_SECTION_ICON.detection_rules} size={16} aria-hidden />
      {/* What the rule detects (its own title), never the bare technique file name (Sam, 13 Dec 2026). Only the title
          is cut, with its tooltip; the suffix that tells two chips apart never shrinks (UX r1 B1 on #5370). */}
      <TruncatedText text={label.title} className="max-w-[20rem]" />
      {suffix && (
        <span className="shrink-0" data-testid="ctem-case-detection-rule-suffix">
          {suffix}
        </span>
      )}
    </Button>
  );
}

/** The drafted rules no push deployed yet, as chips labelled "Drafted". Nothing when there is none. */
export function CaseDraftedRules({ rules }: { rules: readonly CtemCaseDetectionRule[] }) {
  const { t_i18n } = useFormatter();
  const { open, dialog } = useRuleDialog();
  if (rules.length === 0) return null;
  // Two drafted rules may share a title (a generic Sigma title): their chips add the technique, and an ordinal (#5368).
  const labels = ruleChipLabels(rules);
  return (
    <div className="flex min-w-0 flex-wrap items-center gap-2" data-testid="ctem-case-detection-rules">
      <span className="text-default-secondary">{t_i18n("Drafted")}</span>
      {rules.map((rule) => (
        <RuleChip key={rule.filename} rule={rule} label={labels.get(rule.filename)} onOpen={open} />
      ))}
      {dialog}
    </div>
  );
}

/** The rules one push deployed, one line each: chip (or technique), severity, rule id, state. */
export function CaseDeployedRules({ rules, alertOnly }: { rules: readonly DeployedRule[]; alertOnly: boolean }) {
  const { t_i18n } = useFormatter();
  const { open, dialog } = useRuleDialog();
  if (rules.length === 0) return null;
  return (
    <ul className="flex min-w-0 flex-col gap-1.5" aria-label={t_i18n("Deployed rules")} data-testid="ctem-case-deployed-rules">
      {rules.map((deployed) => (
        <li key={deployed.id} className="flex min-w-0 flex-wrap items-center gap-2" data-testid="ctem-case-deployed-rule">
          {deployed.rule ? (
            <RuleChip rule={deployed.rule} onOpen={open} />
          ) : (
            deployed.technique && <span className="font-medium">{deployed.technique}</span>
          )}
          {deployed.rule && deployed.technique && <span className="text-default-secondary">{deployed.technique}</span>}
          {deployed.severity && <CaseSeverityChip severity={deployed.severity} testId="ctem-case-deployed-rule-severity" />}
          <span className="text-default-secondary" data-testid="ctem-case-deployed-rule-id">
            {t_i18n("Rule {id}", { id: deployed.id })}
          </span>
          <CaseFactChip icon={alertOnly ? "bell" : "circle-check"} tone="blue">
            {alertOnly ? t_i18n("Alert only") : t_i18n("Enabled")}
          </CaseFactChip>
        </li>
      ))}
      {dialog}
    </ul>
  );
}
