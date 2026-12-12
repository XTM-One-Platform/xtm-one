// SPDX-License-Identifier: Apache-2.0

/**
 * "Drafted detection rules" on a case page (#5194): the rules the detection
 * desk drafted on the case's detection gaps, one named chip each, opened in
 * the chat's artifact dialog (highlighted source, copy, download), with no
 * chat round trip. Left out of the page while no rule is drafted. The dialog's
 * Chat action opens a conversation about the rule, the rule pinned beside it
 * as the person's own artifact (slice 9).
 */
import { useReducer } from "react";
import { Icon } from "@filigran/design-system";
import { ArtifactDialog } from "@/components/chat-panel/ArtifactPanel";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import type { CtemCaseDetectionRule } from "@/hooks/api/useCtemCasesApi";
import { useFormatter } from "@/i18n";
import { EMPTY_ARTIFACTS, artifactsReducer } from "@/pages/chat/artifacts";
import { useArtifactChat } from "@/pages/chat/useArtifactChat";
import { CASE_SECTION_ICON, CaseCardTitleText } from "./case-icons";

export function CaseDetectionRules({ rules }: { rules: CtemCaseDetectionRule[] | null | undefined }) {
  const { t_i18n } = useFormatter();
  const [state, dispatch] = useReducer(artifactsReducer, EMPTY_ARTIFACTS);
  const openChat = useArtifactChat();
  if (!rules || rules.length === 0) return null;

  const open = (rule: CtemCaseDetectionRule) =>
    dispatch({ type: "loaded", fileId: rule.key ?? rule.filename, filename: rule.filename, content: rule.text, open: true });

  return (
    <Card data-testid="ctem-case-detection-rules">
      <CardHeader>
        <CardTitle>
          <CaseCardTitleText icon={CASE_SECTION_ICON.detection_rules}>{t_i18n("Drafted detection rules")}</CaseCardTitleText>
        </CardTitle>
      </CardHeader>
      <CardContent className="flex flex-wrap gap-2 content-base">
        {rules.map((rule) => (
          <Button
            key={rule.filename}
            type="button"
            variant="outline"
            size="sm"
            className="gap-1.5"
            data-testid="ctem-case-detection-rule"
            aria-label={t_i18n("Open {filename}", { filename: rule.filename })}
            onClick={() => open(rule)}
          >
            <Icon name={CASE_SECTION_ICON.detection_rules} size={16} aria-hidden />
            <span className="max-w-[16rem] truncate">{rule.filename}</span>
          </Button>
        ))}
      </CardContent>
      <ArtifactDialog
        state={state}
        placement="dialog"
        onOpen={(id) => dispatch({ type: "open", id })}
        onSelectVersion={(index) => dispatch({ type: "select-version", index })}
        onClose={() => dispatch({ type: "close" })}
        // A rule is no chat file (its key names the gap): the chat opens on its name and text.
        onChat={openChat ? (artifact, version) => void openChat({ filename: artifact.filename, content: version.content }) : undefined}
      />
    </Card>
  );
}
