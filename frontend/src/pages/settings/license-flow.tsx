// SPDX-License-Identifier: Apache-2.0

import { useId, useRef, useState, type ReactNode } from "react";
import { Icon, Spinner } from "@filigran/design-system";
import { Button } from "@/components/ui/button";
import { useConfirm } from "@/components/ui/confirm-dialog";
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { SettingsField, settingsFieldHintId } from "@/components/ui/settings-form";
import { useToast } from "@/components/ui/toast";
import { useUpdatePlatformSettings } from "@/hooks/api/useAiAdoptionApi";
import { useFormatter } from "@/i18n";
import { FIELD_FOCUS_RING } from "@/lib/field-focus-ring";
import { FILIGRAN_CONTACT_URL } from "@/lib/constants";

/**
 * The install, update and remove flow of the Filigran license, in one place:
 * the Settings > Platform card (Copilot mode) and the Filigran Experience
 * Enterprise Edition card (XTM One mode) both draw their buttons and call `openInstall` / `removeLicense`, and
 * render `LicenseDialogs` once (the `useConfirm` `[element, action]` pattern).
 *
 * Both go through `PUT /settings/platform { enterprise_license }`, whose 400
 * `detail` is the actionable message shown inline under the certificate field.
 * `useUpdatePlatformSettings` already refreshes `platform-settings` and
 * `platform-config`; `onSaved` is for a caller that has more to refresh.
 */
