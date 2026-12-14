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
 * The frame of a chat sidebar row: the conversation row and the shared
 * artifact row share it (#5194, UX round 1, B7), so the two never drift.
 */
import { cn } from "@/lib/utils";

export function sidebarRowClass(isActive: boolean): string {
  return cn(
    "group flex w-full items-start gap-2.5 rounded-sm px-3 py-2.5 text-left transition-all duration-200 cursor-pointer",
    "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-focus",
    isActive ? "bg-accent/10 text-default-primary" : "text-default-secondary hover:bg-elevation-hover hover:text-default-primary",
  );
}

/** The icon tile at the start of a sidebar row. */
export function sidebarRowIconClass(isActive: boolean): string {
  return cn(
    "mt-0.5 flex h-7 w-7 shrink-0 items-center justify-center rounded-sm transition-colors",
    isActive ? "bg-accent/20" : "bg-elevation-hover",
  );
}
