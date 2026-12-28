# SPDX-License-Identifier: Apache-2.0
"""Integration auth failures of one assignment run: recorded, and a rejected
credential is not called again (#1454).

A run whose integration calls fail authentication used to end ``completed``
with nothing saying so, and kept calling the integration that had rejected
its credential from every tool it held: a blind run produced a full answer
from its static context and spent hundreds of thousands of tokens doing it.

:class:`IntegrationAuthGuard` is the run's record. :class:`AuthGuardedExecutor`
wraps the executor of the run's integration tools and, per call:

* an integration whose credential was REJECTED (401 class: the token is
  unknown, expired or revoked) in this run is not called again: the call is
  refused at once with a message that says why, so the model stops retrying
  across the integration's tools and the spend of a blind run is bounded;
* a 403 (the credential works, this endpoint is not allowed) is recorded
  with the tool, and the integration's other tools stay callable: the run
  completes its readable part. An integration that answered 403 on
  :data:`FORBIDDEN_FAIL_FAST` distinct tools without one successful call is
  unreadable too: its further calls are refused like a rejected one (#1589).

A run in which no called integration was readable is
:data:`UNREADABLE_STOP_REASON`: the engine writes it on ``stop_reason`` so the
run list, ``get_run`` and the CTEM cards show it instead of a plain success.

At the end of the run the engine writes :meth:`IntegrationAuthGuard.failures`
on ``AssignmentRun.integration_auth_failures`` and appends
:meth:`IntegrationAuthGuard.coverage_notice` to the result, so a run without
the data it needed is never passed off as a plain success. A run whose
integrations all answered leaves both empty: nothing changes for it.

The same record says which integrations returned data (#7067):
:meth:`IntegrationAuthGuard.watch` puts it on the run's composite executor, on
the assignment path and on a delegated turn alike, and
:meth:`IntegrationAuthGuard.integration_reads` is written on
``AssignmentRun.integration_reads``. It is ``None`` as soon as data could have
come another way (an MCP server, a delegated agent, a platform tool that does
not declare ``own_records``) or an earlier part of the run is unknown: nothing
is concluded from what was not seen.
"""

from __future__ import annotations

import json
from typing import Any

from app.integrations.http import FORCE_TOKEN_REMINT, TOKEN_REFRESH_OUTCOMES, is_access_denied_error
from app.tools.base import (
    CompositeToolExecutor,
    ToolCall,
    ToolDefinition,
    ToolResult,
    is_auth_failure_result,
    is_error_shaped_result,
)

#: Prefix of ``ToolDefinition.source`` for an integration tool.
INTEGRATION_SOURCE_PREFIX = "integration:"

STATUS_REJECTED = "401"
STATUS_FORBIDDEN = "403"

#: Distinct tools answering 403 with no successful call before the integration
#: counts as unreadable and is no longer called in the run.
FORBIDDEN_FAIL_FAST = 3

#: ``AssignmentRun.stop_reason`` of a run in which no called integration was readable.
UNREADABLE_STOP_REASON = "integrations_unreadable"

#: Ref of the friction a recorded auth failure is filed under, already disposed
#: of: the run reports the failure on ``integration_auth_failures`` (#2204).
AUTH_FAILURE_RECORDED_REF = "integration auth failure recorded on the run"


def auth_failure_status(content: str) -> str:
    """``"403"`` for a call the credential may not make, ``"401"`` for a credential rejected.

    Read from the status the failure states or the platform's own 403 answer,
    never from a provider's wording: an adapter whose provider says it another
    way writes the status.
    """
    return STATUS_FORBIDDEN if is_access_denied_error(content) else STATUS_REJECTED


