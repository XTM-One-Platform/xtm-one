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
 * How wide the artifact drawer may be beside the chat column (#5194, UX
 * round 1, B1: at 1080 a 560 px drawer left the chat 340 px and the Send
 * button under the drawer). Pure, so the bound is unit-tested.
 */

/** The drawer's narrowest usable width (px). */
export const PANEL_MIN_WIDTH = 360;
/** The drawer's share of the chat area on a wide screen. */
export const PANEL_MAX_FRACTION = 0.6;
/** What the chat column keeps beside the drawer (px): the composer's controls fit in it. */
export const CHAT_COLUMN_MIN_WIDTH = 520;

/** The widest the drawer may be beside *available* px of chat area: the chat column keeps its minimum. */
export function artifactDrawerMaxWidth(available: number): number {
  return Math.max(PANEL_MIN_WIDTH, Math.min(Math.floor(available * PANEL_MAX_FRACTION), available - CHAT_COLUMN_MIN_WIDTH));
}

/** Whether *available* px leave room for the drawer beside a usable chat column; else the artifact opens in the dialog. */
export function artifactDrawerFits(available: number): boolean {
  return available - PANEL_MIN_WIDTH >= CHAT_COLUMN_MIN_WIDTH;
}
