"""The OpenCTI draft a run works in, kept on the run's scope (#2688).

A tool build sends its requests with a ``headers`` dict of its own, and the
draft the run activates (``use_opencti_draft``), creates (``create_opencti_draft``,
the autonomous gate) or drops (a validated or locked draft) is written into it.
That dict is the build's alone: a run it delegates to (consult, background task,
transfer) builds its own tools from the run's ``scope_headers`` and so started
outside the draft, reading "not found" for every entity that exists only there.

:class:`DraftScopedHeaders` mirrors every change of the draft header into the
run's scope dict, so a delegation forwarding that scope carries the draft the
run is in at that moment. Only the draft header is mirrored: the bearer token
and the other request headers never reach the scope.

A draft OpenCTI rejects leaves the scope as ``RUN_CONTEXT_LOST``: a later build
of the same run (the next node of a flow) refuses its changes instead of opening
another draft on its own, until a draft is created or selected.

A scope restored by a resume (``RUN_CONTEXT_RESTORED``, #4036) starts the build
in the draft the lost attempt was in; when OpenCTI rejects that draft, the run
is refused like an inherited lost draft, never moved to a new one on its own.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.integrations.base import (RUN_CONTEXT_LOST, RUN_CONTEXT_RESTORED,
                                   register_run_scope_key)
from app.integrations.http import RefreshableHeaders

#: The request header OpenCTI reads the draft context from.
DRAFT_HEADER = "opencti-draft-id"
# The draft a run works in is kept with its checkpoint and restored when it resumes (#4036).
register_run_scope_key(DRAFT_HEADER)

#: Attribute set on the shared headers when a draft was rejected. An attribute,
#: not a key: every key of that dict is sent as an HTTP header.
REVOKED_DRAFT_ATTR = "revoked_opencti_draft"

#: Attribute counting the mutations sent into a draft (#5450): the draft gate
#: names the draft on a result only when the call staged something there.
DRAFT_WRITES_ATTR = "opencti_draft_writes"


def count_draft_write(headers: Any) -> None:
    """Count one mutation sent into a draft on *headers* (a plain dict holds no count)."""
    if hasattr(headers, "__dict__"):
        setattr(headers, DRAFT_WRITES_ATTR, draft_writes(headers) + 1)


def draft_writes(headers: Any) -> int:
    """How many mutations this build sent into a draft so far."""
    return int(getattr(headers, DRAFT_WRITES_ATTR, 0) or 0)


class DraftScopedHeaders(RefreshableHeaders):
    """Request headers whose draft header is mirrored into the run's scope.

    *run_scope* is the run's ``scope_headers`` dict (``None``: nothing is
    mirrored, the build behaves as a plain :class:`RefreshableHeaders`).
    """

    def __init__(
        self,
        *args: Any,
        run_scope: dict[str, str] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.run_scope = run_scope
        #: The draft an earlier build of this run lost, none chosen since.
        self.inherited_lost_draft = (run_scope or {}).get(RUN_CONTEXT_LOST)
        if self.inherited_lost_draft:
            setattr(self, REVOKED_DRAFT_ATTR, self.inherited_lost_draft)
        #: The draft a resumed run was restored into (#4036), none when the scope was not restored.
        self.restored_draft = (
            (run_scope or {}).get(DRAFT_HEADER) if (run_scope or {}).get(RUN_CONTEXT_RESTORED) else None
        )

    @property
    def lost_draft(self) -> str | None:
        """The draft this run lost and that is never replaced on its own.

        Inherited from an earlier build (``RUN_CONTEXT_LOST``), or the draft a
        resume restored, dropped since (rejected by OpenCTI) with no other
        draft chosen by this attempt.
        """
        if self.inherited_lost_draft:
            return self.inherited_lost_draft
        if self.restored_draft and not super().get(DRAFT_HEADER):
            return self.restored_draft
        return None

    def _mirror(self) -> None:
        draft = super().get(DRAFT_HEADER)
        if draft and getattr(self, "restored_draft", None) and draft != self.restored_draft:
            # This attempt chose a draft of its own: the restored one is no longer its context.
            self.restored_draft = None
            if self.run_scope is not None:
                self.run_scope.pop(RUN_CONTEXT_RESTORED, None)
        if self.run_scope is None:
            return
        if draft:
            self.run_scope[DRAFT_HEADER] = draft
            self.run_scope.pop(RUN_CONTEXT_LOST, None)
            return
        previous = self.run_scope.pop(DRAFT_HEADER, None)
        if previous and getattr(self, REVOKED_DRAFT_ATTR, None) == previous:
            self.run_scope[RUN_CONTEXT_LOST] = previous

    def __setitem__(self, key: str, value: str) -> None:
        super().__setitem__(key, value)
        if key == DRAFT_HEADER:
            self._mirror()

    def __delitem__(self, key: str) -> None:
        super().__delitem__(key)
        if key == DRAFT_HEADER:
            self._mirror()

    def pop(self, key: str, *default: Any) -> Any:
        value = super().pop(key, *default)
        if key == DRAFT_HEADER:
            self._mirror()
        return value

    def update(self, *args: Any, **kwargs: Any) -> None:  # type: ignore[override]
        changes = dict(*args, **kwargs)
        super().update(changes)
        if DRAFT_HEADER in changes:
            self._mirror()

    def setdefault(self, key: str, default: Any = None) -> Any:
        value = super().setdefault(key, default)
        if key == DRAFT_HEADER:
            self._mirror()
        return value

    def clear(self) -> None:
        had_draft = DRAFT_HEADER in self
        super().clear()
        if had_draft:
            self._mirror()


def not_found_message(subject: str, headers: Mapping[str, str]) -> str:
    """The answer of a read that found nothing, naming where it looked.

    A bare "not found" let a run tell no real miss from an object that exists
    only in an OpenCTI draft it is not in, and carry on as if it had read it.
    """
    draft = headers.get(DRAFT_HEADER)
    if draft:
        return f"{subject} not found in the live data nor in the active OpenCTI draft {draft}."
    return (
        f"{subject} not found in the live data. It may exist in an OpenCTI draft that is "
        "not active in this run: read it again from that draft, or report the object as "
        "unreadable. Never answer as if it had been read."
    )
