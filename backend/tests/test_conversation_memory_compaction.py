"""Tests for the conversation compactor's response parser.

These tests pin down the contract of
:func:`app.services.conversation_memory._parse_compaction_json` so its
hardening doesn't regress:

- valid JSON
- JSON wrapped in a Markdown code fence
- JSON with prose preamble / trailing commentary
- JSON with trailing commas (json-repair territory)
- truncated JSON ("max_tokens" cut-off)
- free text with no JSON at all, kept whole and never pinned
- empty / non-dict / completely unparseable garbage

The high-level :func:`_compact_messages` LLM call is also exercised with
a stub provider to verify that the strict JSON schema is wired into the
``structured_output`` kwarg when the provider exposes a recognisable
``provider_name`` (regression coverage for the original silent-failure
mode where the compactor was sent without any schema enforcement).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

import pytest

from app.llm.base import ChatMessage, ChatResponse
from app.llm.openai_provider import OpenAIProvider
from app.services import conversation_memory as cm
from app.services.structured_output import build_native_structured_output

# ---------------------------------------------------------------------------
# _parse_compaction_json — happy paths
# ---------------------------------------------------------------------------


def test_parse_compaction_json_clean_json() -> None:
    raw = (
        '{"directives": ["use subregion not country", "prefix currency with €"], '
        '"summary": "- discussed dashboards\\n- agreed on YTD averages"}'
    )
    directives, summary = cm._parse_compaction_json(raw)
    assert directives == [
        "use subregion not country",
        "prefix currency with €",
    ]
    assert "discussed dashboards" in summary
    assert "YTD averages" in summary


def test_parse_compaction_json_strips_markdown_fence() -> None:
    raw = '```json\n{"directives": ["answer in French"], "summary": "- one\\n- two"}\n```'
    directives, summary = cm._parse_compaction_json(raw)
    assert directives == ["answer in French"]
    assert summary.startswith("- one")


def test_parse_compaction_json_skips_empty_fence_stub() -> None:
    """The model sometimes emits an empty ```json``` stub before the
    real payload. The parser must skip the empty fence and read the JSON from
    the later fence instead of failing at char 0 and dropping all directives.
    """
    raw = (
        "```json\n```\n\n"  # empty stub fence (the trigger)
        "```json\n"
        '{"directives": ["answer in French"], "summary": "- one\\n- two"}\n'
        "```"
    )
    directives, summary = cm._parse_compaction_json(raw)
    assert directives == ["answer in French"]
    assert summary.startswith("- one")


def test_parse_compaction_json_handles_prose_preamble() -> None:
    """A model that ignores the 'no preamble' instruction must still parse."""
    raw = (
        "Sure! Here is the compaction output you requested:\n\n"
        '{"directives": ["use dashboard X"], "summary": "- discussed dashboard X"}'
    )
    directives, summary = cm._parse_compaction_json(raw)
    assert directives == ["use dashboard X"]
    assert "dashboard X" in summary


def test_parse_compaction_json_repairs_trailing_commas() -> None:
    """json-repair must rescue trailing-comma JSON without dropping directives."""
    raw = '{"directives": ["A", "B", "C",], "summary": "- ok",}'
    directives, summary = cm._parse_compaction_json(raw)
    assert directives == ["A", "B", "C"]
    assert summary == "- ok"


# ---------------------------------------------------------------------------
# _parse_compaction_json — recovery paths
# ---------------------------------------------------------------------------


def test_parse_compaction_json_keeps_the_rules_of_truncated_json() -> None:
    """A response with no closing brace keeps every rule it lists: in the
    directives when json-repair reads the object, else in the summary."""
    raw = (
        '{"directives": ["use subregion",\n'
        "- use subregion not country\n"
        "- prefix currency with €\n"
        "- answer in markdown\n"
    )
    directives, summary = cm._parse_compaction_json(raw)

    kept = " | ".join([*directives, summary]).lower()
    assert "subregion" in kept
    assert "currency" in kept
    assert "markdown" in kept


@pytest.mark.parametrize(
    "raw",
    [
        "Here are the active directives:\n- use subregion filter\n\nSummary:\n- discussed dashboards\n",
        "Summary:\n- discussed dashboards\n\nDirectives:\n- use subregion filter\n",
        "Voici les règles :\n- use subregion filter\n\nRésumé :\n- discussed dashboards\n",
    ],
    ids=["rules-first", "summary-first", "french-headings"],
)
def test_parse_compaction_json_keeps_free_text_whole_and_pins_nothing(
    raw: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When the model abandons JSON entirely, nothing says which bullets are
    the user's rules: none is pinned (a recap line would become a permanent
    rule) and none is lost (the answer is the summary, word for word)."""
    with caplog.at_level(logging.WARNING, logger=cm.logger.name):
        directives, summary = cm._parse_compaction_json(raw)

    assert directives == []
    assert summary == raw

    # The warning log must include metadata operators can act on
    # (length, first parse error) but must NOT include
    # the raw response — that ships at DEBUG behind a redaction step.
    warning_records = [
        record for record in caplog.records if record.levelno == logging.WARNING and "non-JSON output" in record.message
    ]
    assert warning_records, "expected exactly one non-JSON output warning"
    for record in warning_records:
        assert "raw_len" in record.message, "warning must surface the raw length so operators can size budgets"
        assert "discussed dashboards" not in record.message, (
            "raw response content must not appear at WARNING (PII/credential leak risk)"
        )


