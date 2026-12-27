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

"""Autonomous evaluation framing — single source of truth.

Holds the autonomous-mode directive, non-interactive fallback prompts, and the
deterministic confirmation-seeking detector used by evaluation execution.

Shared by ``agent_chat.run_agent_chat`` (full_loop path) and ``evaluation_engine``
(llm_only path, fallback wording, anomaly detection) so the two execution paths
cannot diverge.

The directive is emitted **only** on evaluation paths, gated by the caller's
``evaluation_mode`` flag, so no chat or assignment system prompt grows.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping

from app.services.evaluation.constants import BARE_MODEL_EXECUTION_MODE, IMPORTED_ANSWERS_EXECUTION_MODE
from app.services.failure_causes import (
    FailureCause,
    FailureClassification,
    classify_run_failure,
)
from app.services.run_ledger import CHAIN_KEY

# --- Autonomous-mode directive ---------------------------------------------

AUTONOMOUS_EVAL_DIRECTIVE = (
    "You are running in autonomous evaluation mode: no human is available to "
    "answer questions, so produce your final deliverable directly and never "
    "ask for confirmation or offer options to choose from."
)

# --- Non-interactive fallback prompts --------------------------------------

FILE_ONLY_FALLBACK_PROMPT = "Produce your final deliverable for the attached files. Do not ask questions."

NO_INPUT_FALLBACK_PROMPT = (
    "Execute your standing instructions and produce your final deliverable. Do not ask questions."
)

# --- Anomaly-detection message --------------------------------------------

ANOMALY_REASONING = "Execution anomaly: agent asked for input in a non-interactive run."

# --- Anomaly subtype classification --------------------------------
# Persisted on EvaluationResult.execution_anomaly_kind. Infra noise is skipped by
# the judge and excluded from every run-level aggregate and from reuse. A real
# behavioural failure is judged and counted, but still never reused
# (fingerprint.py::is_result_reusable).
ANOMALY_KIND_TRANSIENT_ERROR = "transient_error"
ANOMALY_KIND_CONFIRMATION_SEEKING = "confirmation_seeking"
# The platform could not run the agent: excluded from every run-level aggregate
# like a transient error, and disclosed as left out of Overall Quality.
ANOMALY_KIND_PLATFORM_ERROR = "platform_error"


def build_autonomous_system_suffix() -> str:
    """Return the autonomous directive block to append to an eval system prompt.

    Callers append this to ``system_parts`` / ``system_message`` **only** when
    ``evaluation_mode`` is truthy. Never emitted in normal chat/assignment.
    """
    return AUTONOMOUS_EVAL_DIRECTIVE


def fallback_input_prompt(has_files: bool) -> str:
    """Return the non-interactive fallback instruction for an empty author prompt.

    ``FILE_ONLY_FALLBACK_PROMPT`` when the entry has file attachments, otherwise
    ``NO_INPUT_FALLBACK_PROMPT``. Only used by the evaluation engine when the
    author-written ``input_prompt`` is empty (author prompt always wins).
    """
    return FILE_ONLY_FALLBACK_PROMPT if has_files else NO_INPUT_FALLBACK_PROMPT


# Enumerated-option markers, e.g. "A)", "B.", "(a)", "1)", "option A", "option 2".
_OPTION_ENUM_RE = re.compile(
    r"(?:^|\n|\s)(?:\(?[A-Da-d]\)|[A-Da-d][.)]|option\s+[A-Da-d0-9]|\(?[1-9]\)|[1-9][.)])",
    re.IGNORECASE,
)

# The characters that end a question in the languages the platform writes.
_QUESTION_MARKS = ("?", "\uff1f", "\u061f")

# What may close the output after its last word: whitespace and markdown wrappers.
_TRAILING_WRAPPERS = "*_`>)\"' \t\r\n"


def _question_before_options(text: str) -> bool:
    """Whether *text* closes on a list of options whose introduction is a question.

    ``Which format?`` followed by ``A) JSON`` and ``B) YAML``: read from the
    shape of the output, so in any language.
    """
    lines = [line for line in text.splitlines() if line.strip()]
    options = 0
    while lines and _OPTION_ENUM_RE.match(lines[-1]):
        lines.pop()
        options += 1
    return options > 1 and bool(lines) and lines[-1].rstrip(_TRAILING_WRAPPERS).endswith(_QUESTION_MARKS)


def detect_confirmation_seeking(text: str | None) -> bool:
    """Deterministic, no-LLM heuristic: is the FINAL output a confirmation/option request?

    Conservative (a false positive would skip the judge): returns True only when
    the trimmed trailing output either
      (a) ends with a question mark, OR
      (b) ends with a list of options introduced by a question.
    Returns False for empty/whitespace input. Pure — same input, same output.
    """
    if not text:
        return False

    if text.rstrip(_TRAILING_WRAPPERS).endswith(_QUESTION_MARKS):
        return True
    return _question_before_options(text)


# --- Transient execution-error anomaly --------------------------------------
#
# A transient provider failure (overload 529, rate limit 429, gateway 5xx) that
# outlives the agentic loop's retries surfaces as the agent's OUTPUT, e.g.
#   "Error: Error code: 529 - {...'overloaded_error'...}".
# The judge would score it 0 and drag the run aggregate, so it is flagged
# as an execution anomaly: judge skipped, excluded from aggregates.

# Transient HTTP statuses (aligned with ``is_retryable_openai`` vocabulary plus
# Anthropic 529 overload). 4xx other than 429 are NOT transient.
TRANSIENT_EXECUTION_STATUS = frozenset({429, 500, 502, 503, 504, 529})

# Transient signal keywords (matched only once error framing is present).
_TRANSIENT_EXECUTION_KEYWORDS = (
    "overloaded",
    "rate limit",
    "rate_limit",
    "too many requests",
    "timeout",
    "timed out",
    "service unavailable",
    "bad gateway",
    "gateway timeout",
    "connection error",
    "temporarily unavailable",
)

_ERROR_CODE_RE = re.compile(r"error code:\s*(\d{3})(?!\d)", re.IGNORECASE)

# Execution modes whose output is authored by the LLM/agentic loop, a bare model's
# and an imported answer included. Deterministic
# ``skip_llm`` outputs are never flagged.
_EXEC_ANOMALY_MODES = frozenset(
    {"full_loop", "llm_only", "llm_only_fallback", BARE_MODEL_EXECUTION_MODE, IMPORTED_ANSWERS_EXECUTION_MODE}
)

EXECUTION_ERROR_REASONING = (
    "Execution anomaly: the agent run failed with a transient LLM provider error "
    "(overload, rate limit, or gateway) after retries; excluded from aggregate scores."
)

PLATFORM_ERROR_REASONING = "Execution anomaly: the platform could not run the agent; excluded from aggregate scores."

# --- An entry whose agent run raised --------------------------------
# One rule for Judge Quality, Overall Quality and Overall Performance, by whose fault the
# run raised, read from the failure-cause classifier:
#
# - the provider's weather: a transient error, out of every headline (FR-075);
# - the request or the run's budget, which the agent's configuration shapes (its model,
#   its prompt, its tools, its iteration budget), an answer still cut at the model's whole
#   output room included: the agent failed the entry, 0 in every headline that measures
#   the answer;
# - anything else, ours or unknown (configuration, licence, quota, a bug): left out of
#   every headline, with its reason. Scoring our failure as the agent's 0 would rank
#   agents by our incidents.
_TRANSIENT_CAUSES = frozenset(
    {
        FailureCause.PROVIDER_RATE_LIMITED,
        FailureCause.PROVIDER_OVERLOADED,
        FailureCause.PROVIDER_TIMEOUT,
        FailureCause.PROVIDER_CONNECTION_FAILED,
        FailureCause.ALL_PROVIDERS_FAILED,
    }
)
_AGENT_CAUSES = frozenset(
    {
        FailureCause.CONTEXT_OVERFLOW,
        FailureCause.REQUEST_TOO_LARGE,
        FailureCause.MODEL_REJECTED_REQUEST,
        FailureCause.MODEL_DECLINED,
        FailureCause.ANSWER_CUT,
        FailureCause.RUN_BUDGET_EXHAUSTED,
    }
)


def classify_raised_entry(exc: BaseException) -> tuple[str | None, FailureClassification]:
    """Whose fault an entry's raised agent run is, and the cause it was read from.

    Returns ``(anomaly_kind, classification)``: ``ANOMALY_KIND_TRANSIENT_ERROR`` or
    ``ANOMALY_KIND_PLATFORM_ERROR`` for an entry left out of every headline, ``None`` for
    one the agent failed, scored 0.
    """
    classification = classify_run_failure(exc)
    if classification.cause in _TRANSIENT_CAUSES:
        return ANOMALY_KIND_TRANSIENT_ERROR, classification
    if classification.cause in _AGENT_CAUSES:
        return None, classification
    return ANOMALY_KIND_PLATFORM_ERROR, classification


# --- An entry whose answer came while the platform refused model calls --------
# A run can deliver an answer although some of its model calls failed: the code
# that made them caught the error and went on (a tool's pipeline keeps what its
# other calls produced). When the platform's own setup refused those calls - the
# provider rejected its credentials or their spending limit, or its quota or
# licence stopped them - the answer measures that refusal, not the model: the entry
# is a platform error, out of every headline. Its answer is still judged and scored,
# for information only (``REFUSED_CALLS_KEY``). Only causes read off the exception's
# structure count (``run_ledger.LedgerCall.failure_cause``), never a guess from a
# message, and never a failure the model's own request shaped.
_REFUSED_CALL_CAUSES = frozenset(
    {
        FailureCause.PROVIDER_AUTH_REJECTED,
        FailureCause.PLATFORM_QUOTA_EXCEEDED,
        FailureCause.QUOTA_BACKEND_UNAVAILABLE,
        FailureCause.AI_DISABLED,
        FailureCause.LICENSE_REQUIRED,
    }
)

#: The ``execution_details`` key of an entry whose answer came while the platform
#: refused some of its chain's model calls: ``{"causes": {cause: count},
#: "model_calls": n}``. Its answer is scored for information only; a rescore keeps
#: that treatment.
REFUSED_CALLS_KEY = "refused_model_calls"


def refused_model_calls(chain: object) -> dict | None:
    """The model calls of an entry's chain the platform's setup refused, or ``None``.

    *chain* is the entry's chain ledger (``run_ledger.ChainLedger``). Returns the
    ``REFUSED_CALLS_KEY`` record: per cause, how many calls it refused, and how many
    model calls the chain made in all.
    """
    calls = chain.get("calls") if isinstance(chain, Mapping) else None
    if not isinstance(calls, list):
        return None
    model_calls = [c for c in calls if isinstance(c, Mapping) and c.get("kind") == "model"]
    causes = Counter(str(c["failure_cause"]) for c in model_calls if c.get("failure_cause") in _REFUSED_CALL_CAUSES)
    if not causes:
        return None
    return {"causes": dict(causes.most_common()), "model_calls": len(model_calls)}


def refused_main_cause(refused: object) -> str | None:
    """The cause that refused the most calls in a ``REFUSED_CALLS_KEY`` record."""
    causes = refused.get("causes") if isinstance(refused, Mapping) else None
    if not isinstance(causes, Mapping) or not causes:
        return None
    return str(max(causes, key=lambda cause: causes[cause]))


def scored_for_info(execution_details: object) -> bool:
    """Whether a stored result is an answer scored for information only."""
    return isinstance(execution_details, Mapping) and isinstance(execution_details.get(REFUSED_CALLS_KEY), Mapping)


def stored_refused_calls(execution_details: object, anomaly_kind: str | None) -> dict | None:
    """The ``REFUSED_CALLS_KEY`` record a stored answer's chain calls for and its row
    lacks, or ``None``.

    The fresh pass classifies an answer as it stores it; an answer stored before its
    scoring (a callback's, whose first turn parked the entry) is classified when it is
    scored, on the chain its execution record kept. As in the fresh pass, a transient
    error keeps its own treatment, and only an answer the output's text left unflagged
    or flagged as confirmation-seeking becomes a platform error.
    """
    if anomaly_kind not in (None, ANOMALY_KIND_CONFIRMATION_SEEKING):
        return None
    if not isinstance(execution_details, Mapping) or scored_for_info(execution_details):
        return None
    return refused_model_calls(execution_details.get(CHAIN_KEY))


def detect_execution_error(text: str | None) -> bool:
    """Deterministic, no-LLM heuristic: is the FINAL output a transient failure?

    Conservative (a false positive would skip the judge and hide a real 0):
    returns True only when the trimmed output BOTH
      (a) has error framing — starts with ``Error:`` OR contains ``Error code:`` — AND
      (b) carries a transient signal — a transient HTTP status in an ``Error code:``
          marker, OR one of the transient keywords.
    Genuine deliverables that merely mention "overloaded"/"error" mid-text, and
    non-transient failures (``Context overflow:``, HTTP 400) return False so they
    are still judged. Returns False for empty/whitespace/None. Pure.
    """
    if not text:
        return False

    stripped = text.strip()
    if not stripped:
        return False

    lowered = stripped.lower()
    # Require the output to *start* with an error marker (the platform surfaces a
    # residual execution failure as the whole output). Merely mentioning "error
    # code:" mid-text — e.g. documentation about HTTP errors — is not framing.
    has_error_framing = lowered.startswith("error:") or lowered.startswith("error code:")
    if not has_error_framing:
        return False

    match = _ERROR_CODE_RE.search(lowered)
    if match and int(match.group(1)) in TRANSIENT_EXECUTION_STATUS:
        return True

    return any(keyword in lowered for keyword in _TRANSIENT_EXECUTION_KEYWORDS)


def classify_execution_anomaly(agent_output: str | None, exec_mode: str | None) -> tuple[str | None, str | None]:
    """Shared anomaly classifier for the evaluation scoring paths.

    Returns ``(subtype, reason)``, both ``None`` when the output is not an
    anomaly. No separate boolean, so the two cannot drift: callers write
    ``subtype is not None``.

    Gated on an LLM-authored ``exec_mode`` so deterministic ``skip_llm`` outputs
    are never flagged. An output that is both a transient error and
    confirmation-seeking gets the transient-error subtype, the more actionable one.
    The fresh-scoring, reuse-candidacy and rescore paths all call it, so the
    persisted ``execution_anomaly_kind``, which decides run-level scoring
    treatment, is derived in one place.
    """
    if exec_mode not in _EXEC_ANOMALY_MODES:
        return None, None
    if detect_execution_error(agent_output):
        return ANOMALY_KIND_TRANSIENT_ERROR, EXECUTION_ERROR_REASONING
    if detect_confirmation_seeking(agent_output):
        return ANOMALY_KIND_CONFIRMATION_SEEKING, ANOMALY_REASONING
    return None, None
