# SPDX-License-Identifier: Apache-2.0

"""The department a person counts for in LLM analytics: one rule, one module.

A person belongs to many groups and to one department. The department is
resolved from an ordered chain of sources (``PlatformSettings.
department_settings["sources"]``, both by default, in this order), after the
main department an administrator set on the person
(``User.main_department_id``, #6669), which always decides first:

* ``directory`` - the department the identity source reports
  (``User.directory_department``: the SSO attribute named by
  ``directory_attribute``, refreshed at every sign-in, or an administrator
  import), matched case-insensitively to a department's name or one of its
  ``directory_values``. This is where an HRIS field lands: HRIS -> identity
  provider -> SAML / OIDC claim.
* ``groups`` - the first ``DepartmentGroupRule`` by priority whose group the
  person is a member of.

A person no source resolves is ``Unassigned`` (``None``). The trace sink
resolves the department when a trace is written and stores it on the trace
(``services/tracing/attribution.py``), so history never follows a move; the
read path never resolves a department, it reads the stored one.

The mapping is read through :func:`load_department_map`, cached per process
for :data:`_CACHE_SECONDS` (the sink resolves it for every trace) and dropped
by :func:`invalidate_department_map` when an administrator saves it.
"""

from __future__ import annotations

import time
import uuid
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.department import Department, DepartmentGroupRule
from app.models.group import Group, GroupMember
from app.models.platform_settings import PlatformSettings
from app.models.user import User
from app.services.audit import log_audit

#: The sources of the resolution chain, in their default order.
DEPARTMENT_SOURCES: tuple[str, ...] = ("directory", "groups")
#: What decides before them: the main department an administrator set on the person.
SOURCE_MAIN = "main"
MAX_DEPARTMENTS = 500
#: The SSO attribute (SAML) / claim (OIDC) read for ``User.directory_department`` by default.
DEFAULT_DIRECTORY_ATTRIBUTE = "department"
#: The dimension key of a person no source resolves, and its label.
UNASSIGNED_KEY = "unassigned"
UNASSIGNED_LABEL = "Unassigned"
#: The dimension key of usage attributed to nobody (``attribution.RESIDUAL_ATTRIBUTIONS``), and its label.
UNATTRIBUTED_KEY = "unattributed"
UNATTRIBUTED_LABEL = "Unattributed (no person)"

_CACHE_SECONDS = 30.0
#: Ids per ``IN (...)`` lookup: asyncpg caps one statement at 32767 parameters.
_LOOKUP_CHUNK = 5000


class DepartmentError(ValueError):
    """A department mapping that cannot be saved, in words an administrator reads."""


@dataclass(frozen=True)
class DepartmentSettings:
    sources: tuple[str, ...] = DEPARTMENT_SOURCES
    directory_attribute: str = DEFAULT_DIRECTORY_ATTRIBUTE

    def payload(self) -> dict[str, Any]:
        return {"sources": list(self.sources), "directory_attribute": self.directory_attribute}


def normalize_settings(raw: Any) -> DepartmentSettings:
    """*raw* (the stored JSON, or a request body) as settings: unknown sources dropped, duplicates once."""
    raw = raw if isinstance(raw, dict) else {}
    sources: list[str] = []
    for value in raw.get("sources") or DEPARTMENT_SOURCES:
        source = str(value).strip().lower()
        if source in DEPARTMENT_SOURCES and source not in sources:
            sources.append(source)
    attribute = str(raw.get("directory_attribute") or "").strip() or DEFAULT_DIRECTORY_ATTRIBUTE
    return DepartmentSettings(sources=tuple(sources), directory_attribute=attribute[:200])


