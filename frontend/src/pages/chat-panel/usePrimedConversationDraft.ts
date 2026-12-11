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

import { useEffect, useRef, type RefObject } from "react";
import type { ChatPanelHandle } from "@filigran/chatbot";
import { takePrimedConversationLaunch } from "@/lib/chat-launch";

/**
 * Handles the draft a launcher primed for the conversation on screen
 * (`primeChatDraft(prompt, { conversationId })`), once the panel is ready and
 * each time a conversation opens: put in the composer (a run's follow-up
 * chat), or SENT as the person when it was primed with `autoSend` and *send*
 * is given (the case page's Chat, #4773: the person lands on the answer
 * streaming, as Explain on a work item). Without *send* (AI off, chat
 * read-only) an auto-send draft falls back to the composer. The draft is taken
 * as it is read, so a reload or a return to the conversation does not bring it
 * back.
 */
export function usePrimedConversationDraft(
  panelReady: boolean,
  conversationId: string | null,
  panelRef: RefObject<Pick<ChatPanelHandle, "setDraft" | "focusComposer"> | null>,
  send?: ((text: string) => void) | null,
): void {
  const sendRef = useRef(send);
  sendRef.current = send;
  useEffect(() => {
    if (!panelReady || !conversationId) return;
    const { draft, autoSend } = takePrimedConversationLaunch(conversationId);
    if (!draft.trim()) return;
    if (autoSend && sendRef.current) {
      sendRef.current(draft.trim());
      return;
    }
    panelRef.current?.setDraft(draft);
    panelRef.current?.focusComposer();
  }, [panelReady, conversationId, panelRef]);
}
