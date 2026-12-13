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
import type { CtemCaseDetectionRule } from "@/hooks/api/useCtemCasesApi";
import { useFormatter } from "@/i18n";
import { EMPTY_ARTIFACTS, artifactsReducer } from "@/pages/chat/artifacts";
import { useArtifactChat } from "@/pages/chat/useArtifactChat";
import { CASE_SECTION_ICON, CaseFactChip } from "./case-icons";
import type { DeployedRule, RuleSeverity } from "./case-mobilization";

/** A severity in words. @i18n-keys */
const SEVERITY_LABEL = {
  critical: "Critical",
  high: "High",
  // A severity key of its own: "Medium" is a time horizon in fr / es / ja (UX R1 B2).
  medium: "Medium severity",
  low: "Low",
} as const satisfies Record<RuleSeverity, string>;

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

function RuleChip({ rule, onOpen }: { rule: CtemCaseDetectionRule; onOpen: (rule: CtemCaseDetectionRule) => void }) {
  const { t_i18n } = useFormatter();
  return (
    <Button
      type="button"
      variant="outline"
      size="sm"
      className="gap-1.5"
      data-testid="ctem-case-detection-rule"
      aria-label={t_i18n("Open {filename}", { filename: rule.filename })}
      onClick={() => onOpen(rule)}
    >
      <Icon name={CASE_SECTION_ICON.detection_rules} size={16} aria-hidden />
      <span className="max-w-[16rem] truncate">{rule.filename}</span>
    </Button>
  );
}

/** The drafted rules no push deployed yet, as chips labelled "Drafted". Nothing when there is none. */
export function CaseDraftedRules({ rules }: { rules: readonly CtemCaseDetectionRule[] }) {
  const { t_i18n } = useFormatter();
  const { open, dialog } = useRuleDialog();
  if (rules.length === 0) return null;
  return (
    <div className="flex min-w-0 flex-wrap items-center gap-2" data-testid="ctem-case-detection-rules">
      <span className="text-default-secondary">{t_i18n("Drafted")}</span>
      {rules.map((rule) => (
        <RuleChip key={rule.filename} rule={rule} onOpen={open} />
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
          {deployed.severity && <CaseFactChip icon="activity">{t_i18n(SEVERITY_LABEL[deployed.severity])}</CaseFactChip>}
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
