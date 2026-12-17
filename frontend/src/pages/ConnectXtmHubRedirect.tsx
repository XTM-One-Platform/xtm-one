// SPDX-License-Identifier: Apache-2.0

/**
 * The XTM Hub's Connect product modal opens `/redirect/connect-xtm-hub` (#3605),
 * inbound only: nothing in XTM One links to it. It sits behind the flag and the
 * XTM One mode guard like the Filigran Experience page, and NOT behind the admin
 * guard: a non-administrator needs a page they can reach to be told what to do.
 * Signed out, the sign-in comes back here (`remembersReturnPath`).
 *
 * `xtmHubDeepLinkTarget` decides. An administrator is sent to the XTM Hub
 * section of the Filigran Experience page, whose card opens the Authorize
 * dialog (`useXtmHubConnectLanding`); a trial platform gets the section with no
 * dialog, a non-administrator gets the home page under a "Contact your
 * administrator" dialog (or the plain home page on a trial platform, where nobody
 * can connect). The Hub's `from` parameter is never read: the dialog always
 * shows the configured Hub.
 */
import { Navigate, useNavigate } from "react-router-dom";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { PageSkeleton } from "@/components/ui/skeleton";
import { useAuth } from "@/hooks/useAuth";
import { useXTMLicense } from "@/hooks/usePlatformConfig";
import { useFormatter } from "@/i18n";
import { isTrialLicense, xtmHubDeepLinkTarget } from "@/lib/xtm-hub";

/** Tells a non-administrator to ask an administrator; closing it goes to the plain home page. */
function ContactAdministratorDialog() {
  const { t_i18n } = useFormatter();
  const navigate = useNavigate();
  const close = () => navigate("/", { replace: true });
  return (
    <Dialog open onOpenChange={(open) => !open && close()}>
      <DialogContent size="sm">
        <DialogHeader>
          <DialogTitle>{t_i18n("Contact your administrator")}</DialogTitle>
          <DialogDescription>
            {t_i18n(
              "Only an administrator can connect XTM One to the XTM Hub. Ask your administrator to connect this platform from Administration > Filigran Experience.",
            )}
          </DialogDescription>
        </DialogHeader>
        <DialogFooter>
          <Button variant="secondary" onClick={close}>
            {t_i18n("Close")}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

/** `children` is the home page the non-administrator's dialog is drawn over. */
export default function ConnectXtmHubRedirect({ children }: { children: React.ReactNode }) {
  const { user, isAdmin, isLoading } = useAuth();
  const trial = isTrialLicense(useXTMLicense());
  if (isLoading) return <PageSkeleton />;
  // `isAdmin` is false until `/me` succeeded: with no profile (a failed `/me`) the role is unknown, so no one is told
  // to contact an administrator, an administrator included. The home page, with no dialog and no spinner.
  if (!user) return <Navigate to="/" replace />;
  const target = xtmHubDeepLinkTarget({ isAdmin, trial });
  if (target.action === "land") return <Navigate to={target.path} replace />;
  if (target.action === "home") return <Navigate to="/" replace />;
  return (
    <>
      {children}
      <ContactAdministratorDialog />
    </>
  );
}