class IntegrationAuthGuard:
    """The auth failures of one run, per integration, in the order they came."""

    def __init__(self) -> None:
        self._failures: dict[str, dict[str, Any]] = {}
        self._called: set[str] = set()
        #: Calls of each integration that answered without an auth failure.
        self._answered: dict[str, int] = {}
        self._refresh_failed: set[str] = set()
        self._refused_calls = 0
        #: Per integration called, its calls that succeeded (#7067). Apart from ``_answered``,
        #: which counts an answer that is any error but an auth failure.
        self._reads: dict[str, int] = {}
        self._watched = False
        self._reads_unknown = False

    def watch(self, composite: CompositeToolExecutor) -> None:
        """Record what every tool call *composite* dispatches read, from now on."""
        self._watched = True
        composite.call_observer = self

    def call_started(self, definition: ToolDefinition | None) -> None:
        """A call of the tool *definition* is about to run."""
        integration = _integration_of(definition)
        if integration is not None:
            self._reads.setdefault(integration, 0)
        elif definition is None or not definition.own_records:
            self.mark_reads_unknown()

    def call_ended(self, definition: ToolDefinition | None, result: ToolResult) -> None:
        """The call answered *result*: a read only when it succeeded."""
        integration = _integration_of(definition)
        if integration is None or result.is_error:
            return
        if isinstance(result.content, str) and is_error_shaped_result(result.content):
            return
        self._reads[integration] = self._reads.get(integration, 0) + 1

    def mark_reads_unknown(self) -> None:
        """The run may have read data this record did not see: it concludes nothing."""
        self._reads_unknown = True

    def restore_reads(self, reads: dict[str, int] | None) -> None:
        """Go on from the record of the attempt this one resumes; ``None``: it is unknown."""
        if reads is None:
            self.mark_reads_unknown()
            return
        for integration, count in reads.items():
            self._reads[integration] = self._reads.get(integration, 0) + count

    def integration_reads(self) -> dict[str, int] | None:
        """Each integration the run called and how many of its calls succeeded; ``None`` when unknown."""
        if not self._watched or self._reads_unknown:
            return None
        return dict(self._reads)

    def note_call(self, integration: str) -> None:
        self._called.add(integration)

    def note_answer(self, integration: str) -> None:
        """A call of *integration* answered without an auth failure."""
        self._answered[integration] = self._answered.get(integration, 0) + 1

    def answered_calls(self, integration: str) -> int:
        """Calls of *integration* that answered without an auth failure in this run."""
        return self._answered.get(integration, 0)

    def _rejected_after_reads(self, integration: str) -> bool:
        """401 on *integration* after at least one of its calls answered (#4146)."""
        entry = self._failures.get(integration)
        return entry is not None and entry["status"] == STATUS_REJECTED and integration in self._answered

    def record(self, integration: str, tool: str, content: str, *, after_refresh: bool = False) -> None:
        """Record an auth failure of *tool*.

        *after_refresh*: the call re-minted its token (or tried to) and was still
        refused, so the credential could not be refreshed (#2372).
        """
        status = auth_failure_status(content)
        if after_refresh:
            self._refresh_failed.add(integration)
        entry = self._failures.get(integration)
        if entry is None:
            entry = {"integration": integration, "status": status, "first_tool": tool, "tools": []}
            self._failures[integration] = entry
        elif status == STATUS_REJECTED:
            # A rejected credential outranks a forbidden endpoint: the
            # integration as a whole is unreadable from here on.
            entry["status"] = STATUS_REJECTED
        if tool not in entry["tools"]:
            entry["tools"].append(tool)

    def _all_forbidden(self, integration: str) -> bool:
        """403 on every call of *integration* so far: none of its reads succeeded."""
        entry = self._failures.get(integration)
        return entry is not None and entry["status"] == STATUS_FORBIDDEN and integration not in self._answered

    def rejected(self, integration: str) -> bool:
        """Whether *integration* is not called again in this run."""
        entry = self._failures.get(integration)
        if entry is None:
            return False
        if entry["status"] == STATUS_REJECTED:
            return True
        return self._all_forbidden(integration) and len(entry["tools"]) >= FORBIDDEN_FAIL_FAST

    def refresh_failed(self, integration: str) -> bool:
        """Whether a re-mint of *integration*'s token was made, or failed, before its failure."""
        return integration in self._refresh_failed

    def failures_of(self, integration: str) -> str | None:
        """The recorded status of *integration* (``"401"`` / ``"403"``), ``None`` when it never failed."""
        entry = self._failures.get(integration)
        return entry["status"] if entry else None

    def refuse(self) -> None:
        self._refused_calls += 1

    @property
    def refused_calls(self) -> int:
        """Calls refused without being sent because their credential was rejected."""
        return self._refused_calls

    def failures(self) -> list[dict[str, Any]]:
        """``[{integration, status, first_tool, tools, readable}]``; empty when none failed.

        ``readable`` is false for a credential rejected before any call answered
        and for an integration whose every call answered 403; it is true for a
        403 on some tools only and for a credential rejected after reads (#4146).
        """
        return [
            dict(
                entry,
                tools=list(entry["tools"]),
                readable=(entry["status"] == STATUS_FORBIDDEN and not self._all_forbidden(name))
                or self._rejected_after_reads(name),
            )
            for name, entry in self._failures.items()
        ]

    def coverage(self) -> dict[str, list[str]]:
        """Which integrations the run could read.

        ``readable`` (no auth failure), ``partial`` (403 on some tools, others
        answered), ``forbidden`` (403 on every call), ``rejected_after_reads``
        (401 after at least one call answered: read, then rejected, #4146) and
        ``rejected`` (401 before any call answered: no data read).
        """
        rejected_after_reads = sorted(k for k in self._failures if self._rejected_after_reads(k))
        rejected = sorted(
            k for k, v in self._failures.items() if v["status"] == STATUS_REJECTED and k not in rejected_after_reads
        )
        forbidden = sorted(k for k in self._failures if self._all_forbidden(k))
        partial = sorted(k for k, v in self._failures.items() if v["status"] == STATUS_FORBIDDEN and k not in forbidden)
        readable = sorted(self._called - set(self._failures))
        return {
            "readable": readable,
            "partial": partial,
            "forbidden": forbidden,
            "rejected_after_reads": rejected_after_reads,
            "rejected": rejected,
        }

    def unreadable(self) -> bool:
        """An auth failure, and no integration the run called could be read."""
        if not self._failures:
            return False
        cov = self.coverage()
        return not cov["readable"] and not cov["partial"] and not cov["rejected_after_reads"]

    def coverage_notice(self) -> str:
        """What the result must say about the data it had; empty when nothing failed."""
        if not self._failures:
            return ""
        cov = self.coverage()
        lines = ["**Integration coverage: degraded.** This result was produced without some of its data."]
        if cov["rejected"]:
            lines.append("- Credential rejected (401), no data read: " + ", ".join(cov["rejected"]) + ".")
        for name in cov["rejected_after_reads"]:
            n = self.answered_calls(name)
            calls = "call" if n == 1 else "calls"
            lines.append(f"- Credential rejected (401) after {n} successful {calls}: {name}; later calls not made.")
        if cov["forbidden"]:
            lines.append("- Forbidden (403) on every call, no data read: " + ", ".join(cov["forbidden"]) + ".")
        for name in cov["partial"]:
            tools = ", ".join(self._failures[name]["tools"])
            lines.append(f"- {name}: forbidden (403) on {tools}; its other reads succeeded.")
        lines.append("- Readable: " + (", ".join(cov["readable"]) if cov["readable"] else "none") + ".")
        # A platform-managed token the platform could not refresh (a 401 after a
        # re-mint) is nobody's to re-authorize: the run is retried (#4147). A 403
        # is a permission failure whatever the re-mint did, and keeps its wording.
        # A credential rejected after reads is as much to re-authorize as one
        # rejected on its first call (#7005).
        by_hand = [name for name in cov["rejected"] + cov["rejected_after_reads"] if name not in self._refresh_failed]
        if by_hand or cov["forbidden"] or cov["partial"]:
            lines.append("Re-authorize the integration(s) above, then run it again before relying on it.")
        else:
            lines.append(
                "The platform could not refresh the token of the integration(s) above in this run: "
                "run it again before relying on it."
            )
        return "\n".join(lines)

    def coverage_record(self) -> dict[str, Any]:
        """The machine-readable coverage of the run: ``degraded``, ``unreadable`` and :meth:`coverage`."""
        return {"degraded": bool(self._failures), "unreadable": self.unreadable(), **self.coverage()}


