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

The coordination of a fleet follows the fleet, not its owner: an administrator reads the work items and shared state of every fleet (`backend/app/services/fleet_oversight.py`), so transferring a fleet to the person accountable for it never costs its oversight. Their own actions on another person's rows are each audited. An agent acting for an administrator reads them too, unless strict admin access for agent tools is on. Shared state of no fleet stays private to its owner, and a file attached to an item stays behind `break_glass`.

Cleaning up any agent (decided by Samuel Hassine, 28 Dec 2026): an active administrator, and an agent acting for that administrator, may read, retire, restore and delete the memory entries of any agent, private ones included, and may update, cancel or delete any agent's work items and cancel any person's scheduled action, in a fleet or not. This replaces the earlier rule that the administrator role gives no access to another person's memory on a private agent, and the rule that an agent never writes as an administrator. The audit log is the counterpart: one row per changed object and per read of another person's agent memory, naming the administrator, the acting agent, its run, the owner and the reason, never the content.

The limits of that reach: the person is read again at each call; only the web chat, an assignment run and a scheduled one-off open it (`OversightTurn`), so an embedded, channel, API or partner turn, and a company-managed run whose person nobody chose, never gain it; strict admin access for agent tools closes it for agents. It transfers no ownership, never acts in the owner's name, and does not widen what a clone, an export or an import of an agent carries (`persistent_memory.memory_transfer_visibility`).

## Consequences

- A change to who can see, edit or administer what follows the normal flow (issue, pull request, review) and updates this record and the Visibility section of `AGENTS.md` in the same change.

## Alternatives Considered

Treating the integrations as an exception, reached by an administrator only through a share like any user, was what the reverted pull requests did. It is rejected: an integration left by someone gone could no longer be fixed or removed, over-sharing could not be corrected, and administrators would still read what it returned in the traces.

## References

- `dev-docs/reference/entities.md` (Entity Visibility & Permissions), `dev-docs/reference/backend-api-patterns.md` (Admin reach), `AGENTS.md` (Visibility)
- `backend/app/api/v1/helpers.py` (`user_visible_filter`, `visible_to_user_column_clause`, `can_manage_as`, `list_scope_admin_bypass`)
