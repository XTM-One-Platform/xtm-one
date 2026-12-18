// SPDX-License-Identifier: Apache-2.0

import { useMemo, useState } from "react";
import { Icon, Textarea } from "@filigran/design-system";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { userSelectOption } from "@/components/ui/entity-select-options";
import { SearchableSelect } from "@/components/ui/searchable-select";
import { SettingsField, settingsFieldHintId } from "@/components/ui/settings-form";
import { useToast } from "@/components/ui/toast";
import { useConfirm } from "@/components/ui/confirm-dialog";
import { useUserDirectory } from "@/hooks/api/useAuthApi";
import { useCancelSignInHandoff, useRequestSignInHandoff } from "@/hooks/api/useIntegrationApi";
import { useFormatter } from "@/i18n";
import type { Integration, UserDirectoryItem } from "@/types";

/**
 * The sign-in handoff of an OAuth integration (#6106).
 *
 * For its owner or an administrator: ask one person to sign it in with their
 * own account, then the pending request (who, until when) with Ask again and
 * Cancel. For the designated signer: what was asked of them and Connect;
 * they get nothing else of the integration.
 */
export function SignInHandoffCard({
  integration,
  canManage,
  onAuthorize,
  authorizing = false,
}: {
  integration: Integration;
  canManage: boolean;
  onAuthorize?: () => void;
  authorizing?: boolean;
}) {
  const { t_i18n, intl } = useFormatter();
  const { toast } = useToast();
  const [ConfirmEl, confirm] = useConfirm();
  const request = useRequestSignInHandoff();
  const cancel = useCancelSignInHandoff();
  const [query, setQuery] = useState("");
  const [picked, setPicked] = useState<UserDirectoryItem | null>(null);
  const [message, setMessage] = useState("");
  const handoff = integration.sign_in_handoff ?? null;
  const searching = !handoff && canManage && integration.auth_type === "oauth";
  const { data: people, isError: searchFailed } = useUserDirectory(searching ? query : "");
  // The answer of the current search, the picked person kept in it.
  const options = useMemo(() => {
    const list = [...(people ?? [])];
    if (picked && !list.some((p) => p.id === picked.id)) list.unshift(picked);
    return list.map((p) => userSelectOption(p));
  }, [people, picked]);

  if (handoff?.is_viewer_signer) {
    return (
      <Card>
        <CardHeader className="pb-3">
          <CardTitle className="content-base flex items-center gap-2">
            <Icon name="key-round" size={16} className="text-accent" aria-hidden />
            {t_i18n("Sign-in requested")}
          </CardTitle>
        </CardHeader>
        <CardContent className="space-y-3">
          <p className="content-compact text-default-secondary">
            {integration.sign_in_only
              ? t_i18n("{name} asks you to sign in to this integration with your own account. You only get the sign-in: nothing else of the integration is shared with you, and this access ends when you are signed in.", { name: handoff.requested_by_name ?? t_i18n("A colleague") })
              // A signer who already reads the row keeps what they had: no sign-in-only access to end.
              : t_i18n("{name} asks you to sign in to this integration with your own account. The request ends once you are signed in.", { name: handoff.requested_by_name ?? t_i18n("A colleague") })}
          </p>
          {handoff.message && (
            <blockquote className="content-compact border-l-2 border-elevation-subtle pl-3">{handoff.message}</blockquote>
          )}
          <Button className="w-full gap-2" onClick={onAuthorize} disabled={!onAuthorize || authorizing || !integration.has_client_id}>
            <Icon name="external-link" size={16} aria-hidden />
            {t_i18n("Connect")}
          </Button>
        </CardContent>
      </Card>
    );
  }

  if (!canManage || integration.auth_type !== "oauth") return null;

  const send = (user: string) => {
    request.mutate(
      { integrationId: integration.id, user, message: message.trim() || undefined },
      {
        onSuccess: () => {
          setPicked(null);
          setQuery("");
          setMessage("");
          toast({ title: t_i18n("Sign-in requested"), description: t_i18n("They were notified with a link to this integration."), variant: "success" });
        },
      },
    );
  };

  const handleCancel = async () => {
    const confirmed = await confirm({
      title: "Cancel the sign-in request?",
      description: "The person is told and loses the sign-in access.",
      confirmLabel: "Cancel request",
      // The keep side is named: "Cancel" beside "Cancel request" reads as the same act.
      cancelLabel: "Keep request",
      variant: "warning",
    });
    if (!confirmed) return;
    cancel.mutate(integration.id, {
      onSuccess: () => toast({ title: t_i18n("Sign-in request cancelled"), variant: "success" }),
    });
  };

  return (
    <Card>
      {ConfirmEl}
      <CardHeader className="pb-3">
        <CardTitle className="content-base flex items-center gap-2">
          <Icon name="key-round" size={16} className="text-accent" aria-hidden />
          {t_i18n("Sign-in by someone else")}
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-3">
        {handoff ? (
          <>
            <div className="flex flex-wrap items-center gap-2">
              <Badge variant="outline" className="content-caption">
                {t_i18n("Pending sign-in by {name}", { name: handoff.signer_name || t_i18n("A colleague") })}
              </Badge>
              {handoff.expires_at && (
                <span className="content-caption text-default-secondary">
                  {t_i18n("Until {date}", { date: intl.formatDate(handoff.expires_at, { month: "short", day: "numeric" }) })}
                </span>
              )}
            </div>
            <div className="flex gap-2">
              <Button variant="secondary" className="gap-1.5" disabled={request.isPending} onClick={() => send(handoff.signer_user_id)}>
                <Icon name="send" size={16} aria-hidden />
                {t_i18n("Ask them again")}
              </Button>
              <Button variant="ghost" className="gap-1.5" disabled={cancel.isPending} onClick={() => void handleCancel()}>
                <Icon name="x" size={16} aria-hidden />
                {t_i18n("Cancel request")}
              </Button>
            </div>
          </>
        ) : (
          <form
            className="space-y-3"
            onSubmit={(event) => {
              event.preventDefault();
              if (picked) send(picked.id);
            }}
          >
            <p className="content-compact text-default-secondary">
              {t_i18n("Ask one person to sign this integration in with their own account. They only get the sign-in, are notified with a link, and lose the access once signed in or after 7 days.")}
            </p>
            <SettingsField
              id="sign-in-handoff-person"
              label={t_i18n("Person")}
              helper={t_i18n("Any active account. They get a notification with a link to sign in, and nothing else of this integration.")}
              error={searchFailed ? t_i18n("The search failed. Try again.") : undefined}
            >
              <SearchableSelect
                id="sign-in-handoff-person"
                aria-label={t_i18n("Person")}
                aria-describedby={settingsFieldHintId("sign-in-handoff-person")}
                options={options}
                value={picked?.id ?? ""}
                onValueChange={(value) => {
                  const next = (people ?? []).find((p) => p.id === value) ?? (picked?.id === value ? picked : null);
                  setPicked(next);
                }}
                onSearchChange={setQuery}
                placeholder={t_i18n("Search by name or email")}
                emptyMessage={query.trim().length < 2 ? t_i18n("Type at least 2 characters") : t_i18n("No one found")}
              />
            </SettingsField>
            <SettingsField
              id="sign-in-handoff-message"
              label={t_i18n("Message (optional)")}
              helper={t_i18n("Shown to them in their notification.")}
            >
              <Textarea
                id="sign-in-handoff-message"
                aria-label={t_i18n("Message (optional)")}
                aria-describedby={settingsFieldHintId("sign-in-handoff-message")}
                rows={2}
                maxLength={1000}
                value={message}
                onChange={(e) => setMessage(e.target.value)}
              />
            </SettingsField>
            <Button type="submit" className="gap-1.5" disabled={request.isPending || !picked}>
              <Icon name="send" size={16} aria-hidden />
              {t_i18n("Ask to sign in")}
            </Button>
          </form>
        )}
      </CardContent>
    </Card>
  );
}