def _integration_of(definition: ToolDefinition | None) -> str | None:
    """The provider key of an integration tool; ``None`` for any other tool."""
    source = definition.source if definition is not None else None
    if isinstance(source, str) and source.startswith(INTEGRATION_SOURCE_PREFIX):
        return source[len(INTEGRATION_SOURCE_PREFIX) :]
    return None


def stored_reads(value: object) -> dict[str, int] | None:
    """A record of :meth:`IntegrationAuthGuard.integration_reads` read back from JSON; ``None`` when there is none."""
    if not isinstance(value, dict):
        return None
    return {str(name): count for name, count in value.items() if isinstance(count, int) and not isinstance(count, bool)}


def with_coverage_key(result: str | None, record: dict[str, Any]) -> str | None:
    """*result* (a JSON object) with ``_coverage`` set to *record*.

    A JSON-output agent's result is parsed by its readers, so the coverage goes
    in a key instead of a prose notice. ``None`` when *result* is not a JSON
    object: the caller keeps it as it came (the run record still carries the
    failures and the stop reason).
    """
    if not result:
        return None
    try:
        parsed = json.loads(result)
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    parsed["_coverage"] = record
    return json.dumps(parsed, ensure_ascii=False)


def auth_failures_line(failures: list[dict[str, Any]] | None) -> str:
    """One line naming a run's integration auth failures, for a run list or detail."""
    if not failures:
        return ""
    parts = []
    for f in failures:
        if not isinstance(f, dict):
            continue
        tools = ", ".join(str(t) for t in (f.get("tools") or []))
        state = "readable in part" if f.get("readable") else "no data read"
        parts.append(f"{f.get('integration', '?')} {f.get('status', '?')} ({state}; {tools})")
    return "Integration auth failures: " + "; ".join(parts) if parts else ""


