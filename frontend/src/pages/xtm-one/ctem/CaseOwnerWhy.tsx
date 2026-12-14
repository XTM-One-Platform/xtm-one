// SPDX-License-Identifier: Apache-2.0

/**
 * Why a CTEM case has its owner (#2571): the info button next to the owner in the
 * case header. The backend answers the routing basis as data (`owner_basis`,
 * ctem_case_owner.owner_details) and this file words it in the reader's language,
 * never the sentence stored on the owner event. The other asset group owners who
 * contribute are listed by name. A fallback (instance default, CTEM decider, kept)
 * says where owners are set, so a wrong routing is diagnosable and fixable.
 */
import { Icon } from "@filigran/design-system";
import { InfoPopover } from "@/components/ui/info-popover";
import type { CtemCaseOwnerBasis, CtemCaseOwnerContributor, CtemCaseOwnerRoute, CtemCaseOwnerTeam } from "@/hooks/api/useCtemCasesApi";
import { useFormatter } from "@/i18n";
import { ownerBasisSentences, ownerRouteLine } from "./case-owner-why";

/** The info button next to a case owner; nothing when there is nothing to explain. */
export function CaseOwnerWhy({
  basis,
  contributors,
  personName,
  teamName = () => null,
  team = null,
  route = null,
}: {
  basis: CtemCaseOwnerBasis | null | undefined;
  /** #5355: how the owner was set (routing version and fallback, or the person), said first in one line. */
  route?: CtemCaseOwnerRoute | null;
  contributors: CtemCaseOwnerContributor[] | undefined;
  personName: (id: string) => string | null;
  /** The name of a team contributor (#5271: a team owns some of the case's assets, no person for it). */
  teamName?: (id: string) => string | null;
  /** The owning team (#2586, `owningTeam`): the basis is then worded for the team (#5271: no lead). */
  team?: CtemCaseOwnerTeam | null;
}) {
  const { t_i18n } = useFormatter();
  const others = contributors ?? [];
  const how = ownerRouteLine(route, t_i18n, personName);
  if (!basis && !how && others.length === 0) return null;
  return (
    <InfoPopover
      label={t_i18n("Why this owner")}
      icon={<Icon name="info" size={16} />}
      heading={t_i18n("Why this owner")}
      width={320}
      align="start"
      triggerClassName="inline-flex shrink-0 items-center justify-center text-default-secondary transition-colors hover:text-accent"
      popoverClassName="p-3"
      triggerTestId="ctem-case-owner-why"
      popoverTestId="ctem-case-owner-why-popover"
    >
      <div className="space-y-2 content-compact text-default-secondary">
        {/* #5355: the one line of why first (routing or person, fallback), then the rule that picked the owner. */}
        {how && (
          <p className="font-medium text-default-primary" data-testid="ctem-case-owner-route">
            {how}
          </p>
        )}
        {basis && ownerBasisSentences(basis, t_i18n, team).map((s) => <p key={s}>{s}</p>)}
        {others.length > 0 && (
          <div className="space-y-1">
            <p className="font-medium text-default-primary">{t_i18n("Also involved")}</p>
            <ul className="space-y-0.5">
              {others.map((c) => {
                const key = c.group_id ?? c.user_id ?? "";
                const name = c.group_id
                  ? (teamName(c.group_id) ?? t_i18n("Deleted team"))
                  : ((c.user_id ? personName(c.user_id) : null) ?? t_i18n("A person you cannot see"));
                return (
                  <li key={key} data-testid="ctem-case-owner-contributor">
                    {c.group ? t_i18n("{name}, owner of the asset group {group}", { name, group: c.group }) : name}
                  </li>
                );
              })}
            </ul>
          </div>
        )}
      </div>
    </InfoPopover>
  );
}
