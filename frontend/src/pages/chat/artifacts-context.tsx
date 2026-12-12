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
  EMPTY_ARTIFACTS,
  artifactLanguage,
  artifactsReducer,
  type ArtifactProgressFrame,
  type ArtifactsAction,
  type ArtifactsState,
} from "@/pages/chat/artifacts";
import type { ArtifactPlacement } from "@/components/chat-panel/ArtifactPanel";

/** What a file card needs to open its artifact. */
export interface ArtifactFileRef {
  file_id?: string | null;
  filename: string;
  download_url?: string | null;
}

type ArtifactOpener = (file: ArtifactFileRef) => Promise<void>;

const ArtifactOpenerContext = createContext<ArtifactOpener | null>(null);

export const ArtifactOpenerProvider = ArtifactOpenerContext.Provider;

/** The opener of the page, or null where artifacts are not shown (download mode). */
export function useArtifactOpener(): ArtifactOpener | null {
  return useContext(ArtifactOpenerContext);
}

/** Reads a stored file's text with the reader's session; past the cap it reads nothing. */
export async function fetchArtifactText(url: string): Promise<string | null> {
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

export interface ChatArtifacts {
  state: ArtifactsState;
  dispatch: (action: ArtifactsAction) => void;
  placement: ArtifactPlacement;
  setPlacement: (placement: ArtifactPlacement) => void;
  onProgress: (frame: ArtifactProgressFrame) => void;
  open: ArtifactOpener;
}

/** The artifacts of the conversation on screen; reset when it changes. */
export function useChatArtifacts(conversationId: string | null): ChatArtifacts {
  const [state, dispatch] = useReducer(artifactsReducer, EMPTY_ARTIFACTS);
  const [placement, setPlacement] = useState<ArtifactPlacement>("drawer");
  useEffect(() => {
    dispatch({ type: "reset" });
  }, [conversationId]);
  const onProgress = useCallback((frame: ArtifactProgressFrame) => dispatch({ type: "progress", frame }), []);
  const open = useCallback<ArtifactOpener>(async (file) => {
    if (!file.file_id || !file.download_url || !artifactLanguage(file.filename)) return;
    const text = await fetchArtifactText(file.download_url);
    if (text === null) return;
    dispatch({ type: "loaded", fileId: file.file_id, filename: file.filename, content: text, open: true });
  }, []);
  return useMemo(
    () => ({ state, dispatch, placement, setPlacement, onProgress, open }),
    [state, placement, onProgress, open],
  );
}
