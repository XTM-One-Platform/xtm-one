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

import { useState } from "react";
import { Icon } from "@filigran/design-system";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { useConfirm } from "@/components/ui/confirm-dialog";
import { DataTable, type DataTableColumn } from "@/components/ui/data-table";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Tip } from "@/components/ui/tooltip";
import { useToast } from "@/components/ui/toast";
import { TruncatedText } from "@/components/ui/truncated-text";
import { VersionDiffDialog } from "@/components/ui/version-diff-dialog";
import {
  useCustomToolVersionDiff,
  useCustomToolVersions,
  useDeleteCustomToolVersion,
  useFetchCustomToolVersion,
  useRollbackCustomToolVersion,
  useSetCustomToolVersionLock,
} from "@/hooks/api/useCustomToolApi";
import { useCredentialSharingConfirm } from "@/hooks/useCredentialSharingConfirm";
import { useFormatter } from "@/i18n";
import type { CustomTool, VersionListItem } from "@/types";

/** The tool's version history, read by whoever sees the tool. */
export function VersioningTab({ tool, canManage, isAdmin }: { tool: CustomTool; canManage: boolean; isAdmin: boolean }) {
  const { t_i18n, intl } = useFormatter();
  const { toast } = useToast();
  const [selected, setSelected] = useState<string[]>([]);
  const [diffOpen, setDiffOpen] = useState(false);
  const [rollbackTarget, setRollbackTarget] = useState<number | null>(null);
  const [rollbackMessage, setRollbackMessage] = useState("");
  const [ConfirmEl, confirm] = useConfirm();
  const [consentElement, confirmSharing] = useCredentialSharingConfirm();

  const versionsQuery = useCustomToolVersions(tool.id);
  // Compared oldest to newest, whatever the order they were picked in.
  const [fromVersion = null, toVersion = null] = selected.map(Number).sort((a, b) => a - b);
  const diffQuery = useCustomToolVersionDiff(tool.id, fromVersion, toVersion, diffOpen);
  const fetchVersion = useFetchCustomToolVersion();
  const rollback = useRollbackCustomToolVersion();
  const deleteVersion = useDeleteCustomToolVersion();
  const setLock = useSetCustomToolVersionLock();

  // Restoring is an edit, and the API refuses it on a tool whose content comes
  // from elsewhere.
  const canRollback = canManage && !tool.source_id && !tool.is_package_origin;

  const failed = (title: string) => (error: Error) => toast({ title, description: error.message, variant: "error" });

  const closeRollback = () => {
    setRollbackTarget(null);
    setRollbackMessage("");
  };

  const handleRollback = async () => {
    const version = rollbackTarget;
    if (version === null) return;
    const message = rollbackMessage.trim() || undefined;
    closeRollback();
    try {
      // A restored version can reference variables the current code does not:
      // what that lends to the people the tool is shared with is said first.
      const target = await fetchVersion.mutateAsync({ toolId: tool.id, version });
      const accepted = await confirmSharing({ entity_type: "custom_tool", entity_id: tool.id, change: { js_function: target.content } });
      if (!accepted) return;
      await rollback.mutateAsync({ toolId: tool.id, version, commit_message: message });
      toast({ title: t_i18n("Rolled back to v{version}", { version }), variant: "success" });
    } catch (error) {
      failed(t_i18n("Rollback failed"))(error as Error);
    }
  };

  const handleDelete = async (version: number) => {
    const accepted = await confirm({
      title: t_i18n("Delete version"),
      description: t_i18n("Permanently delete v{version}? This cannot be undone.", { version }),
      confirmLabel: t_i18n("Delete"),
      variant: "danger",
    });
    if (!accepted) return;
    deleteVersion.mutate(
      { toolId: tool.id, version },
      {
        onSuccess: () => {
          setSelected((prev) => prev.filter((key) => key !== String(version)));
          toast({ title: t_i18n("v{version} deleted", { version }), variant: "success" });
        },
        onError: failed(t_i18n("Delete failed")),
      },
    );
  };

  const handleLock = (version: number, locked: boolean) =>
    setLock.mutate(
      { toolId: tool.id, version, locked },
      {
        onSuccess: () =>
          toast({
            title: locked ? t_i18n("v{version} locked", { version }) : t_i18n("v{version} unlocked", { version }),
            variant: "success",
          }),
        onError: failed(locked ? t_i18n("Lock failed") : t_i18n("Unlock failed")),
      },
    );

  const columns: DataTableColumn<VersionListItem>[] = [
    {
      key: "version",
      header: "Version",
      sortValue: (v) => v.version_number,
      cell: (v) => (
        <span className="flex items-center gap-2">
          <span className="font-medium">v{v.version_number}</span>
          {v.is_active && <Badge variant="success">{t_i18n("Active")}</Badge>}
          {v.is_locked && <Badge variant="outline">{t_i18n("Locked")}</Badge>}
        </span>
      ),
    },
    {
      key: "message",
      header: "Commit message",
      className: "w-full max-w-0",
      hideable: true,
      sortValue: (v) => v.commit_message ?? "",
      cell: (v) => <TruncatedText text={v.commit_message ?? "-"} />,
    },
    {
      key: "author",
      header: "Author",
      hideable: true,
      sortValue: (v) => v.author_name ?? "",
      cell: (v) => v.author_name ?? "-",
    },
    {
      key: "created",
      header: "Created",
      hideable: true,
      sortValue: (v) => v.created_at,
      cell: (v) => <span className="whitespace-nowrap">{intl.formatDate(v.created_at, { dateStyle: "medium", timeStyle: "short" })}</span>,
    },
  ];

  const rowActions = (v: VersionListItem) => (
    <div className="flex items-center justify-end gap-1">
      {canRollback && !v.is_active && (
        <Tip content={t_i18n("Rollback to v{version}", { version: v.version_number })}>
          <Button
            aria-label={t_i18n("Rollback to v{version}", { version: v.version_number })}
            size="sm"
            variant="ghost"
            className="h-8 w-8 p-0"
            onClick={() => setRollbackTarget(v.version_number)}
            disabled={rollback.isPending || fetchVersion.isPending}
          >
            <Icon name="rotate-ccw" size={16} />
          </Button>
        </Tip>
      )}
      {isAdmin && (
        <Tip content={v.is_locked ? t_i18n("Unlock version") : t_i18n("Lock version")}>
          <Button
            aria-label={v.is_locked ? t_i18n("Unlock version") : t_i18n("Lock version")}
            aria-pressed={v.is_locked}
            size="sm"
            variant="ghost"
            className={v.is_locked ? "h-8 w-8 p-0 text-accent" : "h-8 w-8 p-0 text-default-secondary"}
            onClick={() => handleLock(v.version_number, !v.is_locked)}
            disabled={setLock.isPending}
          >
            <Icon name="lock" size={16} />
          </Button>
        </Tip>
      )}
      {isAdmin && !v.is_active && !v.is_locked && (
        <Tip content={t_i18n("Delete version")}>
          <Button
            aria-label={t_i18n("Delete version")}
            size="sm"
            variant="ghost"
            className="h-8 w-8 p-0 text-feedback-error-primary hover:text-feedback-error-primary"
            onClick={() => void handleDelete(v.version_number)}
            disabled={deleteVersion.isPending}
          >
            <Icon name="trash-2" size={16} />
          </Button>
        </Tip>
      )}
    </div>
  );

  return (
    <div className="space-y-2">
      {ConfirmEl}
      {consentElement}

      <Dialog open={rollbackTarget !== null} onOpenChange={(open) => { if (!open) closeRollback(); }}>
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle>{t_i18n("Rollback tool")}</DialogTitle>
            <DialogDescription>
              {t_i18n("Restore the tool to v{version}. The current state stays in the history.", { version: rollbackTarget ?? "" })}
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-1 py-2">
            <label className="content-compact text-default-secondary">{t_i18n("Commit message (optional)")}</label>
            <Input
              aria-label={t_i18n("Commit message (optional)")}
              value={rollbackMessage}
              onChange={(e) => setRollbackMessage(e.target.value)}
              placeholder={t_i18n("e.g. Reverting accidental change")}
              maxLength={500}
            />
          </div>
          <div className="flex justify-end gap-2 pt-2">
            <Button variant="secondary" onClick={closeRollback}>{t_i18n("Cancel")}</Button>
            <Button onClick={() => void handleRollback()}>{t_i18n("Rollback")}</Button>
          </div>
        </DialogContent>
      </Dialog>

      <p className="content-compact text-default-secondary">{t_i18n("Select up to 2 versions to compare")}</p>
      <DataTable
        rows={versionsQuery.data ?? []}
        columns={columns}
        rowKey={(v) => String(v.version_number)}
        defaultSort={{ key: "version", direction: "desc" }}
        searchFields={(v) => [`v${v.version_number}`, v.commit_message, v.author_name]}
        noFilters="A tool's history has one dimension: the search covers the number, message and author."
        storageKey="custom-tool-versions"
        isLoading={versionsQuery.isLoading}
        isError={versionsQuery.isError}
        onRetry={() => void versionsQuery.refetch()}
        emptyLabel={t_i18n("No versioning entries yet.")}
        selection={{
          selected,
          // A comparison takes two: a third pick drops the oldest one.
          onChange: (keys) => setSelected(keys.slice(-2)),
          actions: (
            <Button variant="secondary" size="sm" onClick={() => setDiffOpen(true)} disabled={selected.length !== 2}>
              {t_i18n("Compare")}
            </Button>
          ),
        }}
        rowActions={rowActions}
        rowActionsWidth={128}
      />

      <VersionDiffDialog open={diffOpen} onOpenChange={setDiffOpen} diff={diffQuery.data ?? null} title={t_i18n("Tool diff")} />
    </div>
  );
}
