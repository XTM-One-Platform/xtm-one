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

/** An administrator chooses the user external work on a company-managed agent
 *  runs as (#7507). Nobody is picked beforehand, the administrator on the page
 *  included: what the partner will see through the user is said before saving. */

import { useId, useState } from "react";
import { AiDisabledTip } from "@/components/ui/ai-disabled";
import { Button } from "@/components/ui/button";
import { Dialog, DialogBody, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { userSelectOption } from "@/components/ui/entity-select-options";
import { RefusalAlert } from "@/components/ui/refusal-alert";
import { SearchableSelect } from "@/components/ui/searchable-select";
import { SettingsField, settingsFieldHintId } from "@/components/ui/settings-form";
import { useToast } from "@/components/ui/toast";
import { useA2ARunAsModules, useSetA2ARunAs, type A2AExposureStatus } from "@/hooks/api/useA2AApi";
import { useAiActionDisabled } from "@/hooks/useAiDisabled";
import { useFormatter } from "@/i18n";
import { formatList } from "@/lib/format-list";
import type { UserListItem } from "@/types";
import { A2ARunAsModuleLines } from "./A2ARunAsModuleLines";
import { a2aUserLabel } from "./a2a-user-label";

export function A2ARunAsDialog({
  agentId,
  exposure,
  users,
  open,
  onOpenChange,
}: {
  agentId: string;
  exposure: A2AExposureStatus;
  users: UserListItem[];
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const { t_i18n, locale } = useFormatter();
  const { toast } = useToast();
  const fieldId = useId();
  const [picked, setPicked] = useState("");
  // The button that opens this dialog is gated too; AI can go off while it is open.
  const aiOff = useAiActionDisabled();
  const save = useSetA2ARunAs(agentId);
  const modules = useA2ARunAsModules(agentId, open ? picked : null, true);

  const label = a2aUserLabel(users, picked);
  const blocking = modules.data?.blocking ?? [];
  // The user in force can be confirmed only when the earlier choice was reset.
  const unchanged = picked === exposure.run_as_user_id && !exposure.run_as_reset_from_user_id;

  const close = (next: boolean) => {
    if (!next) {
      setPicked("");
      save.reset();
    }
    onOpenChange(next);
  };

  const submit = () =>
    save.mutate(picked, {
      onSuccess: () => {
        toast({ title: t_i18n("External work runs as the chosen user"), variant: "success" });
        close(false);
      },
    });

  return (
    <Dialog open={open} onOpenChange={close}>
      <DialogContent size="md" data-testid="a2a-run-as-dialog">
        <DialogHeader>
          <DialogTitle>{t_i18n("Change who external work runs as")}</DialogTitle>
          <DialogDescription>
            {t_i18n("Tasks from A2A partners run as this user, in this agent and in every agent it calls. The card URL and the partners' credentials stay the same.")}
          </DialogDescription>
        </DialogHeader>
        <DialogBody className="space-y-4">
          <SettingsField
            id={fieldId}
            label={t_i18n("Run external work as")}
            required
            info={t_i18n("The XTM One user whose connections, markings and rights partner tasks use. Example: a service account with read access in OpenCTI. If that user is deactivated, partners can no longer reach this agent until you choose another one.")}
            helper={t_i18n("Prefer a dedicated account that has only the rights partners need.")}
            error={
              blocking.length > 0
                ? t_i18n(
                    "{count, plural, one {{modules} not connected for this user. Connect it for this user, or choose another one.} other {{modules} not connected for this user. Connect them for this user, or choose another one.}}",
                    { count: blocking.length, modules: formatList(blocking, locale) },
                  )
                : undefined
            }
          >
            <SearchableSelect
              id={fieldId}
              aria-label={t_i18n("Run external work as")}
              aria-describedby={settingsFieldHintId(fieldId)}
              aria-invalid={blocking.length > 0 ? true : undefined}
              options={users.filter((user) => user.is_active).map((user) => userSelectOption(user))}
              value={picked}
              onValueChange={(value) => {
                save.reset();
                setPicked(value);
              }}
              disabled={save.isPending}
              placeholder={t_i18n("Search users...")}
            />
          </SettingsField>
          {label && (
            <div className="space-y-2 content-compact" data-testid="a2a-run-as-effects">
              <p>{t_i18n("Partners will see exactly what {user} sees, personal and group-shared data included.", { user: label })}</p>
              <p className="text-default-secondary">{t_i18n("A task already running finishes as the current user.")}</p>
              {exposure.partner_owner_reads && picked !== exposure.run_as_user_id && (
                <p className="text-default-secondary">
                  {t_i18n("\"Partners read fleets and runs as this user\" will be switched off. Switch it on again if partners may read this user's runs.")}
                </p>
              )}
              {modules.isFetching ? (
                <p className="text-default-secondary" role="status">
                  {t_i18n("Checking this user's access to the modules...")}
                </p>
              ) : (
                <A2ARunAsModuleLines modules={modules.data} failed={modules.isError} besideField />
              )}
            </div>
          )}
          {save.isError && <RefusalAlert message={t_i18n("The user could not be changed")} detail={save.error.message} detailOpen />}
        </DialogBody>
        <DialogFooter>
          <Button variant="secondary" onClick={() => close(false)} disabled={save.isPending}>
            {t_i18n("Cancel")}
          </Button>
          <AiDisabledTip>
            <Button
              onClick={submit}
              disabled={aiOff || !picked || unchanged || blocking.length > 0 || modules.isFetching || save.isPending}
              data-testid="a2a-run-as-save"
            >
              {t_i18n("Change user")}
            </Button>
          </AiDisabledTip>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
