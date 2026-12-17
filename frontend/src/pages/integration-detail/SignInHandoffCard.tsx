// SPDX-License-Identifier: Apache-2.0

import { useState } from "react";
import { Icon, Textarea } from "@filigran/design-system";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { useToast } from "@/components/ui/toast";
import { useConfirm } from "@/components/ui/confirm-dialog";
import { useCancelSignInHandoff, useRequestSignInHandoff } from "@/hooks/api/useIntegrationApi";
import { formatShortDate } from "@/lib/utils";
import { useFormatter } from "@/i18n";
import type { Integration } from "@/types";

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
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const [ConfirmEl, confirm] = useConfirm();
  const request = useRequestSignInHandoff();
  const cancel = useCancelSignInHandoff();
  const [person, setPerson] = useState("");
  const [message, setMessage] = useState("");
  const handoff = integration.sign_in_handoff ?? null;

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
            {t_i18n("{name} asks you to sign in to this integration with your own account. You only get the sign-in: nothing else of the integration is shared with you, and this access ends when you are signed in.", { name: handoff.requested_by_name ?? t_i18n("A colleague") })}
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
          setPerson("");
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
                {t_i18n("Pending sign-in by {name}", { name: handoff.signer_name ?? "" })}
              </Badge>
              {handoff.expires_at && (
                <span className="content-caption text-default-secondary">
                  {t_i18n("Until {date}", { date: formatShortDate(handoff.expires_at) })}
                </span>
              )}
            </div>
            <div className="flex gap-2">
              <Button variant="secondary" size="sm" className="gap-1.5" disabled={request.isPending} onClick={() => send(handoff.signer_user_id)}>
                <Icon name="send" size={16} aria-hidden />
                {t_i18n("Ask them again")}
              </Button>
              <Button variant="ghost" size="sm" className="gap-1.5" disabled={cancel.isPending} onClick={() => void handleCancel()}>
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
              if (person.trim()) send(person.trim());
            }}
          >
            <p className="content-compact text-default-secondary">
              {t_i18n("Ask one person to sign this integration in with their own account. They only get the sign-in, are notified with a link, and lose the access once signed in or after 7 days.")}
            </p>
            <div className="space-y-1.5">
              <Label htmlFor="sign-in-handoff-person">{t_i18n("Person (email)")}</Label>
              <Input id="sign-in-handoff-person" aria-label={t_i18n("Person (email)")} type="email" value={person} onChange={(e) => setPerson(e.target.value)} />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="sign-in-handoff-message">{t_i18n("Message (optional)")}</Label>
              <Textarea id="sign-in-handoff-message" rows={2} maxLength={1000} value={message} onChange={(e) => setMessage(e.target.value)} />
            </div>
            <Button type="submit" size="sm" className="gap-1.5" disabled={request.isPending || !person.trim()}>
              <Icon name="send" size={16} aria-hidden />
              {t_i18n("Ask to sign in")}
            </Button>
          </form>
        )}
      </CardContent>
    </Card>
  );
}
