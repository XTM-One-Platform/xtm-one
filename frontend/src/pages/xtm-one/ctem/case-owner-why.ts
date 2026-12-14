// SPDX-License-Identifier: Apache-2.0

import type { CtemCaseOwnerBasis, CtemCaseOwnerRoute, CtemCaseOwnerTeam } from "@/hooks/api/useCtemCasesApi";

type Translate = (key: string, values?: Record<string, string | number>) => string;

/**
 * The team owning a case (#2577; alone since #5271): `owner_group_id`, named by *liveName* (the
 * group as it is now), else by the routing basis that names it. ``null`` when a person owns it.
 */
export function owningTeam(
  basis: CtemCaseOwnerBasis | null | undefined,
  ownerGroupId: string | null | undefined,
  liveName: string | null = null,
): CtemCaseOwnerTeam | null {
  if (!ownerGroupId) return null;
  const named = basis && "team" in basis && basis.team && basis.team.id === ownerGroupId ? basis.team.name : null;
  const name = liveName ?? named;
  return name ? { id: ownerGroupId, name } : null;
}

/**
 * The sentences explaining why a case has its owner (pure, #2571): the reason
 * worded from the `owner_basis` data, then, on a fallback, where owners are set.
 * A team owner (#2586) is named as the owner; it has no lead (#5271).
 */
export function ownerBasisSentences(basis: CtemCaseOwnerBasis, t: Translate, team: CtemCaseOwnerTeam | null = null): string[] {
  const fallbackHint = t("Set an owner on the asset groups in Inventory to route cases to the teams that fix them.");
  switch (basis.kind) {
    case "asset_group":
      if (team) {
        return [
          basis.affected
            ? t("The team {team} owns the asset group {group}, which holds {assets} of the {affected, plural, one {# affected asset} other {# affected assets}}.", {
                team: team.name,
                group: basis.name,
                assets: basis.assets,
                affected: basis.affected,
              })
            : t("The team {team} owns the asset group {group}, which holds {assets, plural, one {# affected asset} other {# affected assets}}.", {
                team: team.name,
                group: basis.name,
                assets: basis.assets,
              }),
        ];
      }
      return [
        basis.affected
          ? t("Owner of the asset group {group}, which holds {assets} of the {affected, plural, one {# affected asset} other {# affected assets}}.", {
              group: basis.name,
              assets: basis.assets,
              affected: basis.affected,
            })
          : t("Owner of the asset group {group}, which holds {assets, plural, one {# affected asset} other {# affected assets}}.", {
              group: basis.name,
              assets: basis.assets,
            }),
      ];
    case "asset":
      if (team) {
        return [
          basis.affected
            ? t("The team {team} is set as the owner of {assets} of the {affected, plural, one {# affected asset} other {# affected assets}}.", {
                team: team.name,
                assets: basis.assets,
                affected: basis.affected,
              })
            : t("The team {team} is set as the owner of {assets, plural, one {# affected asset} other {# affected assets}}.", {
                team: team.name,
                assets: basis.assets,
              }),
        ];
      }
      return [
        basis.affected
          ? t("Set as the owner of {assets} of the {affected, plural, one {# affected asset} other {# affected assets}}.", {
              assets: basis.assets,
              affected: basis.affected,
            })
          : t("Set as the owner of {assets, plural, one {# affected asset} other {# affected assets}}.", { assets: basis.assets }),
      ];
    case "primary_asset":
      if (team) {
        return [
          t("The team {team} is accountable for the primary asset {name}, which the case reaches. No affected asset group has an owner.", {
            team: team.name,
            name: basis.name,
          }),
        ];
      }
      return [t("Accountable for the primary asset {name}, which the case reaches. No affected asset group has an owner.", { name: basis.name })];
    case "default":
      return [t("No asset group or primary asset owner was found: the instance default owner."), fallbackHint];
    case "decider": {
      const who =
        basis.source === "decide_group"
          ? t("No asset group or primary asset owner was found: a member of a group that decides CTEM.")
          : t("No asset group or primary asset owner was found: an administrator, as no group decides CTEM.");
      const first =
        basis.candidates > 1
          ? [t("The first of {count, plural, one {# candidate} other {# candidates}} by account creation.", { count: basis.candidates })]
          : [];
      return [who, ...first, fallbackHint];
    }
    case "kept":
      return [t("No owner was found: the current owner is kept."), fallbackHint];
    case "person":
    case "team":
      if (team) return [t("A person gave this case to the team {team}.", { team: team.name })];
      return [t("Set by a person.")];
  }
}

/**
 * The one line of why of a case owner (#5355): the routing that set it, with its version and
 * whether it fell back, or the person who set it by name; null when the API says nothing.
 */
export function ownerRouteLine(route: CtemCaseOwnerRoute | null | undefined, t: Translate, personName: (id: string) => string | null): string | null {
  if (!route) return null;
  if (route.set_by) return t("Set by {name}", { name: personName(route.set_by) ?? t("a person") });
  if (route.version !== null) {
    return route.fallback
      ? t("Routed by the case routing (version {version}), as a fallback", { version: route.version })
      : t("Routed by the case routing (version {version})", { version: route.version });
  }
  return route.fallback ? t("Routed by the case routing, as a fallback") : t("Routed by the case routing");
}