def test_parse_compaction_json_handles_unparseable_garbage(
    caplog: pytest.LogCaptureFixture,
) -> None:
    raw = "💥 the LLM crashed mid-thought 💥"
    with caplog.at_level(logging.WARNING, logger=cm.logger.name):
        directives, summary = cm._parse_compaction_json(raw)
    assert directives == []
    # Falls back to raw summary preservation so the system message still
    # carries *something* from the failed compaction.
    assert summary.startswith("💥") or summary == ""


def test_parse_compaction_json_empty_string() -> None:
    """Empty input must not raise and must not log warnings."""
    directives, summary = cm._parse_compaction_json("")
    assert directives == []
    assert summary == ""


def test_parse_compaction_json_non_dict_top_level() -> None:
    """A bare JSON list at the top level is unsupported but must not raise."""
    raw = '["use subregion not country"]'
    directives, summary = cm._parse_compaction_json(raw)
    # No assertion on exact content — what is read depends on
    # json-repair's behaviour. The contract
    # here is *no exception* and a typed tuple shape.
    assert isinstance(directives, list)
    assert isinstance(summary, str)


def test_parse_compaction_json_recovers_directives_when_field_is_string() -> None:
    """When SAP returns a dict whose
    ``directives`` field is the wrong shape (a single bullet-list string
    instead of an array of strings) but the ``summary`` is non-empty,
    the directives must be read from its bulleted lines instead
    of being silently dropped.

    The previous shape replaced the string with ``[]`` and returned
    immediately because the early-return gate only checked
    ``directives or summary.strip()`` — so any time ``summary`` was
    non-empty, every directive bullet inside the misshapen field was
    lost.
    """
    raw = (
        '{"directives": "- use subregion filter, not country\\n'
        "- prefix currency with €\\n"
        '- answer in markdown", '
        '"summary": "User asked for region-by-region revenue."}'
    )
    directives, summary = cm._parse_compaction_json(raw)
    lowered = {d.lower() for d in directives}
    assert any("subregion filter" in d for d in lowered)
    assert any("currency" in d for d in lowered)
    assert any("markdown" in d for d in lowered)
    # Summary must survive verbatim — the SAP-returned string was
    # already in the right shape, only the directives field was
    # misshapen.
    assert "region-by-region" in summary


def test_parse_compaction_json_string_directives_without_bullets_yields_empty() -> None:
    """A misshapen ``directives`` string with no bullet markers
    degrades cleanly to an empty list — we don't want to invent
    directives by splitting on commas / sentences.
    """
    raw = '{"directives": "no specific constraints today", "summary": "Light conversation."}'
    directives, summary = cm._parse_compaction_json(raw)
    assert directives == []
    assert summary == "Light conversation."


def test_parse_compaction_json_dict_directives_drops_silently() -> None:
    """A misshapen ``directives`` dict (or any other non-list, non-string
    shape) produces no directives but does not raise."""
    raw = '{"directives": {"x": "y"}, "summary": "Some summary text."}'
    directives, summary = cm._parse_compaction_json(raw)
    assert directives == []
    assert summary == "Some summary text."


def test_parse_compaction_json_list_directives_drops_blank_and_non_strings() -> None:
    """A list with mixed-type entries: SAP normalises non-strings into
    their stringified form (``42`` -> ``'42'``, ``null`` -> dropped),
    and the parser then drops any entry that is blank after ``.strip()``
    so an all-whitespace string doesn't survive as a directive. The
    real-string entries always survive.
    """
    raw = '{"directives": ["use subregion", "", "   ", null, "answer in markdown"], "summary": "Mixed list."}'
    directives, summary = cm._parse_compaction_json(raw)
    # Every entry left in the list is a non-empty stripped string.
    assert all(isinstance(d, str) and d.strip() for d in directives)
    # The two real directives must survive.
    assert "use subregion" in directives
    assert "answer in markdown" in directives
    assert summary == "Mixed list."


# ---------------------------------------------------------------------------
# _preview_raw_output
# ---------------------------------------------------------------------------


def test_preview_raw_output_flattens_newlines() -> None:
    raw = "line one\nline two\rline three\tindented"
    preview = cm._preview_raw_output(raw)
    assert "\n" not in preview
    assert "\r" not in preview
    assert "\t" not in preview
    assert "\\n" in preview
    assert "\\t" in preview


def test_preview_raw_output_truncates_with_marker() -> None:
    raw = "x" * 1000
    preview = cm._preview_raw_output(raw, max_chars=50)
    assert preview.endswith("…")
    assert len(preview) == 51  # 50 chars + 1-char ellipsis


def test_preview_raw_output_empty_string() -> None:
    assert cm._preview_raw_output("") == ""


