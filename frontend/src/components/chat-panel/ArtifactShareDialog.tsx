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
 * Share a chat artifact (#5194, slice 8) - the Share dialog every work of the
 * platform uses (`EntityShareDialog`), for an artifact: per-user and per-group
 * grants with a tier (`can view`: open, copy, export; `can edit`: also save
 * versions), the admin-only company-managed switch and the audience line.
 *
 * The grants name the artifact, every version of it, never the conversation
 * it came from: its address opens the chat on the artifact alone.
 */
import { EntityShareDialog, type ShareableEntity } from "@/components/ui/entity-share-dialog";
import { useArtifactSharing, useUpdateArtifactSharing } from "@/hooks/api/useChatApi";
import { useFormatter } from "@/i18n";
import { withBasePath } from "@/lib/base-path";
import { ARTIFACT_SHARE_PERMISSION_DESCRIPTIONS, ARTIFACT_SHARE_PERMISSION_LABELS } from "@/lib/constants";

/** The address that opens the artifact *fileId* in the chat, for whoever it is shared with. */
function artifactLink(fileId: string): string {
  return `${window.location.origin}${withBasePath(`/chat?artifact=${encodeURIComponent(fileId)}`)}`;
}

export function ArtifactShareDialog({
  fileId,
  open,
  onOpenChange,
}: {
  fileId: string;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const { t_i18n } = useFormatter();
  const sharing = useArtifactSharing(fileId, open);
  const update = useUpdateArtifactSharing();
  if (!sharing.data) return null;
  const entity: ShareableEntity = sharing.data;
  return (
    <EntityShareDialog
      entity={entity}
      open={open}
      onOpenChange={onOpenChange}
      title={t_i18n("Share {filename}", { filename: sharing.data.filename })}
      description={t_i18n(
        "Access is granted here, to this artifact and every version of it, never to the conversation it came from. Everyone with access can open, copy and export it; editors can also save new versions.",
      )}
      entityType="artifact"
      permissionLabels={ARTIFACT_SHARE_PERMISSION_LABELS}
      permissionDescriptions={ARTIFACT_SHARE_PERMISSION_DESCRIPTIONS}
      companyLabel={t_i18n("Company-managed artifact")}
      link={artifactLink(fileId)}
      linkNote={t_i18n("Anyone else who opens it is told the artifact is not available.")}
      save={(payload) => update.mutateAsync({ fileId, ...payload })}
      saving={update.isPending}
      testId="artifact.share.dialog"
    />
  );
}
