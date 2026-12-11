// SPDX-License-Identifier: Apache-2.0

/**
 * The case page's "Chat" button (#4629, #4773): opens a new conversation with
 * the orchestrator of the fleet that runs the case, bound to the case, so
 * every turn carries it, and SENDS a first message for the reader (the wording
 * is on the button's tooltip), as Explain does on a work item: the reader lands
 * on the answer streaming and goes on from there. Hidden when no fleet runs
 * the case; disabled with the reason when the reader cannot chat with its
 * orchestrator.
 */
import { useNavigate } from "react-router-dom";
import { Icon } from "@filigran/design-system";
import { Button } from "@/components/ui/button";
import { useToast } from "@/components/ui/toast";
import { TIP_WRAP_FOCUS_RING, Tip } from "@/components/ui/tooltip";
import {
  useCtemCaseChatTarget,
  useStartCtemCaseChat,
  type CtemCaseOwnerFleet,
} from "@/hooks/api/useCtemCasesApi";
import { useAgenticAIEnabled } from "@/hooks/usePlatformConfig";
import { useFormatter } from "@/i18n";
import { primeChatDraft } from "@/lib/chat-launch";
import { caseChatButton, caseChatPrompt } from "./case-chat";

export function CaseChatButton({
  caseId,
  caseTitle,
  owner,
}: {
  caseId: string;
  caseTitle: string;
  owner: CtemCaseOwnerFleet | null | undefined;
}) {
  const { t_i18n } = useFormatter();
  const navigate = useNavigate();
  const { toast } = useToast();
  const aiEnabled = useAgenticAIEnabled();
  const owned = Boolean(owner?.active && owner.fleet_id);
  const target = useCtemCaseChatTarget(caseId, owned);
  const start = useStartCtemCaseChat(caseId);
  const state = caseChatButton(owner, target.data, aiEnabled);
  if (!state.show) return null;

  const prompt = caseChatPrompt(t_i18n, { title: caseTitle });
  const onClick = () =>
    start.mutate(undefined, {
      onSuccess: (created) => {
        primeChatDraft(prompt, { conversationId: created.conversation_id, autoSend: true });
        navigate(`/chat?c=${encodeURIComponent(created.conversation_id)}`);
      },
      onError: () => toast({ title: t_i18n("The chat about this case could not be opened"), variant: "error" }),
    });

  const tip = state.reason
    ? t_i18n(state.reason)
    : target.data?.agent_name
      ? t_i18n("Opens a chat with {agent} and asks: {prompt}", { agent: target.data.agent_name, prompt })
      : null;
  const button = (
    <Button
      variant="outline"
      onClick={onClick}
      disabled={!state.enabled || start.isPending}
      aria-label={state.reason ? t_i18n(state.reason) : t_i18n("Chat about this case")}
      data-testid="ctem-case-chat"
    >
      <Icon name="sparkles" size={16} aria-hidden />
      {t_i18n("Chat")}
    </Button>
  );
  if (!tip) return button;
  // A disabled button takes no pointer events: the wrapper carries the tooltip and the focus ring.
  return (
    <Tip content={tip}>
      {state.enabled ? button : <span className={`inline-flex ${TIP_WRAP_FOCUS_RING}`} tabIndex={0}>{button}</span>}
    </Tip>
  );
}