export function useLicenseFlow({
  hasLicense,
  hasEnvLicense,
  onSaved,
}: {
  /** A valid license is in force: the form reads "Update" instead of "Install". */
  hasLicense: boolean;
  /** `ENTERPRISE_LICENSE` is set: the form warns it takes priority over the database. */
  hasEnvLicense: boolean;
  onSaved?: () => void;
}) {
  const { t_i18n } = useFormatter();
  const update = useUpdatePlatformSettings();
  const { toast } = useToast();
  const [showInstall, setShowInstall] = useState(false);
  const [pem, setPem] = useState("");
  const [error, setError] = useState<string | null>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const pemId = useId();
  const [ConfirmEl, confirm] = useConfirm();

  const openInstall = () => {
    setPem("");
    setError(null);
    setShowInstall(true);
  };

  // The certificate is checked on the server: while that runs, a close request
  // (Escape, the close button) is ignored, or a refusal would land on a form
  // nobody sees. A click outside never closes the form (see `onInteractOutside`
  // below): a pasted certificate is long and not worth losing to a stray click.
  const onInstallOpenChange = (open: boolean) => {
    if (!open && update.isPending) return;
    setShowInstall(open);
  };

  const handleInstall = () => {
    const val = textareaRef.current?.value || pem;
    if (!val.trim()) {
      // Required field: an empty submit shows the inline error and keeps
      // the focus in the textarea, never a silent no-op.
      setError(t_i18n("Paste the license certificate."));
      textareaRef.current?.focus();
      return;
    }
    setError(null);
    update.mutate(
      { enterprise_license: val } as Record<string, unknown>,
      {
        onSuccess: () => {
          setShowInstall(false);
          setPem("");
          setError(null);
          onSaved?.();
        },
        onError: (err: Error) => {
          setError(err.message || t_i18n("Failed to save license"));
          textareaRef.current?.focus();
        },
      },
    );
  };

  const removeLicense = async () => {
    const ok = await confirm({
      title: t_i18n("Remove Enterprise License"),
      description: t_i18n("This will remove the database-stored license and its agentic capacity. Unless a license is set via environment variable, the deployment keeps Enterprise Edition only through a connected Enterprise Edition platform (with the included allowance), and otherwise falls back to Community Edition with AI off. Are you sure?"),
      confirmLabel: t_i18n("Remove License"),
      variant: "danger",
    });
    if (!ok) return;
    update.mutate(
      { enterprise_license: "" } as Record<string, unknown>,
      {
        onSuccess: () => {
          onSaved?.();
        },
        // No form is open here to carry the message: a refused removal is a toast.
        onError: (err: Error) => {
          toast({ title: t_i18n("Failed to remove license"), description: err.message, variant: "error" });
        },
      },
    );
  };

  const LicenseDialogs: ReactNode = (
    <>
      <Dialog open={showInstall} onOpenChange={onInstallOpenChange}>
        <DialogContent size="md" className="max-w-lg" onInteractOutside={(event) => event.preventDefault()}>
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2 text-base">
              <Icon name="key-round" size={16} className="text-accent" />
              {hasLicense ? t_i18n("Update Enterprise License") : t_i18n("Install Enterprise License")}
            </DialogTitle>
            <DialogDescription className="sr-only">
              {t_i18n("The certificate is checked when you save. An invalid or expired certificate is refused and the current license stays in place.")}
            </DialogDescription>
          </DialogHeader>
          <DialogBody className="space-y-4">
            {hasEnvLicense && (
              <div className="rounded-sm bg-feedback-alert-primary/[0.06] border border-feedback-alert-primary/20 p-2.5 flex items-start gap-2">
                <Icon name="triangle-alert" size={16} className="text-feedback-warning-primary shrink-0 mt-0.5" />
                <p className="content-compact text-default-secondary">
                  {t_i18n("The")} <code className="text-feedback-warning-primary">ENTERPRISE_LICENSE</code> {t_i18n("environment variable is set and will take priority. The database license will only be used if the environment variable is removed.")}
                </p>
              </div>
            )}
            <SettingsField
              id={pemId}
              label={t_i18n("License certificate (PEM)")}
              helper={t_i18n("The whole certificate Filigran sent you, from the BEGIN CERTIFICATE line to the END CERTIFICATE line.")}
              info={t_i18n("The certificate is checked when you save. An invalid or expired certificate is refused and the current license stays in place.")}
              error={error}
              required
            >
              <textarea
                id={pemId}
                ref={textareaRef}
                defaultValue={pem}
                onChange={(e) => setPem(e.target.value)}
                aria-describedby={settingsFieldHintId(pemId)}
                placeholder={`-----BEGIN CERTIFICATE-----\n${t_i18n("Paste your Filigran license PEM here...")}\n-----END CERTIFICATE-----`}
                className={`w-full h-40 rounded-sm bg-elevation-default border border-elevation-subtle px-3 py-2 content-base font-mono-plex placeholder:text-default-secondary ${FIELD_FOCUS_RING} resize-none aria-[invalid=true]:border-feedback-error-primary`}
              />
            </SettingsField>
            <div className="rounded-sm bg-accent/5 border border-accent/10 p-3 space-y-1.5">
              <p className="content-compact text-default-secondary">
                {t_i18n("Don't have a license?")}{" "}
                <a href={FILIGRAN_CONTACT_URL} target="_blank" rel="noreferrer" className="text-accent hover:underline">
                  {t_i18n("Contact Filigran")}
                </a>{" "}
                {t_i18n("to purchase one.")}
              </p>
              <p className="content-compact text-default-secondary">
                {t_i18n("You can also set the")} <code className="text-accent">ENTERPRISE_LICENSE</code>{" "}
                {t_i18n("environment variable and restart the platform.")}
              </p>
            </div>
          </DialogBody>
          <DialogFooter>
            <Button variant="ghost" onClick={() => setShowInstall(false)} disabled={update.isPending}>
              {t_i18n("Cancel")}
            </Button>
            <Button
              onClick={handleInstall}
              disabled={update.isPending} aria-busy={update.isPending || undefined}>
              {update.isPending && <Spinner size="sm" tone="inherit" />}{!update.isPending && <Icon name="shield-check" size={16} className="mr-1.5" />}
              {update.isPending ? t_i18n("Validating...") : hasLicense ? t_i18n("Update License") : t_i18n("Install License")}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
      {ConfirmEl}
    </>
  );

  return { openInstall, removeLicense, pending: update.isPending, LicenseDialogs };
}
