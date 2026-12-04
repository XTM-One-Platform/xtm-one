# ADR Administrator Oversight

Status: Accepted. Decided by Samuel Hassine, 4 Dec 2026
Scope: who can see, edit or administer what on the platform: roles, administrator reach, sharing tiers, ownership, visibility filters (`backend/app/api/v1/helpers.py`, admin flags on models, the Visibility section of `AGENTS.md`, `dev-docs/reference/entities.md`)
Reviewed in refinement: not applicable, a governance decision

## Context

Visibility follows three tiers for every user: own, shared (group or user, at a `read_only`, `config` or `config_with_chats` tier) and company-managed. Administrators see and edit everything: only library lists and pickers stay three-tier for them, and they already read every trace.

On 4 Dec 2026 two pull requests removed administrators' reach to colleagues' personal integrations: no open, edit, ownership transfer or delete, names hidden in exports. They came from an issue filed as a bug, and changed the documented contract ("Admins see and edit everything") inside the same change. No decision was recorded anywhere. They were reverted.

Who can see, edit or administer what is not a bug. It decides how the organisation governs its platform, and it was changed without anyone deciding it.

## Decision

Administrators keep full oversight of every object on the platform, integrations included. An administrator can see, open, edit, fix over-sharing, transfer ownership, disable and delete any object, whoever owns it.

A change to who can see, edit or administer what is a governance change, never a bug fix. It needs a new ADR under `dev-docs/ADRs/`, approved by Samuel Hassine, naming the decision-maker and the why, before any code. The pull request links that ADR and carries the `governance-decision` label, which only an approver applies.

An agent or a contributor who opens an issue asking for such a change stops at the issue and asks for the decision.

## Rationale

- Governance: the organisation answers for every object on its platform, its credentials included. Someone must be able to see and act on all of it.
- Support: when an owner is away or has left, an administrator fixes, transfers or disables what they own, without a database operation.
- Over-sharing: an administrator who finds an object shared too widely fixes the share.
- Optimisation: administrators tune agents, their bindings and their integrations across the organisation.
- Consistency: administrators already read every trace, which holds what an integration returned; hiding the integration itself protects nothing.

The administrator's reading of another person's private rows by role alone stays an audited oversight read (`break_glass`), so the reach is visible after the fact.

## Enforcement

`.github/workflows/governance-decision.yml` (job "Governance decision") reads every pull request and its merge queue entry. A pull request that changes the access-control contract fails unless:

- it carries the `governance-decision` label, applied last by an approver (Samuel Hassine); a label applied by anyone else is refused and removed;
- its body links an ADR under `dev-docs/ADRs/`, changed in the pull request or present on the base branch.

The contract is listed in `.github/scripts/governance-decision.mjs`: this ADR and the guard's own files whole; in `backend/app/api/v1/helpers.py` the hunks of the visibility, manage and admin-reach helpers; in `backend/app/api/deps.py` the admin dependency; on models the admin flags; in `AGENTS.md`, `backend/app/api/AGENTS.md`, `dev-docs/reference/entities.md` and `dev-docs/reference/backend-api-patterns.md` the lines on visibility and administrator reach. The workflow runs the base branch's script, so a pull request cannot weaken its own check. A new helper of the contract is added to that list in the same pull request that adds it.

## Consequences

- Changing this rule needs a new ADR approved by Samuel Hassine, and the guard asks for it.
- A pull request that touches the listed helpers for an unrelated reason (a rename, a refactor that keeps the behaviour) needs the label and an ADR link too; linking this ADR is enough when the pull request states that the behaviour is unchanged.
- The guard reports on every pull request under a stable name, so it can be made a required check of the main branch ruleset; that ruleset change is an organisation setting.

## Alternatives Considered

Treating the integrations as an exception, reached by an administrator only through a share like any user, was what the reverted pull requests did. It is rejected: an integration left by someone gone could no longer be fixed or removed, over-sharing could not be corrected, and administrators would still read what it returned in the traces.

A written rule in `AGENTS.md` alone, without a check, was considered. It is rejected: the reverted change edited that same rule in the same pull request.

## References

- `dev-docs/reference/entities.md` (Entity Visibility & Permissions), `dev-docs/reference/backend-api-patterns.md` (Admin reach), `AGENTS.md` (Visibility)
- `backend/app/api/v1/helpers.py` (`user_visible_filter`, `visible_to_user_column_clause`, `can_manage_as`, `list_scope_admin_bypass`)
- `.github/workflows/governance-decision.yml`, `.github/scripts/governance-decision.mjs`