async def load_department_settings(db: AsyncSession) -> DepartmentSettings:
    raw = (
        await db.execute(
            select(PlatformSettings.department_settings)
            .order_by(PlatformSettings.created_at.asc(), PlatformSettings.id.asc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return normalize_settings(raw)


def directory_department_from_claims(claims: dict[str, Any], attribute: str) -> str | None:
    """The department *claims* (SAML attributes or OIDC userinfo) carry under *attribute*.

    The attribute's exact name first, then a key that equals it case-insensitively
    or ends with ``/<attribute>`` (a namespaced SAML claim URI). A list reads as
    its first non-empty value.
    """
    wanted = attribute.strip()
    if not wanted or not isinstance(claims, dict):
        return None
    folded = wanted.casefold()
    keys = [wanted] + [
        key
        for key in claims
        if isinstance(key, str)
        and key != wanted
        and (key.casefold() == folded or key.casefold().endswith(f"/{folded}"))
    ]
    for key in keys:
        value = claims.get(key)
        values = value if isinstance(value, list | tuple) else [value]
        for item in values:
            if isinstance(item, str) and item.strip():
                return item.strip()[:200]
    return None


async def record_directory_department(db: AsyncSession, user: User, claims: dict[str, Any]) -> None:
    """Refresh *user*'s directory department from a sign-in's *claims*, in the caller's transaction.

    Only when the claims carry the attribute: a provider that sends none never
    clears a department an administrator imported.
    """
    settings = await load_department_settings(db)
    value = directory_department_from_claims(claims, settings.directory_attribute)
    if value is not None and value != user.directory_department:
        user.directory_department = value


@dataclass(frozen=True)
class DepartmentMap:
    """The resolution chain as it stands: what :meth:`resolve` reads."""

    settings: DepartmentSettings = field(default_factory=DepartmentSettings)
    names: dict[uuid.UUID, str] = field(default_factory=dict)
    #: Case-folded directory value -> department.
    by_directory_value: dict[str, uuid.UUID] = field(default_factory=dict)
    #: ``(group, department)``, first match wins.
    group_rules: tuple[tuple[uuid.UUID, uuid.UUID], ...] = ()

    @property
    def configured(self) -> bool:
        """Whether any department exists: until one does, nothing is resolved (the backfill waits)."""
        return bool(self.names)

    def decide(
        self,
        directory_department: str | None,
        group_ids: Iterable[uuid.UUID],
        main_department_id: uuid.UUID | None = None,
    ) -> tuple[uuid.UUID | None, str | None]:
        """``(department, the source that decided)``, ``(None, None)`` when none does."""
        if main_department_id is not None and main_department_id in self.names:
            return main_department_id, SOURCE_MAIN
        groups = set(group_ids)
        for source in self.settings.sources:
            if source == "directory" and directory_department:
                found = self.by_directory_value.get(directory_department.strip().casefold())
                if found is not None:
                    return found, source
            elif source == "groups":
                for group_id, department_id in self.group_rules:
                    if group_id in groups:
                        return department_id, source
        return None, None

    def resolve(self, directory_department: str | None, group_ids: Iterable[uuid.UUID]) -> uuid.UUID | None:
        return self.decide(directory_department, group_ids)[0]


_cache: tuple[float, DepartmentMap] | None = None


def invalidate_department_map() -> None:
    """Drop this process's cached mapping (an administrator saved it); other replicas catch up within the TTL."""
    global _cache
    _cache = None


async def load_department_map(db: AsyncSession, *, fresh: bool = False) -> DepartmentMap:
    global _cache
    now = time.monotonic()
    if not fresh and _cache is not None and now - _cache[0] < _CACHE_SECONDS:
        return _cache[1]
    settings = await load_department_settings(db)
    departments = (await db.execute(select(Department.id, Department.name, Department.directory_values))).all()
    names = {row.id: row.name for row in departments}
    by_value: dict[str, uuid.UUID] = {}
    # The names first, so an alias never takes another department's own name.
    for row in departments:
        by_value.setdefault(row.name.strip().casefold(), row.id)
    for row in departments:
        for value in row.directory_values or []:
            if isinstance(value, str) and value.strip():
                by_value.setdefault(value.strip().casefold(), row.id)
    rules = (
        await db.execute(
            select(DepartmentGroupRule.group_id, DepartmentGroupRule.department_id)
            .join(Group, Group.id == DepartmentGroupRule.group_id)
            .order_by(DepartmentGroupRule.priority.asc(), Group.name.asc())
        )
    ).all()
    mapping = DepartmentMap(
        settings=settings,
        names=names,
        by_directory_value=by_value,
        group_rules=tuple((row.group_id, row.department_id) for row in rules),
    )
    _cache = (now, mapping)
    return mapping


def _chunks(values: Sequence[uuid.UUID]) -> Iterable[Sequence[uuid.UUID]]:
    for index in range(0, len(values), _LOOKUP_CHUNK):
        yield values[index : index + _LOOKUP_CHUNK]


async def resolve_user_departments(
    db: AsyncSession, user_ids: Iterable[uuid.UUID], mapping: DepartmentMap | None = None
) -> dict[uuid.UUID, uuid.UUID | None]:
    """``user -> department`` of *user_ids* today, ``None`` for Unassigned (and for an unknown id)."""
    decided = await decide_user_departments(db, user_ids, mapping)
    return {user_id: department_id for user_id, (department_id, _source) in decided.items()}


async def decide_user_departments(
    db: AsyncSession, user_ids: Iterable[uuid.UUID], mapping: DepartmentMap | None = None
) -> dict[uuid.UUID, tuple[uuid.UUID | None, str | None]]:
    """``user -> (department, the source that decided)`` of *user_ids* today (:meth:`DepartmentMap.decide`)."""
    mapping = mapping or await load_department_map(db)
    ids = sorted(set(user_ids), key=str)
    resolved: dict[uuid.UUID, tuple[uuid.UUID | None, str | None]] = dict.fromkeys(ids, (None, None))
    if not ids or not mapping.configured:
        return resolved
    directory: dict[uuid.UUID, tuple[str | None, uuid.UUID | None]] = {}
    memberships: dict[uuid.UUID, set[uuid.UUID]] = defaultdict(set)
    for chunk in _chunks(ids):
        for user_id, value, main in (
            await db.execute(
                select(User.id, User.directory_department, User.main_department_id).where(User.id.in_(chunk))
            )
        ).all():
            directory[user_id] = (value, main)
        if "groups" in mapping.settings.sources and mapping.group_rules:
            rows = await db.execute(
                select(GroupMember.user_id, GroupMember.group_id).where(GroupMember.user_id.in_(chunk))
            )
            for user_id, group_id in rows.all():
                memberships[user_id].add(group_id)
    for user_id in ids:
        if user_id in directory:
            value, main = directory[user_id]
            resolved[user_id] = mapping.decide(value, memberships.get(user_id, ()), main)
    return resolved


async def _active_people(db: AsyncSession, mapping: DepartmentMap) -> list[tuple[uuid.UUID | None, dict[str, Any]]]:
    """``(department, person)`` of every active person, by email."""
    people = (
        await db.execute(
            select(User.id, User.email, User.full_name, User.directory_department).where(User.is_active.is_(True))
        )
    ).all()
    decided = await decide_user_departments(db, [row.id for row in people], mapping)
    return [
        (
            decided[row.id][0],
            {
                "user_id": str(row.id),
                "email": row.email,
                "full_name": row.full_name,
                "directory_department": row.directory_department,
                # What decided: "main", "directory" or "groups"; None = unassigned.
                "source": decided[row.id][1],
            },
        )
        for row in sorted(people, key=lambda item: item.email.casefold())
    ]


async def department_people(
    db: AsyncSession,
    *,
    search: str = "",
    departments: Sequence[str] = (),
    sources: Sequence[str] = (),
    sort: str = "person",
    descending: bool = False,
    limit: int = 25,
    offset: int = 0,
) -> dict[str, Any]:
    """One page of the active people with their department and what decided it.

    ``departments``: ids, or ``unassigned``; ``sources``: ``main``,
    ``directory`` or ``groups``. ``total_all`` counts everyone, ``total`` the
    people the search and the filters keep.
    """
    mapping = await load_department_map(db, fresh=True)
    everyone = [
        {
            **person,
            "department_id": str(department_id) if department_id else None,
            "department": mapping.names.get(department_id) if department_id else None,
        }
        for department_id, person in await _active_people(db, mapping)
    ]
    needle = search.strip().casefold()
    kept = [
        person
        for person in everyone
        if (not needle or needle in f"{person['full_name'] or ''}\n{person['email']}".casefold())
        and (not departments or (person["department_id"] or "unassigned") in departments)
        and (not sources or person["source"] in sources)
    ]
    field = {"department": "department", "source": "source", "directory": "directory_department"}.get(sort)
    if field is None:
        kept.sort(key=lambda person: (person["full_name"] or person["email"]).casefold(), reverse=descending)
    else:
        # The empty values last, whatever the direction.
        filled = [person for person in kept if person[field]]
        filled.sort(key=lambda person: str(person[field]).casefold(), reverse=descending)
        kept = [*filled, *(person for person in kept if not person[field])]
    return {"people": kept[offset : offset + limit], "total": len(kept), "total_all": len(everyone)}


async def department_preview(db: AsyncSession, *, users_per_department: int = 200) -> dict[str, Any]:
    """Who the mapping resolves where, over the active people: the Departments screen's preview."""
    mapping = await load_department_map(db, fresh=True)
    people = await _active_people(db, mapping)
    by_department: dict[uuid.UUID | None, list[dict[str, Any]]] = defaultdict(list)
    for department_id, person in people:
        by_department[department_id].append(person)
    departments = [
        {
            "department_id": str(department_id),
            "name": name,
            "user_count": len(by_department.get(department_id, [])),
            "users": by_department.get(department_id, [])[:users_per_department],
        }
        for department_id, name in sorted(mapping.names.items(), key=lambda item: item[1].casefold())
    ]
    unassigned = by_department.get(None, [])
    return {
        "configured": mapping.configured,
        "settings": mapping.settings.payload(),
        "user_count": len(people),
        "resolved_count": len(people) - len(unassigned),
        "unassigned_count": len(unassigned),
        "departments": departments,
        "unassigned": unassigned[:users_per_department],
    }


async def replace_mapping(
    db: AsyncSession,
    *,
    admin: User,
    departments: Sequence[dict[str, Any]],
    rules: Sequence[dict[str, Any]],
    settings: dict[str, Any],
    request: Any = None,
) -> None:
    """Save the whole mapping, in the caller's transaction, audited as *admin*'s.

    ``departments``: ``{id?, name, description?, directory_values}``; one left
    out is deleted: its stored usage keeps its id and reads as a deleted
    department, and the people it was the main department of go back to the
    chain. ``rules``: ``{group_id, department}`` (a name of the mapping), in
    priority order. The caller commits, then calls
    :func:`invalidate_department_map`.
    """
    from app.services.tracing.attribution_backfill import restart_walk

    if len(departments) > MAX_DEPARTMENTS:
        raise DepartmentError(f"At most {MAX_DEPARTMENTS} departments.")
    folded = [str(item["name"]).strip().casefold() for item in departments]
    if len(set(folded)) != len(folded) or any(not name for name in folded):
        raise DepartmentError("Department names must be non-empty and unique (any case).")
    sources = list(settings.get("sources") or [])
    if any(source not in DEPARTMENT_SOURCES for source in sources):
        raise DepartmentError(f"Sources must be among {', '.join(DEPARTMENT_SOURCES)}.")

    existing = {department.id: department for department in (await db.execute(select(Department))).scalars().all()}
    kept: dict[str, Department] = {}
    for item in departments:
        parsed = _uuid_or_none(item["id"]) if item.get("id") else None
        department = existing.get(parsed) if parsed else None
        values = sorted(
            {value.strip()[:200] for value in item.get("directory_values") or [] if value and value.strip()},
            key=str.casefold,
        )
        if department is None:
            department = Department(id=uuid.uuid4())
            db.add(department)
        department.name = str(item["name"]).strip()
        department.description = str(item.get("description") or "").strip() or None
        department.directory_values = values or None
        kept[department.name.casefold()] = department
    kept_ids = {department.id for department in kept.values()}
    gone = [department_id for department_id in existing if department_id not in kept_ids]
    for department_id in gone:
        await db.delete(existing[department_id])
    if gone:
        await db.execute(update(User).where(User.main_department_id.in_(gone)).values(main_department_id=None))
    await db.flush()

    group_ids = {parsed for rule in rules if (parsed := _uuid_or_none(rule["group_id"])) is not None}
    known_groups = (
        set((await db.execute(select(Group.id).where(Group.id.in_(group_ids)))).scalars().all()) if group_ids else set()
    )
    await db.execute(delete(DepartmentGroupRule))
    seen: set[uuid.UUID] = set()
    for priority, rule in enumerate(rules):
        group_id = _uuid_or_none(rule["group_id"])
        department = kept.get(str(rule["department"]).strip().casefold())
        if group_id is None or group_id not in known_groups:
            raise DepartmentError(f"No group {rule['group_id']!r}.")
        if department is None:
            raise DepartmentError(f"No department {rule['department']!r} in the mapping.")
        if group_id in seen:
            raise DepartmentError("A group maps to one department: it is named twice.")
        seen.add(group_id)
        db.add(DepartmentGroupRule(department_id=department.id, group_id=group_id, priority=priority))

    settings_row = (
        await db.execute(
            select(PlatformSettings).order_by(PlatformSettings.created_at.asc(), PlatformSettings.id.asc()).limit(1)
        )
    ).scalar_one_or_none()
    if settings_row is not None:
        settings_row.department_settings = normalize_settings(settings).payload()
    if kept and not existing:
        # The first mapping: the history is resolved from it (then never again unasked).
        await restart_walk(db)

    await log_audit(
        db,
        user=admin,
        action="configure",
        entity_type="observability",
        entity_name="Departments",
        summary=f"Saved the department mapping: {len(kept)} department(s), {len(rules)} group rule(s)",
        details={"departments": sorted(kept), "rules": len(rules), "sources": sources},
        request=request,
    )


async def read_mapping(db: AsyncSession, *, lock: bool = False) -> dict[str, Any]:
    """The saved mapping, in the shape :func:`replace_mapping` takes, each rule with its ``group_name``.

    *lock* holds the settings row until the transaction ends: two edits of a
    part of the mapping apply one after the other.
    """
    if lock:
        await db.execute(
            select(PlatformSettings.id)
            .order_by(PlatformSettings.created_at.asc(), PlatformSettings.id.asc())
            .limit(1)
            .with_for_update()
        )
    rows = (await db.execute(select(Department).execution_options(populate_existing=True))).scalars().all()
    names = {row.id: row.name for row in rows}
    rules = await db.execute(
        select(DepartmentGroupRule.group_id, DepartmentGroupRule.department_id, Group.name)
        .join(Group, Group.id == DepartmentGroupRule.group_id)
        .order_by(DepartmentGroupRule.priority.asc(), Group.name.asc())
    )
    return {
        "departments": [
            {
                "id": str(row.id),
                "name": row.name,
                "description": row.description,
                "directory_values": list(row.directory_values or []),
            }
            for row in sorted(rows, key=lambda item: item.name.casefold())
        ],
        "rules": [
            {"group_id": str(rule.group_id), "group_name": rule.name, "department": names[rule.department_id]}
            for rule in rules.all()
            if rule.department_id in names
        ],
        "settings": (await load_department_settings(db)).payload(),
    }


async def _find_group(db: AsyncSession, ref: object) -> str:
    """The id of the group *ref* names, by id or by exact name (any case)."""
    text = str(ref or "").strip()
    parsed = _uuid_or_none(text)
    clause = Group.id == parsed if parsed is not None else func.lower(Group.name) == text.lower()
    found = (await db.execute(select(Group.id).where(clause).limit(2))).scalars().all()
    if len(found) != 1:
        raise DepartmentError(f"{'No' if not found else 'Several'} group {text!r}: give a group's id.")
    return str(found[0])


async def patch_mapping(
    db: AsyncSession,
    *,
    admin: User,
    departments: Sequence[dict[str, Any]] = (),
    delete_departments: Sequence[str] = (),
    rules: Sequence[dict[str, Any]] = (),
    delete_rules: Sequence[str] = (),
    sources: Sequence[str] | None = None,
) -> None:
    """Change a part of the mapping; what is not named stays as it is. Same transaction rules as :func:`replace_mapping`.

    ``departments``: ``{name, rename?, description?, directory_values?}``, by
    name, created when absent; the fields sent replace, the others stay.
    ``rules``: ``{group, department, position?}``, a group by id or name;
    ``position`` is its rank from 1, by default where it was, else last.
    """
    mapping = await read_mapping(db, lock=True)
    by_name = {item["name"].casefold(): item for item in mapping["departments"]}
    for name in delete_departments:
        gone = by_name.pop(str(name).strip().casefold(), None)
        if gone is None:
            raise DepartmentError(f"No department {name!r}.")
        mapping["rules"] = [rule for rule in mapping["rules"] if rule["department"] != gone["name"]]
    renamed: dict[str, str] = {}
    for change in departments:
        name = str(change.get("name") or "").strip()
        item = by_name.setdefault(name.casefold(), {"name": name, "directory_values": []})
        for part in ("description", "directory_values"):
            if part in change:
                item[part] = change[part]
        rename = str(change.get("rename") or "").strip()
        if rename:
            renamed[item["name"]] = rename
            item["name"] = rename
    ordered = [{**rule, "department": renamed.get(rule["department"], rule["department"])} for rule in mapping["rules"]]
    for ref in delete_rules:
        group_id = await _find_group(db, ref)
        if all(rule["group_id"] != group_id for rule in ordered):
            raise DepartmentError(f"No rule for group {ref!r}.")
        ordered = [rule for rule in ordered if rule["group_id"] != group_id]
    for change in rules:
        group_id = await _find_group(db, change.get("group"))
        rank = next((index for index, rule in enumerate(ordered) if rule["group_id"] == group_id), None)
        if rank is not None:
            ordered.pop(rank)
        position = change.get("position")
        if position is not None:
            rank = max(int(position) - 1, 0)
        rule = {"group_id": group_id, "department": str(change.get("department") or "").strip()}
        ordered.insert(len(ordered) if rank is None else rank, rule)
    settings = mapping["settings"]
    if sources is not None:
        settings = {**settings, "sources": list(sources)}
    await replace_mapping(db, admin=admin, departments=list(by_name.values()), rules=ordered, settings=settings)


async def set_main_department(
    db: AsyncSession, *, admin: User, people: Sequence[str], department: object, request: Any = None
) -> list[dict[str, Any]]:
    """Put *people* (ids or emails) in *department* (an id or a name; None or ``none`` clears), all or nothing.

    In the caller's transaction, audited as *admin*'s. New usage counts for it;
    stored usage keeps its department until an administrator applies the
    mapping to history. Answers each person's department and what decides it.
    """
    try:
        department_id = await resolve_cost_department(db, department)
    except ValueError as exc:
        raise DepartmentError(str(exc)) from None
    refs = list(dict.fromkeys(str(ref).strip() for ref in people if str(ref).strip()))
    if not refs:
        raise DepartmentError("Name at least one person, by email or user id.")
    ids = {parsed for ref in refs if (parsed := _uuid_or_none(ref)) is not None}
    emails = {ref.lower() for ref in refs if _uuid_or_none(ref) is None}
    users = (
        (await db.execute(select(User).where(or_(User.id.in_(ids), func.lower(User.email).in_(emails)))))
        .scalars()
        .all()
    )
    known = {str(user.id) for user in users} | {user.email.lower() for user in users}
    unknown = [ref for ref in refs if ref.lower() not in known]
    if unknown:
        raise DepartmentError(f"No person {', '.join(unknown[:20])}; nothing was changed.")
    for user in users:
        user.main_department_id = department_id
    await db.flush()
    mapping = await load_department_map(db, fresh=True)
    label = mapping.names.get(department_id, "") if department_id is not None else ""
    await log_audit(
        db,
        user=admin,
        action="configure",
        entity_type="observability",
        entity_name="Departments",
        summary=(
            f"Set the main department of {len(users)} person(s) to '{label}'"
            if label
            else f"Cleared the main department of {len(users)} person(s)"
        ),
        details={"department": label or None, "people": sorted(user.email for user in users)[:200]},
        request=request,
    )
    decided = await decide_user_departments(db, [user.id for user in users], mapping)
    return [
        {
            "user_id": str(user.id),
            "email": user.email,
            "department": department_label(decided[user.id][0], mapping.names),
            "source": decided[user.id][1],
        }
        for user in sorted(users, key=lambda item: item.email.casefold())
    ]


#: The values that clear an agent's or a fleet's cost department.
CLEAR_COST_DEPARTMENT = frozenset({"", "none", "clear", "null"})


async def resolve_cost_department(db: AsyncSession, ref: object) -> uuid.UUID | None:
    """The department *ref* names for an agent's or a fleet's cost (#6349): an id or an exact name (any case).

    ``None``, ``""``, ``none``, ``clear`` or ``null`` clear it (``None``); a
    reference no department carries raises ``ValueError`` with the names known.
    """
    text = "" if ref is None else str(ref).strip()
    if text.lower() in CLEAR_COST_DEPARTMENT:
        return None
    rows = (await db.execute(select(Department.id, Department.name))).all()
    parsed = _uuid_or_none(text)
    if parsed is not None:
        if any(row.id == parsed for row in rows):
            return parsed
    else:
        matches: list[uuid.UUID] = [row.id for row in rows if row.name.casefold() == text.casefold()]
        if len(matches) == 1:
            return matches[0]
    known = ", ".join(sorted(row.name for row in rows)) or "none yet (Settings > Departments)"
    raise ValueError(f"no department matches {text!r} (departments: {known})")


def department_label(department_id: uuid.UUID | str | None, names: dict[uuid.UUID, str]) -> str:
    """How a department key reads in a result; an id no longer known reads as a deleted department."""
    if department_id in (None, UNASSIGNED_KEY):
        return UNASSIGNED_LABEL
    if department_id == UNATTRIBUTED_KEY:
        return UNATTRIBUTED_LABEL
    parsed = department_id if isinstance(department_id, uuid.UUID) else _uuid_or_none(department_id)
    if parsed is not None and parsed in names:
        return names[parsed]
    return f"Deleted department ({str(department_id)[:8]})"


def _uuid_or_none(value: object) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        return None
