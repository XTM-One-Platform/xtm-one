# SPDX-License-Identifier: Apache-2.0

"""The fallback model of image, speech and music generation (#3020).

Settings > AI and models > Media holds, beside each kind's default model, an
optional fallback (``PlatformSettings.<kind>_fallback_model`` and its provider
config, and for speech its voice). When the model a generation runs on fails
after its own retries for a reason another model may not share - the provider
did not answer, rate limited it, ran out of quota, no longer serves the model,
failed on its side - the fallback serves that call, once. With none set, image
and speech use the AI Gateway's marked fallback (#3627). No fallback, or a
failure of the request itself (a prompt refused, a size not offered): the
failure is said as before.

A fallback whose provider config is gone, or which the person may not use, is
skipped with a log (:func:`resolve_fallback`); Settings refuses one that is not
a model of that capability when it is saved
(``app.api.v1.media_fallback_settings``). Video keeps its own list
(``PlatformSettings.video_fallback_models``, ``router.configured_video_models``).

What served a generation is said, informatively (:func:`served_note`): a
fallback never re-renders anything.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from app.core.utils import format_exception_message
from app.llm.provider_errors import error_status, quota_exceeded

logger = logging.getLogger(__name__)

IMAGE = "image"
SPEECH = "speech"
MUSIC = "music"
KINDS = (IMAGE, SPEECH, MUSIC)
#: The kinds whose fallback the AI Gateway may mark when none is set (#3627).
_MARKED = (IMAGE, SPEECH)

#: Where each fallback is set: named in a refusal and in the log of one skipped.
SETTING = {
    IMAGE: "Settings > AI and models > Media > Image generation",
    SPEECH: "Settings > AI and models > Media > Speech generation",
    MUSIC: "Settings > AI and models > Media > Music generation",
}

#: HTTP statuses a provider answers when the MODEL or its provider cannot serve now - not the request: not found or
#: no longer served, payment or quota, timeout, rate limit, anything on the provider's side.
_FALLBACK_STATUSES = frozenset({402, 404, 408, 409, 410, 423, 429})


@dataclass(frozen=True, slots=True)
class FallbackChoice:
    """The fallback configured for one kind: its model, its provider config id and (speech) its voice."""

    kind: str
    model: str
    provider_id: str | None
    voice: str | None = None


def is_fallback_failure(exc: BaseException) -> bool:
    """Whether *exc* says the model or its provider could not serve the call, so another model may.

    No HTTP answer at all, a server error, a rate limit, a quota run out, a
    model not found or no longer served. A refusal of the request itself (a
    400, a 422, a content policy) is not: the fallback would refuse it too.
    """
    from app.llm.provider_access import ProviderNotUsableError

    if isinstance(exc, ProviderNotUsableError):
        return True
    if quota_exceeded(exc):
        return True
    status = error_status(exc)
    if status is None:
        # No HTTP answer: a connection error, a timeout, a provider down. A plain ValueError raised before any call
        # (a model the caller named that is not configured) counts too: the default is missing.
        return not isinstance(exc, (TypeError, KeyError, AttributeError))
    return status >= 500 or status in _FALLBACK_STATUSES


def configured(ps: Any, kind: str) -> FallbackChoice | None:
    """The fallback *ps* (``PlatformSettings``) holds for *kind*, else ``None``."""
    if ps is None or kind not in KINDS:
        return None
    model = (getattr(ps, f"{kind}_fallback_model", None) or "").strip()
    if not model:
        return None
    provider_id = getattr(ps, f"{kind}_fallback_provider_id", None)
    voice = (getattr(ps, "speech_fallback_voice", None) or "").strip() or None if kind == SPEECH else None
    return FallbackChoice(kind, model, str(provider_id) if provider_id else None, voice)


def same_model(choice: FallbackChoice, model: str | None, provider_id: object) -> bool:
    """Whether *choice* is the model that just failed: never served again by itself."""
    if (model or "").strip() != choice.model:
        return False
    return choice.provider_id is None or provider_id is None or str(provider_id) == choice.provider_id


async def gateway_marked(db: Any, ps: Any, kind: str, *, user_id: object) -> FallbackChoice | None:
    """The image or speech fallback the AI Gateway marks for *user_id* (``<kind>_fallback``, #3627).

    No voice: the marked model speaks with its own default. A gateway that
    cannot be read marks none: it never fails the call.
    """
    if kind not in _MARKED:
        return None
    from app.llm import router

    try:
        configs = list((await db.execute(router.select_provider_configs())).scalars().all())
        routing = await router.provider_routing(db, user_id, configs)
    except Exception as exc:
        logger.warning("Gateway %s fallback not read: %s", kind, format_exception_message(exc))
        return None
    default_id = getattr(ps, f"{kind}_provider_id", None)
    # One gateway at a time: one that cannot be read never hides the next.
    for config in sorted(routing.team_first, key=lambda c: c.id != default_id):
        try:
            listed = await router.gateway_default([config], f"{kind}_fallback")
        except Exception as exc:
            logger.warning("Gateway %s fallback not read: %s", kind, format_exception_message(exc))
            continue
        if listed:
            return FallbackChoice(kind, listed[2], str(listed[0].id))
    return None


async def choice_for(db: Any, kind: str, *, user_id: object = None) -> FallbackChoice | None:
    """The fallback set for *kind* in Settings, else the one the AI Gateway marks, else ``None``."""
    from app.llm import router

    ps = await router._get_platform_settings(db)
    return configured(ps, kind) or await gateway_marked(db, ps, kind, user_id=user_id)


async def resolve_fallback(
    db: Any, kind: str, *, user_id: object, failed_model: str | None, failed_provider_id: object = None
) -> tuple[FallbackChoice, Any] | None:
    """The fallback of *kind* that serves the call *failed_model* could not: ``(choice, target)``, else ``None``.

    *target* is what the kind's resolver answers for it - ``(provider, model)``
    for an image, a ``router.SpeechTarget`` (the fallback voice on it) for
    speech, ``(provider, model, config)`` for music. ``None`` when none is set,
    when it is the model that failed, or when it cannot be resolved for the
    person (its provider config gone, or reserved for others): logged, the
    caller's failure then stands as before.
    """
    from app.llm import router

    choice = await choice_for(db, kind, user_id=user_id)
    if choice is None or same_model(choice, failed_model, failed_provider_id):
        return None
    try:
        if kind == IMAGE:
            target: Any = await router.get_image_fallback_provider(
                db, user_id=user_id, provider_id=choice.provider_id, model=choice.model
            )
        elif kind == SPEECH:
            from dataclasses import replace

            speech = await router.get_speech_provider(
                db, user_id=user_id, provider_id=choice.provider_id, model=choice.model
            )
            target = replace(speech, voice=choice.voice or speech.voice, replaces=None)
        else:
            target = await router.get_music_provider(
                db, user_id=user_id, provider_id=choice.provider_id, model=choice.model
            )
    except Exception as exc:
        logger.warning(
            "%s fallback %s skipped: %s (%s)",
            kind.capitalize(),
            choice.model,
            format_exception_message(exc),
            SETTING[kind],
        )
        return None
    return choice, target


async def speak_with_fallback(db: Any, target: Any, request: Any, *, user_id: object) -> tuple[Any, Any]:
    """*request* (``speech.SpeechRequest``) spoken on *target*, else on the platform's speech fallback (#3020).

    ``(result, the SpeechTarget that spoke)``. The fallback speaks with its own
    voice (the fallback voice, else its model's): a voice of the failed model is
    never sent to it. Raises the first failure when no fallback serves.
    """
    from dataclasses import replace

    try:
        return await target.provider.synthesize_speech(request), target
    except Exception as exc:
        if not is_fallback_failure(exc):
            raise
        found = await resolve_fallback(
            db,
            SPEECH,
            user_id=user_id,
            failed_model=target.model,
            failed_provider_id=getattr(target.config, "id", None),
        )
        if found is None:
            raise
        _choice, fallback = found
        try:
            spoken = await fallback.provider.synthesize_speech(
                replace(request, model=fallback.model, voice=fallback.voice)
            )
        except Exception as fb_exc:
            logger.warning("Speech fallback %s failed too: %s", fallback.model, format_exception_message(fb_exc))
            raise exc from None
        return spoken, fallback


def served_note(served: str, default: str | None) -> str:
    """What a generation made on the fallback says: ``made on fallback <model> (<default> unavailable)``."""
    return f"made on fallback {served} ({default or 'the default model'} unavailable)"