class AuthGuardedExecutor:
    """The run's integration executor behind its :class:`IntegrationAuthGuard`.

    Everything but ``execute_tool`` is the inner executor's (``refusals``,
    ``on_composite``, ``file_context``, the delegation bookkeeping), so the
    composite and the run's teardown see the same executor as before.

    An integration whose token the platform re-mints (a tool whose ``entity_id``
    is among the inner executor's ``remintable`` ids) is not refused on a 401
    its call answered with no re-mint attempted: the call is sent once more with
    a forced re-mint (:data:`FORCE_TOKEN_REMINT`, taken by the provider's
    proactive refresh), and only a failure of that retry is recorded, as a
    credential that could not be refreshed (#4165). A 403 is never retried.
    """

    def __init__(self, inner: Any, definitions: list[ToolDefinition], guard: IntegrationAuthGuard) -> None:
        self.__dict__["_inner"] = inner
        self.__dict__["_guard"] = guard
        remintable = frozenset(getattr(inner, "remintable", None) or ())
        #: Tools whose integration's token the platform re-mints (#4165).
        self.__dict__["_remintable"] = frozenset(
            d.name for d in definitions if d.entity_id is not None and str(d.entity_id) in remintable
        )
        self.__dict__["_integration_of"] = {
            d.name: d.source[len(INTEGRATION_SOURCE_PREFIX) :]
            for d in definitions
            if isinstance(d.source, str) and d.source.startswith(INTEGRATION_SOURCE_PREFIX)
        }

    def __getattr__(self, name: str) -> Any:
        return getattr(self.__dict__["_inner"], name)

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(self.__dict__["_inner"], name, value)

    async def execute_tool(self, call: ToolCall) -> ToolResult:
        integration = self._integration_of.get(call.name)
        guard: IntegrationAuthGuard = self._guard
        inner = self._inner
        if integration is None:
            passed: ToolResult = await inner.execute_tool(call)
            return passed
        if guard.rejected(integration):
            guard.refuse()
            rejected = guard.failures_of(integration) == STATUS_REJECTED
            if rejected and guard.refresh_failed(integration):
                # The token was re-minted (or the re-mint failed) and still
                # refused: the platform could not refresh it, nobody has to
                # re-authorize anything (#2372).
                content = (
                    f"Error: not called. The {integration} integration's credential could not be "
                    "refreshed earlier in this run (a token re-mint was refused), so none of its "
                    "tools can read anything in this run. Do not retry its tools: say in your "
                    f"answer that {integration} data was unavailable in this run, and do not infer it."
                )
            else:
                why = (
                    "rejected this run's credential (authentication failed)"
                    if rejected
                    else f"answered 403 Forbidden on {FORBIDDEN_FAIL_FAST} tools with no successful read"
                )
                content = (
                    f"Error: not called. The {integration} integration {why} earlier in this run, "
                    "so none of its tools can read anything until it is re-authorized. Do not retry "
                    f"its tools: say in your answer that {integration} data was unavailable, and do "
                    "not infer it."
                )
            return ToolResult(
                tool_call_id=call.id,
                content=content,
                is_error=True,
                refused=True,
                auth_failure_recorded=f"{integration} {guard.failures_of(integration)}",
            )
        guard.note_call(integration)
        # The token re-mints this call makes (AutoRefreshClient): a 401 answered
        # after one is a credential that could not be refreshed, told apart from
        # a static credential's rejection (#2372). A call whose re-mint succeeded
        # and whose retry answered is no failure at all.
        refreshes: list[str] = []
        token = TOKEN_REFRESH_OUTCOMES.set(refreshes)
        try:
            result: ToolResult = await inner.execute_tool(call)
        finally:
            TOKEN_REFRESH_OUTCOMES.reset(token)
        content = result.content if isinstance(result.content, str) else ""
        failed = bool(content) and is_auth_failure_result(content)
        if (
            failed
            and not refreshes
            and call.name in self._remintable
            and auth_failure_status(content) == STATUS_REJECTED
        ):
            # A platform-minted token that expired on a call that never tried
            # to re-mint it: re-mint once and send the call again before the
            # integration is refused for the run (#4165).
            result = await self._retry_with_remint(call)
            content = result.content if isinstance(result.content, str) else ""
            failed = bool(content) and is_auth_failure_result(content)
            # Still refused after the re-mint (or the re-mint failed): the
            # platform could not refresh its own token, nobody has to
            # re-authorize anything.
            refreshes = ["forced"]
        if failed:
            guard.record(integration, call.name, content, after_refresh=bool(refreshes))
            # Recorded on the run (integration_auth_failures, coverage notice):
            # the loop files its friction already disposed of (#2204).
            result.auth_failure_recorded = f"{integration} {guard.failures_of(integration)}"
        else:
            guard.note_answer(integration)
        return result

    async def _retry_with_remint(self, call: ToolCall) -> ToolResult:
        """Send *call* once more, its token re-minted first (#4165).

        The forced re-mint is taken by the first proactive refresh the retry
        makes (:func:`app.integrations.http.ensure_fresh_token`).
        """
        outcomes = TOKEN_REFRESH_OUTCOMES.set([])
        forced = FORCE_TOKEN_REMINT.set([True])
        try:
            result: ToolResult = await self._inner.execute_tool(call)
        finally:
            FORCE_TOKEN_REMINT.reset(forced)
            TOKEN_REFRESH_OUTCOMES.reset(outcomes)
        return result