# ---------------------------------------------------------------------------
# _bulleted_lines
# ---------------------------------------------------------------------------


def test_extract_bullets_skips_section_headers() -> None:
    raw = (
        "- Directives:\n"
        "- use subregion not country\n"
        "* prefix currency with €\n"
        "• answer in markdown\n"
        "1. always use YTD averages\n"
        "2) align decimals to 2\n"
    )
    bullets = cm._bulleted_lines(raw)
    # Header "- Directives:" must be dropped; the five real bullets kept.
    assert "Directives:" not in bullets
    assert len(bullets) == 5
    assert "use subregion not country" in bullets
    assert "always use YTD averages" in bullets


def test_extract_bullets_deduplicates() -> None:
    """Bullet recovery must collapse case-insensitive duplicates so a
    flaky model that repeats itself doesn't fill the directive cap."""
    raw = (
        "- use subregion not country\n"
        "- use subregion not country\n"
        "- Use Subregion Not Country\n"
        "* prefix currency with €\n"
    )
    assert cm._bulleted_lines(raw) == [
        "use subregion not country",
        "prefix currency with €",
    ]


def test_extract_bullets_drops_too_short_fragments() -> None:
    """Single-letter / 2-char bullets are almost always noise (section
    labels, table-of-contents markers, etc.) — they must not pollute
    the recovered directive list."""
    raw = (
        "- A\n"  # 1 char — dropped
        "- ok\n"  # 2 chars — dropped
        "- yes\n"  # 3 chars (boundary) — kept
        "- use subregion not country\n"
    )
    bullets = cm._bulleted_lines(raw)
    assert "A" not in bullets
    assert "ok" not in bullets
    assert "yes" in bullets
    assert "use subregion not country" in bullets


# ---------------------------------------------------------------------------
# _redact_sensitive — credential-shaped tokens stripped before logging
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected_marker",
    [
        # Authorization headers
        ("Authorization: Bearer sk_abcdefghijklmnop", "<redacted-auth-header>"),
        ("Basic dXNlcjpwYXNzd29yZGFiYzEyMw==", "<redacted-auth-header>"),
        # Platform API keys
        ("fcp-1234567890abcdef1234567890abcdef", "<redacted-apikey>"),
        ("mcp-AABBCCDDEEFF0011223344556677889900", "<redacted-apikey>"),
        ("ghp_aaaabbbbccccddddeeeeffff00001111", "<redacted-apikey>"),
        ("xoxb-1234567890-1234567890123-abcdefghijklmnop", "<redacted-apikey>"),
        # JWT
        (
            "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NSJ9.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c",
            "<redacted-jwt>",
        ),
        # Long base64-ish blob (catch-all)
        ("abcdefghijklmnopqrstuvwxyz0123456789ABCDEF1234", "<redacted-token>"),
    ],
)
def test_redact_sensitive_replaces_credential_shaped_tokens(raw: str, expected_marker: str) -> None:
    redacted = cm._redact_sensitive(raw)
    assert expected_marker in redacted
    # The original credential body must NOT survive in the output.
    # We check by asserting the substring after the credential prefix
    # is gone — for the catch-all case we just check the full string
    # was replaced.
    if expected_marker == "<redacted-token>":
        assert raw not in redacted
    else:
        # First 8+ chars of the credential payload must be gone.
        cred_body = raw.split(maxsplit=1)[-1] if " " in raw else raw[-32:]
        # Allow short prefixes / dashes to remain — the redaction
        # marker just has to replace the long secret-shaped run.
        assert cred_body[-16:] not in redacted, f"credential payload leaked through redaction: {redacted!r}"


def test_redact_sensitive_keeps_directive_text_intact() -> None:
    """Realistic Pinned Directives must NOT be falsely redacted."""
    raw = (
        "- use field filter on subregion, not country\n"
        "- ADS metrics must be YTD average\n"
        "- currency prefix is €\n"
        "- always prefix dataset names with prod_\n"
    )
    # No credential-shaped tokens in this text — the redactor must be
    # a no-op so the warning log's debug preview stays informative.
    assert cm._redact_sensitive(raw) == raw


def test_preview_raw_output_redacts_credentials() -> None:
    """The debug-level preview helper must redact credential-shaped
    tokens *and* flatten control characters."""
    raw = (
        "User asked: please use the token\n"
        "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.payload.signature\n"
        "and also the api key fcp-1234567890abcdef1234567890abcdef\n"
    )
    preview = cm._preview_raw_output(raw)
    # No raw newlines in the single-line preview.
    assert "\n" not in preview
    # Both credential shapes must be redacted away from the preview.
    assert "Bearer eyJ" not in preview
    assert "fcp-1234567890abcdef" not in preview
    assert "<redacted" in preview


# ---------------------------------------------------------------------------
# _parse_compaction_json — DEBUG-gated raw preview
# ---------------------------------------------------------------------------


