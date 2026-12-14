"""The redaction policy of every GitHub write tool (issue, comment, pull request, review).

Text an agent writes to GitHub keeps what the reader needs to act: IP addresses,
hostnames, ports, emails and every other technical value are written as given,
on private and public repositories alike. Only secrets are taken out before the
write (:data:`SECRET_TYPES`: private keys, JWTs, AWS key ids, API header values,
password and token assignments), through :func:`app.services.pii_redactor.redact_pii`.

A redaction is never silent: :func:`redact_fields` answers the line the tool adds
to its result, with the types and counts (``1 value redacted before writing
(AWS_KEY: 1)``), so the agent knows its read-back differs from what it sent.
"""

from __future__ import annotations

import logging

from app.services.pii_redactor import RedactionConfig, redact_pii

logger = logging.getLogger(__name__)

#: The entity types a GitHub write redacts: secrets only, never IP_ADDRESS.
SECRET_TYPES: frozenset[str] = frozenset({"PRIVATE_KEY", "JWT_TOKEN", "AWS_KEY", "API_KEY", "PASSWORD"})


def redact_fields(
    fields: dict[str, str], where: str, types: frozenset[str] = SECRET_TYPES
) -> tuple[dict[str, str], str]:
    """The *fields* (title, body, ...) with their secrets replaced, and the note for the tool result.

    An empty field is kept as given. The note is ``""`` when nothing was redacted,
    else ``N value(s) redacted before writing (TYPE: n, ...)``; *where* names the
    write in the server log line (never a value).
    """
    config = RedactionConfig(enabled_types=types)
    out: dict[str, str] = {}
    summary: dict[str, int] = {}
    for key, text in fields.items():
        if not text:
            out[key] = text
            continue
        result = redact_pii(text, config=config)
        out[key] = result.redacted_text
        for entity_type, count in result.summary.items():
            summary[entity_type] = summary.get(entity_type, 0) + count
    if not summary:
        return out, ""
    total = sum(summary.values())
    counts = ", ".join(f"{entity_type}: {summary[entity_type]}" for entity_type in sorted(summary))
    logger.warning("Secrets redacted before %s: %s", where, counts)
    noun = "value" if total == 1 else "values"
    return out, f"{total} {noun} redacted before writing ({counts})"


def with_note(answer: str, note: str) -> str:
    """*answer* with the redaction *note* on its own line, unchanged when there is none."""
    return f"{answer}\n{note}" if note else answer
