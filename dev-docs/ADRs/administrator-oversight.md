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

## Rationale

- Governance: the organisation answers for every object on its platform, its credentials included. Someone must be able to see and act on all of it.
- Support: when an owner is away or has left, an administrator fixes, transfers or disables what they own, without a database operation.
- Over-sharing: an administrator who finds an object shared too widely fixes the share.
- Optimisation: administrators tune agents, their bindings and their integrations across the organisation.
- Consistency: administrators already read every trace, which holds what an integration returned; hiding the integration itself protects nothing.

The administrator's reading of another person's private rows by role alone stays an audited oversight read (`break_glass`), so the reach is visible after the fact.

The coordination of a fleet follows the fleet, not its owner: an administrator reads the work items and shared state of every fleet (`backend/app/services/fleet_oversight.py`), so transferring a fleet to the person accountable for it never costs its oversight. Their own actions on another person's rows are each audited. An agent acting for an administrator reads them too, unless strict admin access for agent tools is on, and never writes them. A row of no fleet stays private to its owner, and a file attached to an item stays behind `break_glass`.

## Consequences

- A change to who can see, edit or administer what follows the normal flow (issue, pull request, review) and updates this record and the Visibility section of `AGENTS.md` in the same change.

## Alternatives Considered

Treating the integrations as an exception, reached by an administrator only through a share like any user, was what the reverted pull requests did. It is rejected: an integration left by someone gone could no longer be fixed or removed, over-sharing could not be corrected, and administrators would still read what it returned in the traces.

## References

- `dev-docs/reference/entities.md` (Entity Visibility & Permissions), `dev-docs/reference/backend-api-patterns.md` (Admin reach), `AGENTS.md` (Visibility)
- `backend/app/api/v1/helpers.py` (`user_visible_filter`, `visible_to_user_column_clause`, `can_manage_as`, `list_scope_admin_bypass`)
