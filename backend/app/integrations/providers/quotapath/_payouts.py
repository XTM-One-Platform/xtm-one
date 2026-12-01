"""What QuotaPath's unresolved-payout list means, row by row.

``GET /payout/unresolved/`` answers ``ExternalUnresolved`` rows (OpenAPI document
at https://api.quotapath.com/docs/): ``value`` is the amount already paid out,
``owed`` the amount left unresolved (nullable) and ``kind`` one of
``unresolved`` or ``partially_resolved``. The list is not clean in practice: it
carries rows paid in full or over-paid (``owed`` zero or negative), rows whose
``owed`` QuotaPath did not compute and rows of another kind. Taken as they come
they read as accrual, so every reader of the list (export, totals, the
``payout_unresolved`` event) keeps only what is still owed and names the paid
and earned parts, so that owed = earned - paid holds on every row kept.
"""

from __future__ import annotations

from typing import Any

#: The kinds ``ExternalUnresolved`` documents as still owed.
UNRESOLVED_KINDS = frozenset({"unresolved", "partially_resolved"})

#: Why a row of the list was left out, as the readers report it.
LEFT_OUT_REASONS = {
    "other_kind": "kind is neither unresolved nor partially_resolved",
    "nothing_owed": "owed is zero or negative (paid in full or over-paid)",
    "owed_missing": "owed is empty (QuotaPath gave no amount left)",
}


def _amount(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def unresolved_payouts(rows: list[Any]) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """``(kept, left_out)``: the rows still owed, with ``paid`` and ``earned``, and the counts left out by reason.

    A kept row has ``owed`` > 0 and a kind that is unresolved, partially_resolved
    or absent; ``paid`` is its ``value`` and ``earned`` is paid + owed.
    """
    kept: list[dict[str, Any]] = []
    left_out = dict.fromkeys(LEFT_OUT_REASONS, 0)
    for row in rows:
        if not isinstance(row, dict):
            continue
        kind = str(row.get("kind") or "").strip().lower()
        if kind and kind not in UNRESOLVED_KINDS:
            left_out["other_kind"] += 1
            continue
        owed = _amount(row.get("owed"))
        if owed is None:
            left_out["owed_missing"] += 1
            continue
        if owed <= 0:
            left_out["nothing_owed"] += 1
            continue
        paid = _amount(row.get("value")) or 0.0
        kept.append({**row, "owed": owed, "paid": round(paid, 2), "earned": round(paid + owed, 2)})
    return kept, {reason: count for reason, count in left_out.items() if count}


def describe_left_out(left_out: dict[str, int]) -> str:
    """One sentence naming what was left out, or an empty string."""
    if not left_out:
        return ""
    parts = [f"{count} where {LEFT_OUT_REASONS[reason]}" for reason, count in left_out.items()]
    return f"Left out {sum(left_out.values())} row(s) of the unresolved list: " + "; ".join(parts) + "."
