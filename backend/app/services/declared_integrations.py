# SPDX-License-Identifier: Apache-2.0

"""Integrations declared by the deployment configuration (#3943).

A deployment that must run hands off (a demo tenant, a lab, a fresh instance)
declares its integrations instead of creating them in Settings > Integrations:
``XTM_INTEGRATIONS`` holds a JSON list, or ``XTM_INTEGRATIONS_FILE`` names a
mounted JSON file holding it. Each entry::

    {"provider": "censys", "name": "Censys",
     "company_managed": true,              # optional, default true
     "description": "...",                 # optional
     "auth_type": "api_key",               # optional, the catalog default
     "config": {"organization_id": "..."}, # the provider's extra fields
     "secrets": {"api_key": {"file": "/run/secrets/censys-api-key"}}}

A secret is a literal, ``{"file": path}`` (a mounted Kubernetes secret) or
``{"env": NAME}`` (a variable a ``secretKeyRef`` fills). Secret keys are
``api_key``, ``client_id``, ``client_secret`` or one of the provider's extra
fields (stored with the extra config, encrypted).

Rules, generic for every catalog provider (no vendor logic here):

* every entry is validated against its catalog entry; an invalid one is
  refused at startup with the provider and the field named, the rest applied;
* keyed on (provider, name): created when absent, updated when a value
  changed, left alone when nothing did;
* an integration a person created (``declared_source`` NULL) is never touched;
* an integration the source no longer lists is flagged ``removed``, never
  deleted;
* secrets are encrypted like every ``*_enc`` column and never logged: the log
  lines name providers, names and field names only.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

DECLARED = "declared"
REMOVED = "removed"

#: Credential columns a declared secret may fill, besides an extra field.
_CREDENTIAL_KEYS = ("api_key", "client_id", "client_secret")
#: Auth types usable as soon as the credential is stored (nothing to authorize).
_CONNECTED_AUTH_TYPES = frozenset(
    {"api_key", "bot_token", "none", "platform_managed", "client_credentials", "oauth_password"}
)
_ENTRY_KEYS = frozenset({"provider", "name", "company_managed", "description", "auth_type", "config", "secrets"})


def declared_refusal(integration: Any, verb: str) -> str | None:
    """Why a person may not change *integration* (``verb``: edited, deleted), None when they may.

    Only a row the source still declares is locked: one flagged ``removed``
    is the administrators' to keep, edit or delete.
    """
    if getattr(integration, "declared_source", None) == DECLARED:
        return (
            f"This integration is managed by the deployment configuration (XTM_INTEGRATIONS) "
            f"and cannot be {verb} here: change the deployment's declaration instead."
        )
    return None


class DeclaredIntegrationError(ValueError):
    """An entry the loader refuses; the message names the provider and the field."""


class DeclaredCarryOverError(RuntimeError):
    """A changed entry whose provider ``on_update`` hook failed: the pass is not applied."""


@dataclass
class DeclaredEntry:
    """One validated entry, its secrets resolved (never logged, never repr'd)."""

    provider: str
    name: str
    auth_type: str
    company_managed: bool
    description: str | None
    extra: dict[str, Any]
    credentials: dict[str, str] = field(repr=False)


@dataclass
class ApplyReport:
    """What one startup pass did, by (provider, name)."""

    created: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    skipped_manual: list[str] = field(default_factory=list)
    refused: list[str] = field(default_factory=list)
    flagged_removed: list[str] = field(default_factory=list)


def read_source(raw_json: str, file_path: str) -> list[Any] | None:
    """The declared list, or None when the deployment declares nothing.

    The file wins over the variable when both are set. Raises
    DeclaredIntegrationError when the source cannot be read or is not a list,
    so a broken source flags nothing removed.
    """
    text: str | None = None
    origin = "XTM_INTEGRATIONS"
    if file_path.strip():
        origin = "XTM_INTEGRATIONS_FILE"
        try:
            text = Path(file_path.strip()).read_text(encoding="utf-8")
        except OSError as exc:
            raise DeclaredIntegrationError(f"{origin}: the file cannot be read ({exc.strerror or 'error'})") from None
    elif raw_json.strip():
        text = raw_json
    if text is None:
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        # The position only: the text may hold secrets.
        raise DeclaredIntegrationError(f"{origin}: not valid JSON (line {exc.lineno}, column {exc.colno})") from None
    if isinstance(data, dict) and isinstance(data.get("integrations"), list):
        data = data["integrations"]
    if not isinstance(data, list):
        raise DeclaredIntegrationError(f"{origin}: a JSON list of integrations is expected")
    return data


def _resolve_secret(provider: str, key: str, value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict) and len(value) == 1:
        if "file" in value:
            try:
                return Path(str(value["file"])).read_text(encoding="utf-8").strip()
            except OSError:
                raise DeclaredIntegrationError(f"{provider}: secret '{key}' names a file that cannot be read") from None
        if "env" in value:
            resolved = os.environ.get(str(value["env"]), "")
            if not resolved.strip():
                raise DeclaredIntegrationError(f"{provider}: secret '{key}' names an empty or unset variable")
            return resolved.strip()
    raise DeclaredIntegrationError(f'{provider}: secret \'{key}\' is a string, {{"file": path}} or {{"env": NAME}}')


def validate_entry(raw: Any, catalog: dict[str, dict[str, Any]]) -> DeclaredEntry:
    """One entry checked against its provider's catalog entry."""
    from app.api.v1.integration_catalog import (invalid_extra_fields,
                                                is_registration_only_provider,
                                                missing_required_extra_fields,
                                                supported_auth_types)

    if not isinstance(raw, dict):
        raise DeclaredIntegrationError("an entry is a JSON object")
    provider = raw.get("provider")
    if not isinstance(provider, str) or not provider.strip():
        raise DeclaredIntegrationError("an entry has no 'provider'")
    provider = provider.strip()
    entry = catalog.get(provider)
    if entry is None or provider.startswith("custom:"):
        raise DeclaredIntegrationError(f"{provider}: not a provider of the catalog")
    if is_registration_only_provider(provider):
        raise DeclaredIntegrationError(f"{provider}: created by platform registration only")
    from app.a2a.providers import ALL_A2A_PROVIDERS

    # An A2A partner's direction and federation pins are trust decisions the
    # create form validates in front of an operator (tests/test_a2a_settings_guard.py).
    if provider in ALL_A2A_PROVIDERS:
        raise DeclaredIntegrationError(f"{provider}: an A2A partner is created in Settings > Integrations only")
    unknown = sorted(set(raw) - _ENTRY_KEYS)
    if unknown:
        raise DeclaredIntegrationError(f"{provider}: unknown key(s) {', '.join(unknown)}")
    name = raw.get("name")
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 255:
        raise DeclaredIntegrationError(f"{provider}: 'name' is a non-empty string of at most 255 characters")
    name = name.strip()

    supported = supported_auth_types(entry)
    auth_type = raw.get("auth_type") or entry.get("auth_type") or (supported[0] if supported else "none")
    if supported and auth_type not in supported:
        raise DeclaredIntegrationError(f"{provider}: 'auth_type' {auth_type} is not one of {', '.join(supported)}")

    config = raw.get("config") or {}
    secrets = raw.get("secrets") or {}
    if not isinstance(config, dict) or not isinstance(secrets, dict):
        raise DeclaredIntegrationError(f"{provider}: 'config' and 'secrets' are JSON objects")
    extra_fields = set((entry.get("extra_fields") or {}).keys())
    for key in config:
        if key not in extra_fields:
            raise DeclaredIntegrationError(f"{provider}: config field '{key}' is not a field of the provider")
    credentials: dict[str, str] = {}
    extra: dict[str, Any] = dict(config)
    for key, value in secrets.items():
        if key not in _CREDENTIAL_KEYS and key not in extra_fields:
            raise DeclaredIntegrationError(f"{provider}: secret '{key}' is not a credential or field of the provider")
        resolved = _resolve_secret(provider, key, value)
        if key in _CREDENTIAL_KEYS:
            credentials[key] = resolved
        else:
            extra[key] = resolved
    if (
        auth_type in ("api_key", "bot_token")
        and "api_key" in (entry.get("fields") or [])
        and not credentials.get("api_key")
    ):
        raise DeclaredIntegrationError(f"{provider}: secret 'api_key' is required")
    if auth_type in ("oauth", "client_credentials", "oauth_password") and not entry.get("oauth_registration"):
        for key in ("client_id", "client_secret"):
            if key in (entry.get("fields") or []) and not credentials.get(key):
                raise DeclaredIntegrationError(f"{provider}: secret '{key}' is required")
    missing = missing_required_extra_fields(provider, extra)
    if missing:
        raise DeclaredIntegrationError(f"{provider}: field(s) {', '.join(missing)} required")
    problems = invalid_extra_fields(provider, extra)
    if problems:
        raise DeclaredIntegrationError(f"{provider}: {' '.join(problems)}")
    company_managed = raw.get("company_managed", True)
    if not isinstance(company_managed, bool):
        raise DeclaredIntegrationError(f"{provider}: 'company_managed' is true or false")
    description = raw.get("description")
    if description is not None and not isinstance(description, str):
        raise DeclaredIntegrationError(f"{provider}: 'description' is a string")
    return DeclaredEntry(
        provider=provider,
        name=name,
        auth_type=auth_type,
        company_managed=company_managed,
        description=description,
        extra=extra,
        credentials=credentials,
    )


def _declared_plaintext(ciphertext: str | None) -> str | None:
    from app.core.security import decrypt_stored_value

    if not ciphertext:
        return None
    try:
        return decrypt_stored_value(ciphertext)
    except Exception:
        return None


def _write(integration: Any, entry: DeclaredEntry) -> bool:
    """Write *entry* onto *integration*; True when anything changed."""
    from app.core.security import encrypt_value

    changed = False
    for key in _CREDENTIAL_KEYS:
        column = f"{key}_enc"
        wanted = entry.credentials.get(key)
        if _declared_plaintext(getattr(integration, column)) != wanted:
            setattr(integration, column, encrypt_value(wanted) if wanted else None)
            changed = True
    wanted_extra = json.dumps(entry.extra, sort_keys=True) if entry.extra else None
    stored_extra = _declared_plaintext(integration.extra_config_enc)
    if stored_extra is not None:
        with contextlib.suppress(TypeError, ValueError):
            stored_extra = json.dumps(json.loads(stored_extra), sort_keys=True)
    if stored_extra != wanted_extra:
        integration.extra_config_enc = encrypt_value(wanted_extra) if wanted_extra else None
        changed = True
    status = "connected" if entry.auth_type in _CONNECTED_AUTH_TYPES else "configured"
    for attr, value in (
        ("auth_type", entry.auth_type),
        ("is_company_managed", entry.company_managed),
        ("description", entry.description),
        ("declared_source", DECLARED),
    ):
        if getattr(integration, attr) != value:
            setattr(integration, attr, value)
            changed = True
    # A written value reconnects; an untouched row keeps the status the
    # refresh sweep or a test recorded, unless it never connected.
    if (changed or integration.status in (None, "disconnected")) and integration.status != status:
        integration.status = status
        changed = True
    return changed


async def _rows_named(db: AsyncSession, provider: str, name: str) -> list[Any]:
    from app.models.integration import Integration

    result = await db.execute(select(Integration).where(Integration.provider == provider, Integration.name == name))
    return list(result.scalars().all())


async def _owner(db: AsyncSession, owner_id: uuid.UUID | None) -> Any:
    from app.models.user import User

    if owner_id is None:
        return None
    return await db.get(User, owner_id)


async def _declared_rows(db: AsyncSession) -> list[Any]:
    from app.models.integration import Integration

    result = await db.execute(select(Integration).where(Integration.declared_source == DECLARED))
    return list(result.scalars().all())


async def apply_declared_integrations(
    db: AsyncSession,
    raw_entries: list[Any],
    *,
    owner_id: uuid.UUID | None,
    catalog: dict[str, dict[str, Any]] | None = None,
    after_commit: Any = None,
) -> ApplyReport:
    """Apply the declared list; the caller commits, then runs ``after_commit``.

    A changed entry runs its provider's ``on_update`` hook, as an edit in
    Settings does, so what the integration feeds follows a rotated credential
    (a platform LLM provider fed by it gets the new key). The actor is the
    company-managed owner. A hook that fails raises
    :class:`DeclaredCarryOverError`: the caller commits nothing, so the
    integration and what it feeds never drift apart.
    """
    from app.api.deps import AfterCommit
    from app.integrations.lifecycle import (IntegrationUpdate,
                                            dispatch_on_connect,
                                            dispatch_on_update)
    from app.models.integration import Integration

    if catalog is None:
        from app.api.v1.integration_catalog import PROVIDER_CATALOG

        catalog = PROVIDER_CATALOG
    if after_commit is None:
        after_commit = AfterCommit()
    report = ApplyReport()
    kept: set[tuple[str, str]] = set()
    for index, raw in enumerate(raw_entries):
        try:
            entry = validate_entry(raw, catalog)
        except DeclaredIntegrationError as exc:
            report.refused.append(f"entry {index + 1}: {exc}")
            # A refused entry keeps its row as it is, never flagged removed.
            if isinstance(raw, dict) and isinstance(raw.get("provider"), str) and isinstance(raw.get("name"), str):
                kept.add((raw["provider"].strip(), raw["name"].strip()))
            continue
        label = f"{entry.provider}/{entry.name}"
        key = (entry.provider, entry.name)
        if key in kept:
            report.refused.append(f"entry {index + 1}: {entry.provider}: 'name' {entry.name} is declared twice")
            continue
        kept.add(key)
        rows = await _rows_named(db, entry.provider, entry.name)
        declared_row = next((r for r in rows if r.declared_source is not None), None)
        if declared_row is None and rows:
            report.skipped_manual.append(label)
            continue
        if declared_row is None:
            integration = Integration(user_id=owner_id, provider=entry.provider, name=entry.name, status="disconnected")
            _write(integration, entry)
            db.add(integration)
            await db.flush()
            await dispatch_on_connect(db, integration)
            report.created.append(label)
        elif _write(declared_row, entry):
            await db.flush()
            actor = await _owner(db, owner_id)
            if actor is None:
                logger.warning(
                    "Declared integration %s changed with no owner to act as: its provider hook was not run", label
                )
            else:
                try:
                    await dispatch_on_update(
                        db, declared_row, IntegrationUpdate(actor=actor, request=None, after_commit=after_commit)
                    )
                except Exception as exc:
                    raise DeclaredCarryOverError(
                        f"{label}: the change could not be carried over to what it feeds"
                    ) from exc
            report.updated.append(label)
        else:
            report.unchanged.append(label)

    for row in await _declared_rows(db):
        if (row.provider, row.name) not in kept:
            row.declared_source = REMOVED
            report.flagged_removed.append(f"{row.provider}/{row.name}")
    return report


async def sync_declared_integrations() -> ApplyReport | None:
    """The startup pass: read the source, apply it, log what it did. Never raises."""
    from app.api.deps import AfterCommit
    from app.api.v1.helpers import resolve_company_managed_owner_id
    from app.core.config import settings
    from app.core.database import async_session

    try:
        raw_entries = read_source(settings.xtm_integrations, settings.xtm_integrations_file)
    except DeclaredIntegrationError as exc:
        logger.error("Declared integrations not applied: %s", exc)
        return None
    if raw_entries is None:
        raw_entries = []
    after_commit = AfterCommit()
    try:
        async with async_session() as db:
            report = await apply_declared_integrations(
                db, raw_entries, owner_id=await resolve_company_managed_owner_id(db), after_commit=after_commit
            )
            await db.commit()
    except DeclaredCarryOverError as exc:
        logger.error("Declared integrations not applied: %s", exc)
        return None
    except Exception as exc:
        # The type only: a driver message may quote a value.
        logger.error("Declared integrations not applied: %s", type(exc).__name__)
        return None
    await after_commit.run()
    for line in report.refused:
        logger.error("Declared integration refused: %s", line)
    for label in report.skipped_manual:
        logger.warning(
            "Declared integration %s left alone: an integration with that name was created by a person", label
        )
    for label in report.flagged_removed:
        logger.warning("Declared integration %s is no longer declared: kept and flagged removed", label)
    if report.created or report.updated:
        logger.info(
            "Declared integrations: %d created (%s), %d updated (%s), %d unchanged",
            len(report.created),
            ", ".join(report.created),
            len(report.updated),
            ", ".join(report.updated),
            len(report.unchanged),
        )
    return report
