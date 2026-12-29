// SPDX-License-Identifier: Apache-2.0

import { useId, useState } from "react";
import { Spinner } from "@filigran/design-system";

import { Button } from "@/components/ui/button";
import { CopyIconButton } from "@/components/ui/copy-icon-button";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { RefusalAlert } from "@/components/ui/refusal-alert";
import { SettingsField, focusFirstInvalidField, settingsFieldHintId } from "@/components/ui/settings-form";
import { TagInput } from "@/components/ui/tag-input";
import { useRegisterMcpClient } from "@/hooks/api/useRegisteredMcpClientsApi";
import { useFormatter } from "@/i18n";
import type { RegisteredMcpClient } from "@/types";

/** What the server accepts (`services/mcp_oauth_clients.py`). */
const NAME_MAX_LENGTH = 200;
const MAX_REDIRECT_URIS = 10;
const MAX_URI_LENGTH = 512;
const LOOPBACK_HOSTS = ["localhost", "127.0.0.1", "[::1]"];

/** HTTPS, or this computer over HTTP too, without a fragment. */
export function redirectUriAllowed(uri: string): boolean {
  if (uri.includes("#") || !/^https?:\/\//i.test(uri)) return false;
  try {
    const { protocol, hostname } = new URL(uri);
    return protocol === "https:" || LOOPBACK_HOSTS.includes(hostname);
  } catch {
    return false;
  }
}

/** Registers an MCP client by hand, then shows the client ID to paste in the application. */
export function RegisterMcpClientDialog({ onClose }: { onClose: () => void }) {
  const { t_i18n } = useFormatter();
  const [registered, setRegistered] = useState<RegisteredMcpClient | null>(null);
  return (
    <Dialog open onOpenChange={(next) => !next && onClose()}>
      <DialogContent className="max-w-lg" data-testid="register-mcp-client">
        <DialogHeader>
          <DialogTitle>{registered ? t_i18n("MCP client registered") : t_i18n("Register an MCP client")}</DialogTitle>
          <DialogDescription>
            {registered
              ? t_i18n("Paste this client ID in {name}. It has no client secret: leave that field empty.", { name: registered.client_name ?? "" })
              : t_i18n("For an application that signs people in with OAuth and asks for a client ID.")}
          </DialogDescription>
        </DialogHeader>
        {registered ? <ClientIdStep client={registered} onClose={onClose} /> : <RegistrationForm onRegistered={setRegistered} onClose={onClose} />}
      </DialogContent>
    </Dialog>
  );
}

function ClientIdStep({ client, onClose }: { client: RegisteredMcpClient; onClose: () => void }) {
  const { t_i18n } = useFormatter();
  return (
    <div className="space-y-4">
      <div className="space-y-1.5">
        <p className="content-base font-medium">{t_i18n("Client ID")}</p>
        <div className="flex items-center gap-2">
          <code
            data-testid="registered-mcp-client-id"
            className="min-w-0 flex-1 select-all break-all rounded-sm bg-elevation-hover px-3 py-2 font-mono-plex content-base"
          >
            {client.client_id}
          </code>
          <CopyIconButton value={client.client_id} label={t_i18n("Copy the client ID")} className="shrink-0" />
        </div>
        <p className="content-compact text-default-secondary">{t_i18n("The client ID stays available in the list.")}</p>
      </div>
      <div className="flex justify-end">
        {/* The step replaced the field that held focus. */}
        <Button type="button" autoFocus onClick={onClose}>
          {t_i18n("Done")}
        </Button>
      </div>
    </div>
  );
}

function RegistrationForm({ onRegistered, onClose }: { onRegistered: (client: RegisteredMcpClient) => void; onClose: () => void }) {
  const { t_i18n } = useFormatter();
  const register = useRegisterMcpClient();
  const nameId = useId();
  const urisId = useId();
  const [name, setName] = useState("");
  const [uris, setUris] = useState<string[]>([]);
  const [submitted, setSubmitted] = useState(false);

  const refused = uris.filter((uri) => uri.length > MAX_URI_LENGTH || !redirectUriAllowed(uri));
  // A name of invisible characters alone shows as no name.
  const nameError = /[^\p{C}\p{Z}]/u.test(name) ? null : t_i18n("Enter a name.");
  const urisProblem = (entries: string[]) => {
    if (entries.length === 0) return t_i18n("Add at least one redirect URI.");
    if (entries.length > MAX_REDIRECT_URIS) return t_i18n("Add {max} redirect URIs at most.", { max: MAX_REDIRECT_URIS });
    if (entries.some((uri) => uri.length > MAX_URI_LENGTH)) return t_i18n("A redirect URI holds {max} characters at most.", { max: MAX_URI_LENGTH });
    return entries.every(redirectUriAllowed) ? null : t_i18n("Use an https address, or http for localhost only, without a # part.");
  };
  // An address refused by the rule is said at once; what is missing, once submitted.
  const urisError = submitted || refused.length > 0 ? urisProblem(uris) : null;

  const submit = () => {
    setSubmitted(true);
    // An address typed and not yet turned into an entry counts.
    const typed = (document.getElementById(urisId) as HTMLInputElement | null)?.value.trim();
    const entries = typed && !uris.includes(typed) ? [...uris, typed] : uris;
    setUris(entries);
    const urisInvalid = urisProblem(entries);
    if (nameError || urisInvalid) {
      focusFirstInvalidField([nameError && nameId, urisInvalid && urisId]);
      return;
    }
    register.mutate(
      { name: name.trim(), redirect_uris: entries },
      // The button that held focus was disabled while the request ran.
      { onSuccess: onRegistered, onError: () => document.getElementById(nameId)?.focus() },
    );
  };

  return (
    <form
      noValidate
      className="min-w-0 space-y-4"
      onSubmit={(event) => {
        event.preventDefault();
        submit();
      }}
    >
      <SettingsField
        id={nameId}
        required
        label={t_i18n("Name")}
        helper={t_i18n("People see it when the application asks for their authorization.")}
        info={t_i18n("The application's name, as people know it. Example: n8n production. It is shown on the authorization page, in this list and in each person's authorized applications.")}
        error={submitted && nameError ? nameError : undefined}
      >
        <Input
          id={nameId}
          aria-label={t_i18n("Name")}
          value={name}
          aria-describedby={settingsFieldHintId(nameId)}
          placeholder={t_i18n("For example: n8n production")}
          onChange={(event) => setName(event.target.value.slice(0, NAME_MAX_LENGTH))}
        />
      </SettingsField>
      <SettingsField
        id={urisId}
        required
        label={t_i18n("Redirect URIs")}
        helper={t_i18n("Copy it from the application, then press Enter to add it.")}
        info={t_i18n("Where people are sent back once they authorized the application, also called callback or redirect URL. It must match exactly what the application sends. For an application on a person's computer, http://localhost without a port accepts any port.")}
        error={urisError ?? undefined}
      >
        <TagInput
          id={urisId}
          aria-describedby={settingsFieldHintId(urisId)}
          aria-invalid={urisError !== null}
          invalidTags={refused}
          value={uris}
          onChange={setUris}
          preserveCase
          suggestFromPlatformTags={false}
          placeholder="https://app.example.com/oauth/callback"
          className="[overflow-wrap:anywhere]"
        />
      </SettingsField>
      {register.isError && <RefusalAlert message={t_i18n("The client was not registered. Check the name and the redirect URIs, then try again.")} />}
      <div className="flex justify-end gap-2 pt-2">
        <Button type="button" variant="secondary" onClick={onClose}>
          {t_i18n("Cancel")}
        </Button>
        <Button type="submit" className="gap-1.5" disabled={register.isPending} aria-busy={register.isPending || undefined}>
          {register.isPending && <Spinner size="sm" tone="inherit" />}
          {t_i18n("Register")}
        </Button>
      </div>
    </form>
  );
}
