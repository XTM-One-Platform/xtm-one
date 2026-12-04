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
 * How many of their own sign-ins people see on their profile, platform-wide
 * (Settings > Access and security > Authentication). Enterprise Edition.
 */
import { useState } from "react";

import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { useToast } from "@/components/ui/toast";
import { useLoginHistorySettings, useUpdateLoginHistorySettings } from "@/hooks/api/useLoginHistoryApi";
import { useUnlicensedNotice } from "@/hooks/useEnterpriseUpsell";
import { useAgenticAIEnabled } from "@/hooks/usePlatformConfig";
import { useFormatter } from "@/i18n";

const MAX_COUNT = 50;

export function LoginHistorySettingsCard() {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const licensed = useAgenticAIEnabled();
  const unlicensedNotice = useUnlicensedNotice("loginHistory");
  const { data } = useLoginHistorySettings(licensed);
  const save = useUpdateLoginHistorySettings();
  const [draft, setDraft] = useState<string | null>(null);

  const value = draft ?? (data ? String(data.count) : "");
  const count = Number(value);
  const valid = value.trim() !== "" && Number.isInteger(count) && count >= 0 && count <= MAX_COUNT;

  const onSave = () =>
    save.mutate(
      { count },
      {
        onSuccess: () => {
          setDraft(null);
          toast({ title: t_i18n("Login history setting saved"), variant: "success" });
        },
        onError: () => toast({ title: t_i18n("The login history setting was not saved"), variant: "error" }),
      },
    );

  return (
    <Card data-testid="settings.login-history">
      <CardHeader className="pb-3">
        <CardTitle className="content-base">{t_i18n("Login history")}</CardTitle>
        <CardDescription className="content-compact">
          {unlicensedNotice ?? t_i18n("How many of their own successful sign-ins people see on their profile. 0 hides the history.")}
        </CardDescription>
      </CardHeader>
      {licensed && (
        <CardContent className="pt-0">
          <div className="flex items-end gap-2">
            <div className="space-y-1">
              <Label id="login-history-count-label" htmlFor="login-history-count">{t_i18n("Sign-ins shown")}</Label>
              <Input
                id="login-history-count"
                aria-labelledby="login-history-count-label"
                type="number"
                min={0}
                max={MAX_COUNT}
                className="w-28"
                value={value}
                onChange={(e) => setDraft(e.target.value)}
              />
            </div>
            <Button onClick={onSave} disabled={!valid || draft === null || save.isPending} aria-busy={save.isPending || undefined}>
              {t_i18n("Save")}
            </Button>
          </div>
        </CardContent>
      )}
    </Card>
  );
}
