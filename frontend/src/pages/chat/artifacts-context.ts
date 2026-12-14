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
 * The chat page's artifacts: the reducer's state, the panel placement, and
 * the opener a file card calls. A surface that does not provide it (the run
 * detail, the embedded chatbot of the other products) leaves the card in
 * download mode: `useArtifactOpener` answers null there.
 */
import { createContext, useCallback, useContext, useEffect, useMemo, useReducer, useState } from "react";
import { withBasePath } from "@/lib/base-path";
import { getToken } from "@/lib/api";
import {
  ARTIFACT_MAX_CHARS,
  ARTIFACT_SAVED_EVENT,
  EMPTY_ARTIFACTS,
  artifactLanguage,
  artifactsReducer,
  type ArtifactProgressFrame,
  type ArtifactsAction,
  type ArtifactsState,
} from "@/pages/chat/artifacts";
import type { ArtifactPlacement } from "@/components/chat-panel/ArtifactPanel";

/** What a file card needs to open its artifact. */
interface ArtifactFileRef {
  file_id?: string | null;
  filename: string;
  download_url?: string | null;
}

/**
 * Opens a file's artifact. `siblings`: every file of the conversation with the
 * same name, oldest first (the file itself among them), so the panel offers
 * all of them as versions, whichever card was opened.
 */
type ArtifactOpener = (file: ArtifactFileRef, siblings?: readonly ArtifactFileRef[]) => Promise<void>;

/**
 * The files of the conversation named like *filename* that open as an
 * artifact, oldest first: message order, then the message's own order. A
 * deleted file or one without a download is left out.
 */
export function artifactSiblings(
  messages: ReadonlyArray<{ attachments?: ReadonlyArray<ArtifactFileRef & { deleted_at?: string | null }> | null }>,
  filename: string,
): ArtifactFileRef[] {
  const name = filename.trim();
  const seen = new Set<string>();
  const out: ArtifactFileRef[] = [];
  for (const msg of messages) {
    for (const att of msg.attachments ?? []) {
      if (!att.file_id || !att.download_url || att.deleted_at || att.filename.trim() !== name) continue;
      const key = att.file_id.toLowerCase();
      if (seen.has(key)) continue;
      seen.add(key);
      out.push(att);
    }
  }
  return out;
}

const ArtifactOpenerContext = createContext<ArtifactOpener | null>(null);

export const ArtifactOpenerProvider = ArtifactOpenerContext.Provider;

/** The opener of the page, or null where artifacts are not shown (download mode). */
export function useArtifactOpener(): ArtifactOpener | null {
  return useContext(ArtifactOpenerContext);
}

/** Reads a stored file's text with the reader's session; past the cap it reads nothing. */
async function fetchArtifactText(url: string): Promise<string | null> {
  const token = getToken();
  const headers: Record<string, string> = {};
  if (token) headers.Authorization = `Bearer ${token}`;
  const res = await fetch(withBasePath(url), { headers });
  if (!res.ok) throw Object.assign(new Error(`HTTP ${res.status}`), { status: res.status });
  const length = Number(res.headers.get("content-length") ?? "0");
  if (length > ARTIFACT_MAX_CHARS * 4) return null;
  const text = await res.text();
  return text.length > ARTIFACT_MAX_CHARS ? null : text;
}

/** The download route of a file a tool stored in the conversation (`chat.py`, `/files/{id}/download`). */
function savedFileUrl(fileId: string): string {
  return `/api/v1/chat/files/${encodeURIComponent(fileId)}/download`;
}

export interface ChatArtifacts {
  state: ArtifactsState;
  dispatch: (action: ArtifactsAction) => void;
  placement: ArtifactPlacement;
  setPlacement: (placement: ArtifactPlacement) => void;
  onProgress: (frame: ArtifactProgressFrame) => void;
  open: ArtifactOpener;
}

/**
 * A new turn of the conversation lets the panel open again: a close holds only
 * for the turn it was made in, so a later turn's `download_file` opens and
 * streams in the panel (#5260). Each start of `working` is a new turn.
 */
export function useArtifactsTurnStart(working: boolean, dispatch: (action: ArtifactsAction) => void): void {
  useEffect(() => {
    if (working) dispatch({ type: "turn-start" });
  }, [working, dispatch]);
}

/** The artifacts of the conversation on screen; reset when it changes. */
export function useChatArtifacts(conversationId: string | null): ChatArtifacts {
  const [state, dispatch] = useReducer(artifactsReducer, EMPTY_ARTIFACTS);
  const [placement, setPlacement] = useState<ArtifactPlacement>("drawer");
  useEffect(() => {
    dispatch({ type: "reset" });
  }, [conversationId]);
  const open = useCallback<ArtifactOpener>(async (file, siblings) => {
    if (!file.file_id || !file.download_url || !artifactLanguage(file.filename)) return;
    const others = (siblings ?? []).filter((s) => !!s.file_id && !!s.download_url);
    const key = file.file_id.toLowerCase();
    if (others.length > 1 && others.some((s) => s.file_id!.toLowerCase() === key)) {
      const files = await Promise.all(
        others.map(async (s) => ({ fileId: s.file_id!, content: await fetchArtifactText(s.download_url!) })),
      );
      dispatch({ type: "loaded-all", filename: file.filename, files, openFileId: file.file_id });
      return;
    }
    const text = await fetchArtifactText(file.download_url);
    if (text === null) return;
    dispatch({ type: "loaded", fileId: file.file_id, filename: file.filename, content: text, open: true });
  }, []);
  const onProgress = useCallback((frame: ArtifactProgressFrame) => {
    if (frame.event === ARTIFACT_SAVED_EVENT) {
      // An edit's revision: the artifact on screen shows it now, not when the reply
      // ends (#5248); any other file stays a card the reader opens (#5260).
      const fileId = typeof frame.file_id === "string" ? frame.file_id : null;
      const filename = typeof frame.filename === "string" ? frame.filename : null;
      if (!fileId || !filename) return;
      void fetchArtifactText(savedFileUrl(fileId))
        .then((content) => {
          if (content !== null) dispatch({ type: "saved", fileId, filename, content });
        })
        .catch(() => undefined);
      return;
    }
    dispatch({ type: "progress", frame });
  }, []);
  return useMemo(
    () => ({ state, dispatch, placement, setPlacement, onProgress, open }),
    [state, placement, onProgress, open],
  );
}
