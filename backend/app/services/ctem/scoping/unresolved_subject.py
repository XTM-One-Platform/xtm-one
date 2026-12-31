# SPDX-License-Identifier: Apache-2.0

"""What a recording answers when the scope gate left its signal ``subject_unresolved`` (#7535).

The gate matches exact names and never reads one out of free text. An agent that wrote a sentence as the subject
learns here which evidence keys to fill; one that named assets the inventory lacks learns that, so it does not
record the same names again. Guidance only: no verdict follows from it.
"""

from __future__ import annotations

from typing import Any

from app.services.ctem.scoping import scope_gate

#: The reason code this guidance answers.
CODE = "subject_unresolved"
#: The names one answer lists, and the characters kept of each.
MAX_NAMES = 10
MAX_CHARS = 200

NAME_THE_ASSETS = (
    'The gate matched nothing to the subject "{subject}", and evidence names no asset. Record it again {again}, plus '
    "the exact names in evidence.assets or evidence.primary_assets: the same signal is then decided again. "
    "hostnames, urls, ips, software, products and cpe are matched too; a name written only in free text never is."
)
EXACT_ALREADY = (
    " If the subject is already one exact name, the inventory holds no asset under it: do not record it again."
)
ACCOUNT = " An account is matched by its full sign-in name (name@domain) as the subject, one finding per account."
SAME_NAMES = (
    " Do not record it again with the same names: it is decided again once the inventory holds them. For another "
    "exact name, record it again {again}."
)


def _quoted(names: list[str], more: int = 0) -> str:
    shown = ", ".join(f'"{name[:MAX_CHARS]}"' for name in names[:MAX_NAMES])
    rest = max(0, len(names) - MAX_NAMES) + more
    return f"{shown} and {rest} more" if rest else shown


def _named(evidence: dict[str, Any], *keys: str) -> list[str]:
    return list(dict.fromkeys(scope_gate._evidence_list(evidence, *keys)))


def next_step(decision: Any, *, subject: object, subject_kind: object, evidence: Any, again: str) -> str | None:
    """How the agent gets an unresolved signal decided again, ``None`` for any other verdict (pure).

    *evidence* is the one the gate decided on; *again* says what keeps the next recording on the same signal.
    An asset is called missing only when the decision says so: past the profile's cap the gate may not know.
    """
    if not isinstance(decision, dict) or decision.get("reason_code") != CODE:
        return None
    facts = evidence if isinstance(evidence, dict) else {}
    raw = decision.get("reconcile")
    reconcile: dict[str, Any] = raw if isinstance(raw, dict) else {}
    assets = _named(facts, *scope_gate.ASSET_EVIDENCE_KEYS)
    primary = _named(facts, "primary_assets")
    account = ACCOUNT if subject_kind == "identity" else ""
    if not assets and not primary:
        text = NAME_THE_ASSETS.format(subject=str(subject or "")[:MAX_CHARS], again=again)
        if subject_kind in scope_gate.HOST_SUBJECT_KINDS and not reconcile.get("assets_capped"):
            text += EXACT_ALREADY
        return text + account
    missing = [str(name) for name in reconcile.get("unmatched_assets") or []]
    parts: list[str] = []
    if missing:
        parts.append(f"Not in the inventory: {_quoted(missing, int(reconcile.get('unmatched_assets_more') or 0))}.")
    elif assets:
        parts.append(f"The gate matched no asset to {_quoted(assets)}.")
    if primary:
        parts.append(f"Not a primary asset of the organization: {_quoted(primary)}.")
    return " ".join(parts) + SAME_NAMES.format(again=again) + account
