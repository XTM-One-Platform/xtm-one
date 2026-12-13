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

import { withBasePath } from "@/lib/base-path";

/**
 * The runnable preview of an HTML artifact (#5248).
 *
 * The panel frames the page with `sandbox="allow-scripts"` and never
 * `allow-same-origin`: an opaque origin, so its scripts never read the app's
 * cookies, storage or DOM and never call the API with the reader's session,
 * and no form, popup, modal or top navigation. A srcdoc or blob: frame
 * inherits the app's policy (`script-src 'self'`) and blocks every inline
 * script, so the frame loads a shell the backend serves with its own policy
 * (`GET /chat/artifacts/frame`, `chat_artifacts.ARTIFACT_FRAME_POLICY`: no
 * network, framed by the platform only); the shell says it is ready and the
 * panel posts the page, which the shell writes. The page also carries the
 * same policy in a meta tag, written first.
 */

/** Inline scripts and styles run; no fetch, beacon, socket, remote script, image or font; no form post. */
export const RUNNABLE_PAGE_CSP =
  "default-src 'none'; script-src 'unsafe-inline' 'unsafe-eval'; style-src 'unsafe-inline'; " +
  "img-src data: blob:; font-src data:; media-src data: blob:; form-action 'none'; base-uri 'none'";

/** The sandbox tokens of the frame: scripts only, never `allow-same-origin`. */
export const RUNNABLE_FRAME_SANDBOX = "allow-scripts";

/** The shell the frame loads. */
export const RUNNABLE_FRAME_URL = withBasePath("/api/v1/chat/artifacts/frame");

// A document is drawn as a page in both themes: the browser's own light canvas
// colours, set first so the document's own styles still win.
const PAGE_BASE_STYLE = "<style>html{color-scheme:light;background:Canvas;color:CanvasText}</style>";

/** The document as the frame loads it: its doctype, the no-network policy, the page base, then the page. */
export function runnablePage(html: string): string {
  const meta = `<meta http-equiv="Content-Security-Policy" content="${RUNNABLE_PAGE_CSP}">`;
  const doctype = /^\s*<!doctype[^>]*>/i.exec(html);
  const rest = doctype ? html.slice(doctype[0].length) : html;
  return (doctype ? doctype[0] : "<!doctype html>") + meta + PAGE_BASE_STYLE + rest;
}

/** The shell's "ready" message, the only one the panel answers. */
export function isFrameReady(data: unknown): boolean {
  return typeof data === "object" && data !== null && (data as { type?: unknown }).type === "xtm-artifact-frame-ready";
}

/** The message that hands the shell its page. */
export function runnablePageMessage(html: string): { type: "xtm-artifact-page"; html: string } {
  return { type: "xtm-artifact-page", html: runnablePage(html) };
}
