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
 * "Transfer ownership": give an agent or a fleet to another person.
 *
 * The person is searched in the user directory (`GET /users/directory`, two
 * letters at least, active accounts, never the reader); "Keep edit access"
 * leaves the former owner an edit grant. The fleet dialog adds its own field
 * (the member agents) as `children`, and what the transfer would stop as
 * `review`. Who may open it is the server's `can_transfer`: the owner or an
 * administrator.
 *
 * Every field is a `SettingsField` (frontend-design-system.md, Forms).
 */
import { useMemo, useState, type ReactNode } from "react";
import { Icon, Spinner } from "@filigran/design-system";

import { AiDisabledTip } from "@/components/ui/ai-disabled";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { userSelectOption } from "@/components/ui/entity-select-options";
import { RefusalAlert } from "@/components/ui/refusal-alert";
import { SearchableSelect } from "@/components/ui/searchable-select";
import { SettingsField, SettingsSwitchField, settingsFieldHintId } from "@/components/ui/settings-form";
import type { TransferRefusal } from "@/components/ui/transfer-ownership-form";
import { useUserDirectory } from "@/hooks/api/useAuthApi";
import { useFormatter } from "@/i18n";
import type { UserDirectoryItem } from "@/types";

export interface TransferOwnershipChoice {
  userId: string;
  keepAccess: boolean;
}

/**
 * The words of a work that opens for administrators only (the Evaluation
 * module): only an administrator may own it, and the former owner, an
 * administrator, keeps opening it whatever the switch; the switch decides
 * whether it stays in their lists. @i18n-keys
 */
const ADMIN_ONLY_COPY = {
  personHelper: "Search by name or email, two letters at least. Only an administrator can own it.",
  keepHelper: "It stays in your lists after the transfer.",
  keepInfo:
    "On: you are added to its sharing with the Can edit level, so it stays in your lists. Off: it leaves your lists unless it is shared with you another way. As an administrator, you can still open it.",
} as const;

export function TransferOwnershipDialog({
  open,
  onOpenChange,
  title,
  description,
  pending,
  error,
  onSubmit,
  onReset,
  idPrefix,
  aiUnavailable = false,
  adminOnly = false,
  onPersonChange,
  review,
  blocked = false,
  children,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  title: string;
  description: string;
  pending: boolean;
  /** The refusal of the last attempt, shown above the buttons. */
  error: TransferRefusal | null;
  onSubmit: (choice: TransferOwnershipChoice) => void;
  /** Called when the person changes a field or closes the dialog: clear the refusal. */
  onReset: () => void;
  /** Distinguishes the field ids of the agent and the fleet dialog. */
  idPrefix: string;
  /**
   * The transfer route sits behind the AI gate and AI is off: Transfer is
   * visibly unavailable, with the reason on hover (`useAiActionDisabled`).
   */
  aiUnavailable?: boolean;
  /** The work opens for administrators only: the new owner must be one, and the former owner keeps opening it. */
  adminOnly?: boolean;
  /** The person picked, `null` once the dialog closes: what a `review` reads. */
  onPersonChange?: (userId: string | null) => void;
  /** What the transfer would change, shown under the fields before it is sent. */
  review?: ReactNode;
  /** The review is still being read, or it says the transfer would be refused. */
  blocked?: boolean;
  /** Fields of the entity's own, under the person and above "Keep edit access". */
  children?: ReactNode;
}) {
  const { t_i18n } = useFormatter();
  const [query, setQuery] = useState("");
  const [picked, setPicked] = useState<UserDirectoryItem | null>(null);
  const [keepAccess, setKeepAccess] = useState(false);
  const { data: people, isError } = useUserDirectory(query);

  // The answer of the current search, the picked person kept in it.
  const options = useMemo(() => {
    const list = [...(people ?? [])];
    if (picked && !list.some((p) => p.id === picked.id)) list.unshift(picked);
    return list.map((p) => userSelectOption(p));
  }, [people, picked]);

  const close = (next: boolean) => {
    if (!next) {
      setQuery("");
      setPicked(null);
      setKeepAccess(false);
      onPersonChange?.(null);
      onReset();
    }
    onOpenChange(next);
  };

  const personId = `${idPrefix}-transfer-person`;
  const keepId = `${idPrefix}-transfer-keep`;

  return (
    <Dialog open={open} onOpenChange={close}>
      <DialogContent className="max-h-[90vh] max-w-lg overflow-y-auto">
        <DialogHeader>
          <DialogTitle>{title}</DialogTitle>
          <DialogDescription>{description}</DialogDescription>
        </DialogHeader>

        <form
          className="space-y-4"
          onSubmit={(e) => {
            e.preventDefault();
            if (picked && !aiUnavailable && !blocked) onSubmit({ userId: picked.id, keepAccess });
          }}
        >
          <SettingsField
            id={personId}
            label={t_i18n("New owner")}
            helper={adminOnly ? t_i18n(ADMIN_ONLY_COPY.personHelper) : t_i18n("Search by name or email, two letters at least.")}
            info={t_i18n("The person who will own it. Example: a colleague who takes over this work. They can edit, share and delete it from now on. Only active accounts are listed.")}
            error={isError ? t_i18n("The search failed. Try again.") : undefined}
          >
            <SearchableSelect
              id={personId}
              aria-label={t_i18n("New owner")}
              aria-describedby={settingsFieldHintId(personId)}
              options={options}
              value={picked?.id ?? ""}
              onValueChange={(value) => {
                onReset();
                const next = (people ?? []).find((p) => p.id === value) ?? (picked?.id === value ? picked : null);
                setPicked(next);
                onPersonChange?.(next?.id ?? null);
              }}
              onSearchChange={setQuery}
              placeholder={t_i18n("Search by name or email")}
              emptyMessage={query.trim().length < 2 ? t_i18n("Type at least 2 characters") : t_i18n("No one found")}
            />
          </SettingsField>

          {children}

          <SettingsSwitchField
            id={keepId}
            label={t_i18n("Keep edit access")}
            helper={
              adminOnly
                ? t_i18n(ADMIN_ONLY_COPY.keepHelper)
                : t_i18n("You can still edit it after the transfer, without its chats.")
            }
            info={
              adminOnly
                ? t_i18n(ADMIN_ONLY_COPY.keepInfo)
                : t_i18n("On: you are added to its sharing with the Can edit level. Off: you lose access unless it is shared with you another way, such as through a group.")
            }
            checked={keepAccess}
            onCheckedChange={(checked) => {
              onReset();
              setKeepAccess(checked);
            }}
          />

          {review}

          {error && <RefusalAlert message={error.message} detail={error.detail} detailOpen={error.detailOpen} />}

          <div className="sticky -bottom-6 -mb-6 flex justify-end gap-2 bg-elevation-default pb-6 pt-2">
            <Button type="button" variant="secondary" onClick={() => close(false)}>
              {t_i18n("Cancel")}
            </Button>
            <AiDisabledTip wrap={aiUnavailable}>
              <Button
                type="submit"
                className="gap-1.5"
                disabled={!picked || pending || aiUnavailable || blocked}
                aria-busy={pending || undefined}
              >
                {pending && <Spinner size="sm" tone="inherit" />}
                {!pending && <Icon name="arrow-right-left" size={16} aria-hidden />}
                {t_i18n("Transfer")}
              </Button>
            </AiDisabledTip>
          </div>
        </form>
      </DialogContent>
    </Dialog>
  );
}
