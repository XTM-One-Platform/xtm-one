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
 * One section of the chat sidebar under the person's own conversations: its
 * heading and its list of rows. "Shared with me" (conversations) and
 * "Artifacts shared with me" both render through it, so the two headings and
 * rows never drift apart (#5194, UX round 1, B7).
 */
import type { ReactNode } from "react";

export function SidebarSection({ title, testId, children }: { title: string; testId?: string; children: ReactNode }) {
  return (
    <div className="p-2 pt-1" data-testid={testId}>
      <p className="px-3 pb-1.5 pt-2 content-caption font-medium uppercase tracking-wide text-default-secondary">{title}</p>
      <div className="space-y-0.5">{children}</div>
    </div>
  );
}