def test_parse_compaction_json_emits_debug_preview_when_debug_enabled(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When DEBUG logging is enabled, the redacted preview ships as a
    separate DEBUG record (operators can still diagnose); the WARNING
    remains metadata-only."""
    raw = "Here are the active directives:\n- use subregion filter, not country\n- prefix currency with €\n"
    with caplog.at_level(logging.DEBUG, logger=cm.logger.name):
        cm._parse_compaction_json(raw)

    debug_records = [
        record for record in caplog.records if record.levelno == logging.DEBUG and "raw_preview" in record.message
    ]
    assert debug_records, "DEBUG preview was not emitted when DEBUG was enabled"


def test_parse_compaction_json_omits_debug_preview_when_only_warning_enabled(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """At WARNING-only (default production) the raw response must NOT
    appear in any log record — no PII / credential exposure path."""
    raw = "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.payload.signature\n- use subregion filter, not country\n"
    with caplog.at_level(logging.WARNING, logger=cm.logger.name):
        cm._parse_compaction_json(raw)

    # The raw text (including the JWT) must not survive in any record
    # the WARNING-level handler would emit.
    for record in caplog.records:
        assert "raw_preview" not in record.message, "raw_preview must be DEBUG-only"
        assert "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" not in record.message, (
            "credential payload leaked into WARNING log"
        )


# ---------------------------------------------------------------------------
# _compact_messages — schema wiring
# ---------------------------------------------------------------------------


@dataclass
class _StubLLM:
    """Minimal LLM stub that records the kwargs it was called with."""

    provider_name: str = "openai"
    canned_response: str = '{"directives": ["use subregion"], "summary": "- discussed dashboards"}'
    last_kwargs: dict[str, Any] | None = None

    async def chat(self, **kwargs: Any) -> ChatResponse:
        self.last_kwargs = kwargs
        return ChatResponse(content=self.canned_response, model="stub")


class _SchemaStubLLM(_StubLLM):
    """The same, for a provider whose API takes a schema."""

    structured_output_format = OpenAIProvider.structured_output_format


def test_compact_messages_passes_native_structured_output() -> None:
    """OpenAI-style provider must receive a JSON-schema response_format."""
    llm = _SchemaStubLLM()
    messages = [
        ChatMessage(role="user", content="hi"),
        ChatMessage(role="assistant", content="hello"),
    ]
    directives, summary = asyncio.run(cm._compact_messages(llm, messages))  # type: ignore[arg-type]

    assert llm.last_kwargs is not None
    assert "structured_output" in llm.last_kwargs, "compactor must pass structured_output when provider supports it"
    so = llm.last_kwargs["structured_output"]
    assert so["type"] == "json_schema"
    # The schema must include both required keys so the model is forced
    # into the expected shape.
    schema_props = so["json_schema"]["schema"]["properties"]
    assert "directives" in schema_props
    assert "summary" in schema_props

    # max_tokens budget was raised from the cramped 700 default.
    assert llm.last_kwargs["max_tokens"] >= 1000

    # Sanity-check the parsed output round-tripped correctly.
    assert "use subregion" in directives
    assert "discussed dashboards" in summary


def test_compact_messages_handles_provider_without_native_support() -> None:
    """Unknown provider must still get the prompt + retry without the kwarg."""
    llm = _StubLLM(provider_name="some-exotic-provider")
    messages = [
        ChatMessage(role="user", content="hi"),
        ChatMessage(role="assistant", content="hello"),
    ]
    directives, _summary = asyncio.run(cm._compact_messages(llm, messages))  # type: ignore[arg-type]

    assert llm.last_kwargs is not None
    # No native structured output → kwarg omitted entirely.
    assert "structured_output" not in llm.last_kwargs
    assert "use subregion" in directives


# ---------------------------------------------------------------------------
# _compact_messages — narrow TypeError retry
# ---------------------------------------------------------------------------


class _RejectsStructuredOutputStub:
    """Provider stub whose signature does not accept ``structured_output``.

    Mimics the failure mode of a very old hand-rolled provider that
    forgot to declare ``**kwargs``: Python raises ``TypeError`` with
    the canonical ``...got an unexpected keyword argument 'structured_output'``
    message. The compactor must retry without the kwarg.
    """

    provider_name = "openai"
    structured_output_format = OpenAIProvider.structured_output_format

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def chat(
        self,
        *,
        messages: list[ChatMessage],
        max_tokens: int,
        temperature: float,
        model: str | None = None,
    ) -> ChatResponse:
        # Record what we were called with so the test can assert on the
        # exact retry shape. ``model`` is accepted (every real provider
        # takes it) so the stub rejects ONLY ``structured_output``.
        self.calls.append(
            {
                "messages": messages,
                "max_tokens": max_tokens,
                "temperature": temperature,
                "model": model,
            }
        )
        return ChatResponse(
            content='{"directives": ["use subregion"], "summary": "- ok"}',
            model="stub",
        )


def test_compact_messages_retries_without_structured_output_on_signature_mismatch() -> None:
    """When the provider stub specifically rejects ``structured_output``
    (Python's canonical unexpected-keyword-argument error), the compactor
    retries once without the kwarg and the call succeeds. Direct guard
    against a retry that is too broad (narrow the retry to the
    one case it was designed for)."""

    llm = _RejectsStructuredOutputStub()
    assert build_native_structured_output(llm, cm._COMPACTOR_SCHEMA), "the first attempt must carry the kwarg"
    messages = [
        ChatMessage(role="user", content="hi"),
        ChatMessage(role="assistant", content="hello"),
    ]
    directives, _summary = asyncio.run(cm._compact_messages(llm, messages))  # type: ignore[arg-type]

    # First attempt raised TypeError (kwarg unsupported); second attempt
    # succeeded without the kwarg → 1 call recorded (the failed one
    # never made it past the signature check).
    assert len(llm.calls) == 1
    assert "use subregion" in directives


class _BuggyChatStub:
    """Provider stub that raises an UNRELATED ``TypeError`` mid-flight.

    Simulates an SDK-side bug (e.g. wrong type for an internal field
    after the request has been prepared). The compactor must NOT
    silently swallow this with a retry — that would double the latency
    and token cost for a call that's going to fail again, and mask the
    real bug from production logs.
    """

    provider_name = "openai"
    structured_output_format = OpenAIProvider.structured_output_format

    def __init__(self) -> None:
        self.call_count = 0

    async def chat(self, **kwargs: Any) -> ChatResponse:
        self.call_count += 1
        raise TypeError("internal SDK bug: 'NoneType' object is not subscriptable")


def test_compact_messages_does_not_retry_on_unrelated_type_error() -> None:
    """An unrelated ``TypeError`` (e.g. internal SDK bug, wrong argument
    type, NoneType subscript) must propagate so we don't double-charge
    LLM calls and don't mask real failures from production logs.
    Direct guard against an over-broad retry."""

    llm = _BuggyChatStub()
    assert build_native_structured_output(llm, cm._COMPACTOR_SCHEMA), "the call must carry the kwarg"
    messages = [
        ChatMessage(role="user", content="hi"),
        ChatMessage(role="assistant", content="hello"),
    ]

    with pytest.raises(TypeError, match="internal SDK bug"):
        asyncio.run(cm._compact_messages(llm, messages))  # type: ignore[arg-type]

    # Critically: the buggy chat method was called exactly ONCE — no
    # silent retry, no doubled cost.
    assert llm.call_count == 1


class _BuggyUnknownProviderStub:
    """Same as ``_BuggyChatStub`` but for a provider without native
    structured-output support.

    Here ``structured_output`` is NEVER added to ``chat_kwargs``, so even
    a TypeError mentioning structured_output should NOT trigger a retry
    (the kwarg wasn't passed in the first place — retrying would change
    nothing and just waste a second LLM call)."""

    provider_name = "some-exotic-provider"

    def __init__(self) -> None:
        self.call_count = 0

    async def chat(self, **kwargs: Any) -> ChatResponse:
        self.call_count += 1
        # Even though the message mentions structured_output, the
        # compactor never put that kwarg on the request for this
        # provider, so this is clearly a different bug we should
        # surface.
        raise TypeError(
            "chat() got an unexpected keyword argument 'structured_output' (misleading — kwarg was never passed)"
        )


def test_compact_messages_does_not_retry_when_kwarg_was_never_passed() -> None:
    """If the compactor never put ``structured_output`` on the call (e.g.
    unknown provider), even a TypeError whose message mentions the kwarg
    must NOT trigger a retry — the kwarg wasn't there, so retrying is
    pointless and just doubles the cost."""

    llm = _BuggyUnknownProviderStub()
    messages = [
        ChatMessage(role="user", content="hi"),
        ChatMessage(role="assistant", content="hello"),
    ]

    with pytest.raises(TypeError):
        asyncio.run(cm._compact_messages(llm, messages))  # type: ignore[arg-type]

    assert llm.call_count == 1


# ---------------------------------------------------------------------------
# _parse_compaction_response — clean vs fallback signalling
# ---------------------------------------------------------------------------


def test_parse_compaction_response_clean_on_valid_json() -> None:
    raw = '{"directives": ["use subregion not country"], "summary": "- recap"}'
    res = cm._parse_compaction_response(raw)
    assert res.clean is True
    assert res.directives == ["use subregion not country"]
    assert res.summary == "- recap"
    assert res.parse_error is None
    assert res.raw_len == len(raw)


def test_parse_compaction_response_not_clean_on_prose() -> None:
    """A free-text prose summary (no JSON, no bullets) is the exact shape
    that produced the ``Expecting value: line 1 column 1`` flood. It must
    be flagged ``clean=False`` and keep the prose as the summary."""
    raw = (
        "Here is a summary of what we covered. The user asked about quarterly "
        "revenue and we agreed to use the EMEA dashboard for the figures."
    )
    res = cm._parse_compaction_response(raw)
    assert res.clean is False
    assert res.directives == []  # no bullet markers in prose
    assert res.parse_error is not None
    assert res.raw_len == len(raw)
    assert res.summary.startswith("Here is a summary")


def test_parse_compaction_response_keeps_a_bulleted_answer_as_the_summary() -> None:
    raw = "Directives:\n- use subregion filter, not country\n- prefix currency with €\n"
    res = cm._parse_compaction_response(raw)
    assert res.clean is False
    assert res.directives == []
    assert res.summary == raw


def test_an_answer_within_the_output_budget_is_kept_whole() -> None:
    """The rules may come last: a complete answer of the compactor's budget is
    not cut before them."""
    raw = "- recap line of the conversation\n" * 150 + "Rules:\n- prefix currency with €"
    assert 1500 < len(raw) < 4 * cm._COMPACTOR_MAX_TOKENS
    assert cm._parse_compaction_response(raw).summary.endswith("- prefix currency with €")


def test_parse_compaction_response_empty_carries_no_warning_metadata() -> None:
    res = cm._parse_compaction_response("")
    assert res.clean is False
    assert res.raw_len == 0
    assert res.directives == []
    assert res.summary == ""


# ---------------------------------------------------------------------------
# _split_directive_lines
# ---------------------------------------------------------------------------


def test_split_directive_lines_strips_bullets_and_blanks() -> None:
    block = "- use subregion not country\n* prefix currency with €\n\n• answer in markdown\n"
    assert cm._split_directive_lines(block) == [
        "use subregion not country",
        "prefix currency with €",
        "answer in markdown",
    ]


def test_split_directive_lines_empty_block() -> None:
    assert cm._split_directive_lines("") == []


def test_split_directive_lines_preserves_leading_dash_or_star_in_text() -> None:
    """Regression: a directive whose text
    legitimately starts with a bullet glyph must NOT be corrupted. Only a
    single leading marker *followed by whitespace* is the list bullet; a
    glyph stuck to the content (``-O2``, ``*args``, ``*.csv``) is part of
    the directive and must survive round-tripping verbatim."""
    block = (
        "- compile with -O2 not -O0\n"
        "- expand *args before forwarding\n"
        "- only match *.csv files\n"
        "* -O2 is a leading-dash directive\n"
    )
    assert cm._split_directive_lines(block) == [
        "compile with -O2 not -O0",
        "expand *args before forwarding",
        "only match *.csv files",
        "-O2 is a leading-dash directive",
    ]


def test_strip_bullet_marker_only_strips_one_marker_with_trailing_space() -> None:
    # A real list marker (glyph + whitespace) is stripped exactly once.
    assert cm._strip_bullet_marker("-  use subregion") == "use subregion"
    assert cm._strip_bullet_marker("* prefix currency with €") == "prefix currency with €"
    assert cm._strip_bullet_marker("  • indented bullet") == "indented bullet"
    # A glyph fused to the content is NOT a marker — leave it intact.
    assert cm._strip_bullet_marker("-O2") == "-O2"
    assert cm._strip_bullet_marker("*.csv only") == "*.csv only"
    # Only the first marker goes; a second glyph belongs to the content.
    assert cm._strip_bullet_marker("- -O2") == "-O2"


# ---------------------------------------------------------------------------
# _compact_messages — preserve prior directives + JSON-only retry
# ---------------------------------------------------------------------------


_PROSE_NO_JSON = (
    "The user and assistant discussed quarterly revenue across regions and "
    "agreed to report figures from the EMEA dashboard going forward."
)


class _SequencedStub:
    """LLM stub that returns a scripted sequence of responses.

    The final entry is repeated for any further calls so a test can both
    control each response and assert how many times the compactor invoked
    ``chat`` (initial call + at most one JSON-only retry).
    """

    def __init__(self, responses: list[str], provider_name: str = "openai") -> None:
        self._responses = responses
        self.provider_name = provider_name
        self.calls = 0
        self.last_kwargs: dict[str, Any] | None = None

    async def chat(self, **kwargs: Any) -> ChatResponse:
        self.last_kwargs = kwargs
        idx = min(self.calls, len(self._responses) - 1)
        self.calls += 1
        return ChatResponse(content=self._responses[idx], model="stub-model")


def test_compact_messages_preserves_prior_directives_on_non_json() -> None:
    """Core regression: a prose (non-JSON) compactor response must NOT
    wipe the carried-forward Pinned Directives — the bug behind the
    ``recovered 0 directive(s)`` warning flood."""
    llm = _SequencedStub([_PROSE_NO_JSON])  # repeated for the retry too
    messages = [
        ChatMessage(role="user", content="hi"),
        ChatMessage(role="assistant", content="hello"),
    ]
    directives_block, summary_block = asyncio.run(
        cm._compact_messages(
            llm,  # type: ignore[arg-type]
            messages,
            prior_directives=("- use subregion not country\n- prefix currency with €"),
            prior_summary="- earlier we configured the dashboards",
        )
    )
    # Both prior directives survive despite the non-JSON response.
    assert "use subregion not country" in directives_block
    assert "prefix currency with €" in directives_block
    # Exactly one strict JSON-only retry was attempted (2 calls total).
    assert llm.calls == 2
    # The prose is preserved as the summary, so nothing is lost, and it says
    # that the rules it lists are still active.
    assert summary_block == f"{cm._UNPARSED_ANSWER_LABEL}\n\n{_PROSE_NO_JSON}"


@pytest.mark.parametrize(
    "answer",
    [
        "Summary:\n- discussed dashboards\n\nDirectives:\n- use subregion filter, not country\n",
        "## Règles\n- filtrer par sous-région\n\n## Résumé\n- tableaux de bord évoqués\n",
        "Regeln:\n1. nach Teilregion filtern\n\nZusammenfassung:\n- Dashboards besprochen\n",
    ],
    ids=["english", "french", "german"],
)
def test_an_answer_in_prose_pins_nothing_and_reaches_the_next_compaction_whole(answer: str) -> None:
    """No heading is read, in any language: a recap line never becomes a
    permanent rule, and every rule the answer lists is still in front of the
    agent and of the next compaction, headings included."""
    llm = _SequencedStub([answer])
    messages = [ChatMessage(role="user", content="hi")]
    directives, summary = asyncio.run(
        cm._compact_messages(llm, messages, prior_directives="- currency prefix is €")  # type: ignore[arg-type]
    )
    assert directives == "- currency prefix is €"
    rendered = cm._render_compaction_message(directives=directives, summary=summary, compacted_count=3)
    assert cm._UNPARSED_ANSWER_LABEL in rendered.content
    prior_directives, prior_summary = cm._parse_compaction_message(rendered.content)
    assert prior_directives == directives
    assert answer.strip() in prior_summary


def test_prose_answers_in_a_row_do_not_stack_their_label() -> None:
    llm = _SequencedStub([_PROSE_NO_JSON])
    messages = [ChatMessage(role="user", content="hi")]
    summary = ""
    for _ in range(3):
        _, summary = asyncio.run(cm._compact_messages(llm, messages, prior_summary=summary))  # type: ignore[arg-type]
    assert summary.count(cm._UNPARSED_ANSWER_LABEL) == 1


def test_a_clean_answer_carries_no_label() -> None:
    llm = _SequencedStub(['{"directives": ["a rule"], "summary": "- recap"}'])
    messages = [ChatMessage(role="user", content="hi")]
    _, summary = asyncio.run(cm._compact_messages(llm, messages))  # type: ignore[arg-type]
    assert summary == "- recap"


def test_compact_messages_json_only_retry_recovers() -> None:
    """When the first response is prose but the retry returns valid JSON,
    the retry result is used and the stale prior directive is NOT
    force-merged (the model's roll-forward is trusted on a clean parse)."""
    good = '{"directives": ["use region X only"], "summary": "- recap"}'
    llm = _SequencedStub([_PROSE_NO_JSON, good])
    messages = [
        ChatMessage(role="user", content="hi"),
        ChatMessage(role="assistant", content="hello"),
    ]
    directives_block, summary_block = asyncio.run(
        cm._compact_messages(
            llm,  # type: ignore[arg-type]
            messages,
            prior_directives="- stale prior directive",
        )
    )
    assert llm.calls == 2
    assert "use region X only" in directives_block
    assert "stale prior directive" not in directives_block
    assert "recap" in summary_block


def test_compact_messages_no_retry_when_first_response_is_clean() -> None:
    """A clean first response must NOT trigger the JSON-only retry."""
    good = '{"directives": ["a"], "summary": "- s"}'
    llm = _SequencedStub([good])
    messages = [ChatMessage(role="user", content="hi")]
    asyncio.run(cm._compact_messages(llm, messages))  # type: ignore[arg-type]
    assert llm.calls == 1


def test_compact_messages_logs_info_when_prior_directives_preserved(
    caplog: pytest.LogCaptureFixture,
) -> None:
    llm = _SequencedStub([_PROSE_NO_JSON])
    messages = [ChatMessage(role="user", content="hi")]
    with caplog.at_level(logging.INFO, logger=cm.logger.name):
        asyncio.run(
            cm._compact_messages(
                llm,  # type: ignore[arg-type]
                messages,
                prior_directives="- use subregion not country",
            )
        )
    info_records = [r for r in caplog.records if r.levelno == logging.INFO]
    assert any("preserved" in r.getMessage() for r in info_records), (
        "preservation of prior directives must log at INFO, not WARNING"
    )
    # No WARNING-level "non-JSON output" noise when nothing was lost.
    assert not any(r.levelno == logging.WARNING and "non-JSON output" in r.getMessage() for r in caplog.records)
    # Provider/model surfaced for diagnosis.
    assert any("provider=" in r.getMessage() for r in info_records)


def test_compact_messages_warns_when_no_prior_directives_to_preserve(
    caplog: pytest.LogCaptureFixture,
) -> None:
    llm = _SequencedStub([_PROSE_NO_JSON])
    messages = [ChatMessage(role="user", content="hi")]
    with caplog.at_level(logging.WARNING, logger=cm.logger.name):
        directives_block, _summary = asyncio.run(
            cm._compact_messages(llm, messages)  # type: ignore[arg-type]
        )
    assert directives_block == ""
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING and "non-JSON output" in r.getMessage()]
    assert warnings, "expected a WARNING when there are no prior directives to save"
    assert "provider=" in warnings[0].getMessage()


# ---------------------------------------------------------------------------
# _compact_messages — an answer cut at max_tokens is never used
# ---------------------------------------------------------------------------


_FULL_COMPACTION = (
    '{"directives": ["use the subregion field filter, not country", '
    '"currency prefix is EUR"], "summary": "- reviewed the Q3 dashboard"}'
)
# Cut inside the directives array: json-repair closes it into a CLEAN parse
# holding the fragment "currency" and no summary.
_CUT_COMPACTION = _FULL_COMPACTION[: _FULL_COMPACTION.index("currency") + len("currency")]


class _StopReasonStub:
    """Scripted ``(content, stop_reason)`` answers, the last one repeated."""

    provider_name = "openai"
    structured_output_format = OpenAIProvider.structured_output_format

    def __init__(self, *answers: tuple[str, str]) -> None:
        self._answers = answers
        self.calls: list[dict[str, Any]] = []

    async def chat(self, **kwargs: Any) -> ChatResponse:
        self.calls.append(kwargs)
        content, stop_reason = self._answers[min(len(self.calls), len(self._answers)) - 1]
        return ChatResponse(content=content, model="stub-model", stop_reason=stop_reason)


def test_compact_messages_retries_a_cut_answer_with_a_doubled_budget() -> None:
    """A cut answer is retried once, as the same request with twice the
    budget, and the complete retry is the compaction."""
    llm = _StopReasonStub((_CUT_COMPACTION, "max_tokens"), (_FULL_COMPACTION, "end_turn"))
    messages = [ChatMessage(role="user", content="hi")]

    directives, summary = asyncio.run(cm._compact_messages(llm, messages))  # type: ignore[arg-type]

    assert len(llm.calls) == 2
    first, retry = llm.calls
    assert first["max_tokens"] == cm._COMPACTOR_MAX_TOKENS
    assert retry["max_tokens"] == 2 * cm._COMPACTOR_MAX_TOKENS
    assert retry["messages"] == first["messages"]
    assert directives.splitlines() == [
        "- use the subregion field filter, not country",
        "- currency prefix is EUR",
    ]
    assert summary == "- reviewed the Q3 dashboard"


def test_compact_messages_caps_the_retry_budget_at_the_output_ceiling() -> None:
    """Twice the budget stops at the model's output ceiling: above it the
    retry itself would be an HTTP 400."""
    llm = _StopReasonStub((_CUT_COMPACTION, "max_tokens"), (_FULL_COMPACTION, "end_turn"))
    llm.max_output_tokens_overrides = {"small-model": 3000}  # type: ignore[attr-defined]
    messages = [ChatMessage(role="user", content="hi")]

    asyncio.run(cm._compact_messages(llm, messages, model="small-model"))  # type: ignore[arg-type]

    assert [call["max_tokens"] for call in llm.calls] == [cm._COMPACTOR_MAX_TOKENS, 3000]


def test_compact_messages_raises_when_the_retry_is_cut_too() -> None:
    """Still cut after the retry: no compaction is returned at all, so the
    caller keeps the previous one instead of a fragment."""
    llm = _StopReasonStub((_CUT_COMPACTION, "max_tokens"))
    messages = [ChatMessage(role="user", content="hi")]

    with pytest.raises(cm.CompactionTruncatedError):
        asyncio.run(
            cm._compact_messages(
                llm,  # type: ignore[arg-type]
                messages,
                prior_directives="- prefix currency with EUR",
            )
        )
    assert len(llm.calls) == 2


def test_compact_messages_falls_back_on_a_prose_retry_after_a_cut() -> None:
    """A cut first answer is dropped even when its retry is prose: the prose
    fallback runs on the retry, so the prior directives survive and the
    fragment never becomes a directive."""
    llm = _StopReasonStub((_CUT_COMPACTION, "max_tokens"), (_PROSE_NO_JSON, "end_turn"))
    messages = [ChatMessage(role="user", content="hi")]

    directives, summary = asyncio.run(
        cm._compact_messages(
            llm,  # type: ignore[arg-type]
            messages,
            prior_directives="- prefix currency with EUR",
        )
    )

    assert len(llm.calls) == 2
    assert directives.splitlines() == ["- prefix currency with EUR"]
    assert "EMEA dashboard" in summary


def test_compact_messages_never_uses_a_cut_json_only_retry() -> None:
    """The JSON-only retry of a prose answer keeps its budget and is held to
    the same rule: cut, it is ignored and the prose fallback runs on the
    first answer."""
    llm = _StopReasonStub((_PROSE_NO_JSON, "end_turn"), (_CUT_COMPACTION, "max_tokens"))
    messages = [ChatMessage(role="user", content="hi")]

    directives, summary = asyncio.run(
        cm._compact_messages(
            llm,  # type: ignore[arg-type]
            messages,
            prior_directives="- prefix currency with EUR",
        )
    )

    assert len(llm.calls) == 2
    assert llm.calls[1]["max_tokens"] == cm._COMPACTOR_MAX_TOKENS
    assert directives.splitlines() == ["- prefix currency with EUR"]
    assert "EMEA dashboard" in summary
