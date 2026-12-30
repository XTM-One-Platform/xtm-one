# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""A person's usual presentation template and theme.

Two columns of ``users`` (``preferred_presentation_template_id`` and
``preferred_presentation_theme``), each optional, written by the person from
their profile (``PUT /settings/preferences``) or by an agent they asked to
(``save_presentation_preference``), both through :func:`save_preference`.

``generate_presentation`` reads them for a NEW deck in a chat, so somebody
who always uses the same design is not asked for it in every conversation
(:func:`choose_without_asking`). An automation never reads them: it keeps the
platform default an administrator sets.

The template id carries no foreign key on purpose: a template that is deleted
must stay readable as "saved, and gone", so the deck tool says so instead of
silently going back to the question.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import select

from app.services.presentation_spec import PRESENTATION_THEMES
from app.services.presentations import (
    TemplateFacts,
    TemplateOption,
    load_visible_template_facts,
    theme_fits_schemes,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.user import User

#: What an agent declares about the template a new deck is created with:
#: the user asked for it in this conversation, or told the agent to choose.
TemplateChoice = Literal["requested", "delegated"]
TEMPLATE_CHOICES: tuple[TemplateChoice, ...] = ("requested", "delegated")

_CHANGEABLE = "say which template and theme you used, and that both can be changed on the deck or in their profile"


class PresentationPreferenceError(ValueError):
    """A preference that cannot be saved; the message says why, for the person to read."""


@dataclass(frozen=True, slots=True)
class PresentationPreference:
    """The saved choice. ``None`` = ask for the template / the template's own theme."""

    template_id: uuid.UUID | None = None
    theme: str | None = None


@dataclass(frozen=True, slots=True)
class SettledTemplate:
    """The template of a new deck when no question is needed, or why one is.

    ``template_id`` is ``None`` when the user must be asked; ``note`` then
    says what is wrong with their saved choice ("" when they saved none).
    """

    template_id: str | None
    note: str = ""


async def load_preference(db: AsyncSession, user_id: uuid.UUID) -> PresentationPreference:
    """The saved choice of *user_id* (empty when they saved none)."""
    from app.models.user import User

    row = (
        await db.execute(
            select(User.preferred_presentation_template_id, User.preferred_presentation_theme).where(User.id == user_id)
        )
    ).first()
    return PresentationPreference(template_id=row[0], theme=row[1]) if row else PresentationPreference()


async def check_preference(
    db: AsyncSession, preference: PresentationPreference, *, user_id: uuid.UUID
) -> TemplateFacts | None:
    """Refuse a preference *user_id* could not use; answers the template's facts.

    The template must be a presentation template they can see, and dress the
    saved theme. One they cannot see reads as "not found".
    """
    if preference.theme is not None and preference.theme not in PRESENTATION_THEMES:
        raise PresentationPreferenceError(f"The theme must be one of: {', '.join(PRESENTATION_THEMES)}.")
    if preference.template_id is None:
        return None
    facts = await load_visible_template_facts(db, preference.template_id, user_id=user_id)
    if facts is None or not facts.is_presentation_template:
        raise PresentationPreferenceError("This presentation template no longer exists, or is not shared with you.")
    if preference.theme is not None and not theme_fits_schemes(preference.theme, facts.supported_schemes):
        raise PresentationPreferenceError(
            f"The template '{facts.name}' does not support the {preference.theme} theme "
            f"(it supports: {', '.join(facts.supported_schemes)})."
        )
    return facts


async def save_preference(db: AsyncSession, user: User, preference: PresentationPreference) -> TemplateFacts | None:
    """Store *preference* on *user* once checked (the caller commits); answers the template's facts."""
    facts = await check_preference(db, preference, user_id=user.id)
    user.preferred_presentation_template_id = preference.template_id
    user.preferred_presentation_theme = preference.theme
    return facts


async def preference_problem(
    db: AsyncSession, preference: PresentationPreference, *, user_id: uuid.UUID, theme: str | None = None
) -> str:
    """Why the saved template cannot dress a new deck today, ``""`` when it can.

    *theme* is the one asked for this deck: when the template supports it, a
    saved theme it no longer supports does not matter.
    """
    if preference.template_id is None:
        return ""
    facts = await load_visible_template_facts(db, preference.template_id, user_id=user_id)
    if facts is None or not facts.is_presentation_template:
        return "the user's saved template no longer exists, or is no longer shared with them"
    if preference.theme and not any(
        theme_fits_schemes(wanted, facts.supported_schemes) for wanted in (theme, preference.theme) if wanted
    ):
        return f"the user's saved template '{facts.name}' does not support their saved theme ({preference.theme})"
    return ""


async def choose_without_asking(
    db: AsyncSession,
    preference: PresentationPreference,
    options: Sequence[TemplateOption],
    *,
    user_id: uuid.UUID,
    proposed: str | None,
    theme: str | None,
    choice: TemplateChoice | None,
    asked_for: str | None = None,
) -> SettledTemplate:
    """The template of a new deck nothing in the user's message settles.

    In order: the user told the agent to choose (*choice* ``delegated``: the
    template the call names, else their saved one, else the platform default);
    their saved template - unless the call declares that they ``requested``
    another one, which is only believed over a saved choice, never instead of
    the question; else the question. *asked_for* is the template the user's
    message names while the call passes another one or none: the saved one never
    replaces what they wrote, so the call is answered with the list.
    """
    problem = await preference_problem(db, preference, user_id=user_id, theme=theme)
    saved = str(preference.template_id) if preference.template_id is not None and not problem else None
    if choice == "delegated":
        picked = proposed or saved or (str(options[0].id) if options else None)
        why = f" ({problem})" if problem else ""
        return SettledTemplate(picked, f"the user left the choice to you{why}: {_CHANGEABLE}")
    if saved is None or (asked_for is not None and asked_for != saved):
        return SettledTemplate(None, problem)
    if proposed is None or proposed.lower() == saved:
        return SettledTemplate(saved, f"the user's saved template, used without asking: {_CHANGEABLE}")
    if choice == "requested":
        return SettledTemplate(proposed, "asked for by the user, instead of their saved template")
    return SettledTemplate(
        saved,
        f"the user's saved template, used instead of the template_id you passed ({proposed}), which their message "
        f"does not name. If they did ask for it, restyle the deck now with edit_presentation; else {_CHANGEABLE}",
    )


def apply_saved_theme(
    spec_payload: dict[str, Any], preference: PresentationPreference, facts: TemplateFacts | None
) -> str:
    """Give a new deck that names no theme the saved one; answers the line to add to the result, or ``""``.

    A theme the call names wins, and the line says it differs from the saved
    one: the agent then knows to put it back if the user did not ask for it.
    """
    saved = preference.theme
    if not saved:
        return ""
    asked = spec_payload.get("theme")
    if asked:
        if asked == saved:
            return ""
        return (
            f"The user's saved theme is '{saved}' and this call asked for '{asked}': set it back with "
            "edit_presentation unless the user asked for that."
        )
    if facts is not None and not theme_fits_schemes(saved, facts.supported_schemes):
        return f"The user's saved theme '{saved}' is not supported by this template, so it has the template's own."
    spec_payload["theme"] = saved
    return ""
