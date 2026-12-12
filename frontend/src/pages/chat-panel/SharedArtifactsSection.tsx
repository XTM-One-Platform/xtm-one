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
 * The artifacts others shared with the user (#5194, slice 8), under the shared
 * conversations, narrowed by the sidebar's search: each opens in the artifact
 * dialog by its latest version, never its conversation. None matching, the
 * section is left out.
 */
import { useMemo } from "react";
import { Icon as DsIcon } from "@filigran/design-system";

import { useSharedArtifacts, type SharedArtifact } from "@/hooks/api/useChatApi";
import { useFormatter } from "@/i18n";
import { ARTIFACT_SHARE_PERMISSION_LABELS } from "@/lib/constants";
import { SidebarSection } from "@/pages/chat-panel/SidebarSection";
import { sidebarRowClass, sidebarRowIconClass } from "@/pages/chat-panel/sidebar-row";

export function SharedArtifactsSection({
  query,
  onOpen,
}: {
  query: string;
  onOpen: (artifact: SharedArtifact) => void;
}) {
  const { t_i18n } = useFormatter();
  const { data: shared } = useSharedArtifacts();
  const matching = useMemo(() => {
    const q = query.toLowerCase();
    return (shared ?? []).filter((item) => !q || item.filename.toLowerCase().includes(q));
  }, [shared, query]);
  if (matching.length === 0) return null;
  return (
    <SidebarSection title={t_i18n("Artifacts shared with me")} testId="shared-artifacts">
      {matching.map((item) => {
        const tier = item.permission === "config" ? "config" : "read_only";
        return (
          // data-ds-exempt: a sidebar row, the conversation row's frame (sidebarRowClass); the DS has no list row.
          <button
            key={`${item.conversation_id}:${item.filename}`}
            type="button"
            data-ds-exempt="sidebar-row"
            data-testid="shared-artifact"
            onClick={() => onOpen(item)}
            className={sidebarRowClass(false)}
          >
            <div className={sidebarRowIconClass(false)}>
              <DsIcon name="file" size={16} aria-hidden />
            </div>
            <div className="min-w-0 flex-1">
              <p className="truncate content-compact font-medium" title={item.filename}>
                {item.filename}
              </p>
              <p className="mt-0.5 truncate content-caption text-default-secondary">
                {t_i18n(ARTIFACT_SHARE_PERMISSION_LABELS[tier])}
              </p>
            </div>
          </button>
        );
      })}
    </SidebarSection>
  );
}
