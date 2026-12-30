# SPDX-License-Identifier: Apache-2.0

"""The person signed in on the current request or chat turn.

Narrower than ``provider_access.acting_user_id``, which also names the owner a
run without anybody is made for. An integration that lends a person their own
rights elsewhere asks this one.

Bound where a credential of the person was just verified, and nowhere else.
"""

from __future__ import annotations

from contextvars import ContextVar

_present_person: ContextVar[str | None] = ContextVar("present_person", default=None)


def bind_present_person(user_id: object) -> None:
    """Record that *user_id* authenticated the current context, ``None`` for nobody."""
    _present_person.set(None if user_id is None else str(user_id))


def present_person_id() -> str | None:
    return _present_person.get()
