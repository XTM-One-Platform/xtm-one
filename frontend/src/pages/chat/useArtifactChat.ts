/*
Copyright (c) 2025-2026 Filigran SAS

This file is part of the XTM One Enterprise Edition ("EE") and is
licensed under the XTM One Enterprise Edition License (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
*/

/**
 * The Chat action of an artifact (#5194, slice 9): wherever an artifact is
 * shown (the chat's panel and dialog, a shared artifact, a rule drafted on a
 * case), it opens a conversation about it with the artifact pinned beside the
 * chat. The backend answers the conversation: the caller's own one that holds
 * it already, else a new one holding the caller's own copy, which the agent
 * edits as new versions of the same name.
 */
import { useCallback } from "react";
import { useNavigate } from "react-router-dom";
import { useToast } from "@/components/ui/toast";
import { useOpenArtifactChat } from "@/hooks/api/useChatApi";
import { useAiActionDisabled } from "@/hooks/useAiDisabled";
import { useChatSendEnabled } from "@/hooks/usePlatformConfig";
import { useFormatter } from "@/i18n";

/** `?pin=<file id>` on `/chat`: the version the panel opens beside the chat, read once. */
export const ARTIFACT_PIN_PARAM = "pin";

/** The chat address of a conversation with *fileId* pinned beside it. */
export function artifactChatPath(conversationId: string, fileId: string): string {
  const params = new URLSearchParams({ c: conversationId, [ARTIFACT_PIN_PARAM]: fileId });
  return `/chat?${params.toString()}`;
}

export type ArtifactChatSource = { fileId: string } | { filename: string; content: string };

/**
 * The Chat action, or null where the page cannot open a chat (chat or AI off).
 * *onSameConversation* handles an answer naming the conversation on screen
 * (the panel just focuses the artifact); without it the page navigates.
 */
export function useArtifactChat(
  onSameConversation?: (answer: { conversationId: string; fileId: string; filename: string }) => boolean,
): ((source: ArtifactChatSource) => Promise<void>) | null {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const navigate = useNavigate();
  const chatSendEnabled = useChatSendEnabled();
  const aiOff = useAiActionDisabled();
  const { mutateAsync } = useOpenArtifactChat();
  const openChat = useCallback(
    async (source: ArtifactChatSource) => {
      try {
        const answer = await mutateAsync(source);
        const handled =
          !answer.created &&
          !!onSameConversation?.({
            conversationId: answer.conversation_id,
            fileId: answer.file_id,
            filename: answer.filename,
          });
        if (!handled) navigate(artifactChatPath(answer.conversation_id, answer.file_id));
      } catch (err) {
        toast({
          title: t_i18n("The chat could not open."),
          description: err instanceof Error && err.message ? err.message : undefined,
          variant: "error",
        });
      }
    },
    [mutateAsync, navigate, onSameConversation, t_i18n, toast],
  );
  return chatSendEnabled && !aiOff ? openChat : null;
}
