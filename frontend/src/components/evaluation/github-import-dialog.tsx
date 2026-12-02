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
 * Import a dataset from a GitHub repository (#3420): the dialog reads the
 * repository at one commit (`GET /datasets/github-tree`), shows what it holds
 * and its license, then hands it to the assistant that carries the import
 * tools. The assistant reads the data, explains how it maps onto a dataset,
 * writes and previews the conversion, and imports it once the user agrees
 * (the `dataset-import-from-github` skill). Every annotated repository has its
 * own layout, so no mapping is chosen here.
 */
import { useId, useMemo, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { Alert, Icon, Spinner } from "@filigran/design-system";
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { useGitHubTree } from "@/hooks/api/useDatasetApi";
import { useToolAgents } from "@/hooks/useToolAgents";
import { useCodeInterpreterEnabled } from "@/hooks/usePlatformConfig";
import { useNumberFormat } from "@/hooks/useNumberFormat";
import { useFormatter } from "@/i18n";
import { primeChatDraft } from "@/lib/chat-launch";
import { CHAT_GENERAL_AGENT_PARAM } from "@/lib/constants";
import { GITHUB_DATASET_IMPORT_JOB, githubImportPrompt, topLevelFolders } from "./github-import";

/** The top-level folders listed under the summary; the rest are counted. */
const MAX_FOLDERS = 8;

export function GitHubImportDialog({ open, onClose }: { open: boolean; onClose: () => void }) {
  const { t_i18n } = useFormatter();
  const figures = useNumberFormat();
  const navigate = useNavigate();
  const repositoryId = useId();
  const refId = useId();
  const [repository, setRepository] = useState("");
  const [ref, setRef] = useState("");
  const tree = useGitHubTree(repository, ref);
  const importers = useToolAgents(GITHUB_DATASET_IMPORT_JOB);

  // A result is shown only for what the fields still say: editing them asks for a new read.
  const snapshot = tree.data && !tree.isFetching ? tree.data : null;
  const folders = useMemo(() => (snapshot ? topLevelFolders(snapshot.files) : []), [snapshot]);
  const agentId = importers.defaultAgentId ?? (importers.generalAssistantOffered ? CHAT_GENERAL_AGENT_PARAM : null);
  // The conversion script runs in the code interpreter's sandbox: with it off the
  // assistant can read the repository but neither preview nor import it.
  const interpreterOn = useCodeInterpreterEnabled();
  const canHandOff = !!snapshot && !!agentId && interpreterOn;

  const read = () => {
    if (repository.trim()) void tree.refetch();
  };

  const close = () => {
    setRepository("");
    setRef("");
    onClose();
  };

  const handOff = () => {
    if (!canHandOff || !snapshot || !agentId) return;
    primeChatDraft(githubImportPrompt(t_i18n, snapshot.repository, snapshot.commit), { agentId, autoSend: true });
    close();
    navigate("/chat");
  };

  return (
    <Dialog open={open} onOpenChange={(v) => !v && close()}>
      <DialogContent className="max-w-2xl">
        <DialogHeader>
          <DialogTitle>{t_i18n("Import from GitHub")}</DialogTitle>
          <DialogDescription>
            {t_i18n(
              "The assistant reads the repository, explains how its data maps onto a dataset and what its license allows, writes the conversion and imports it once you agree.",
            )}
          </DialogDescription>
        </DialogHeader>

        <DialogBody className="space-y-4">
          <div className="grid gap-3 sm:grid-cols-[1fr_12rem]">
            <div className="space-y-1.5">
              <Label htmlFor={repositoryId}>{t_i18n("Repository")}</Label>
              <Input
                id={repositoryId}
                aria-label={t_i18n("Repository")}
                value={repository}
                onChange={(e) => setRepository(e.target.value)}
                onKeyDown={(e) => e.key === "Enter" && read()}
                placeholder="owner/name"
                autoFocus
              />
              <p className="content-compact text-default-secondary">{t_i18n("owner/name or a github.com link")}</p>
            </div>
            <div className="space-y-1.5">
              <Label htmlFor={refId}>{t_i18n("Branch, tag or commit")}</Label>
              <Input
                id={refId}
                aria-label={t_i18n("Branch, tag or commit")}
                value={ref}
                onChange={(e) => setRef(e.target.value)}
                onKeyDown={(e) => e.key === "Enter" && read()}
                placeholder={t_i18n("Default branch")}
              />
            </div>
          </div>

          <Button
            variant="outline"
            onClick={read}
            disabled={!repository.trim() || tree.isFetching}
            aria-busy={tree.isFetching || undefined}
            className="gap-1.5"
          >
            {tree.isFetching && <Spinner size="sm" tone="inherit" />}
            {!tree.isFetching && <Icon name="folder" size={16} aria-hidden />}
            {t_i18n("Read the repository")}
          </Button>

          {tree.isError && !tree.isFetching && (
            <Alert severity="error" title={t_i18n("The repository could not be read")} description={tree.error.message} />
          )}

          {snapshot && (
            <section aria-label={t_i18n("Repository summary")} className="space-y-3 rounded-sm border border-elevation-subtle p-4">
              <div className="flex flex-wrap items-center gap-2">
                <a
                  href={`https://github.com/${snapshot.repository}/tree/${snapshot.commit}`}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="inline-flex items-center gap-1 font-medium hover:underline"
                >
                  {snapshot.repository}
                  <Icon name="external-link" size={16} aria-hidden />
                </a>
                <Badge variant="outline" className="font-mono-plex" title={snapshot.commit}>
                  {snapshot.ref} @ {snapshot.commit.slice(0, 7)}
                </Badge>
                {snapshot.license && (
                  <Badge variant="outline" className="gap-1">
                    <Icon name="scale" size={16} aria-hidden />
                    {snapshot.license}
                  </Badge>
                )}
              </div>

              <p className="content-base text-default-secondary">
                {t_i18n("{count, plural, one {# file} other {# files}}", { count: snapshot.files.length })}
              </p>
              {folders.length > 0 && (
                <ul className="flex flex-wrap gap-1.5" aria-label={t_i18n("Top-level folders")}>
                  {folders.slice(0, MAX_FOLDERS).map((folder) => (
                    <li key={folder.name}>
                      <Badge variant="secondary" className="gap-1.5 font-mono-plex">
                        {folder.name}
                        <span className="tabular-nums text-default-secondary">{figures.count(folder.count)}</span>
                      </Badge>
                    </li>
                  ))}
                  {folders.length > MAX_FOLDERS && (
                    <li className="content-compact self-center text-default-secondary">
                      {t_i18n("+{count} more", { count: figures.count(folders.length - MAX_FOLDERS) })}
                    </li>
                  )}
                </ul>
              )}

              {!snapshot.license && (
                <Alert
                  severity="warning"
                  title={t_i18n("This repository states no license")}
                  description={t_i18n(
                    "Its data is not free to redistribute: the dataset's description will say it is for internal evaluation only.",
                  )}
                />
              )}
              {snapshot.truncated && (
                <Alert
                  severity="warning"
                  title={t_i18n("GitHub listed only part of this repository")}
                  description={t_i18n("Name the folder that holds the data when the assistant asks.")}
                />
              )}
            </section>
          )}

          {snapshot && !interpreterOn && (
            <Alert
              severity="warning"
              title={t_i18n("The code interpreter is off")}
              description={
                <>
                  {t_i18n("The conversion runs in its sandbox, so the assistant could not preview or import the dataset.")}{" "}
                  <Link to="/settings/security/options" onClick={close} className="text-accent hover:underline">
                    {t_i18n("Turn it on in the security options")}
                  </Link>
                </>
              }
            />
          )}
          {snapshot && !importers.resolving && !agentId && (
            <Alert
              severity="info"
              title={t_i18n("No assistant can import datasets")}
              description={t_i18n("Give an agent the Platform tools, or turn them on for the General Assistant.")}
            />
          )}
        </DialogBody>

        <DialogFooter>
          <Button variant="ghost" onClick={close}>
            {t_i18n("Cancel")}
          </Button>
          <Button onClick={handOff} disabled={!canHandOff} className="gap-1.5">
            <Icon name="sparkles" size={16} aria-hidden />
            {t_i18n("Convert with the assistant")}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
