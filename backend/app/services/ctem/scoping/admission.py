# SPDX-License-Identifier: Apache-2.0

"""The codes of the admission holds."""

from __future__ import annotations

#: #4840: the watchlist reasons an open case that already covers the fix overrides: admission thresholds
#: decide whether a fix deserves a case, not whether a CVE belongs to a case that is already open.
ADMISSION_HOLD_CODES: frozenset[str] = frozenset({"score_missing", "score_below_policy", "dev_dependency"})


#: #4840: the ``reason_code`` of a held signal that joined the open case covering its fix.
JOINED_OPEN_CASE_CODE = "joined_open_case"


#: #5618: the ``reason_code`` of a passive sighting with no new fact on the key of a resolved case.
RESOLVED_NO_NEW_FACT_CODE = "resolved_no_new_fact"


#: #5902: the ``reason_code`` of a signal with no new fact on a key settled below the relevance bar.
SETTLED_NOT_RELEVANT_CODE = "settled_not_relevant"


#: #6685: held on devices a case closed as not relevant already covered, its score not settled.
NOT_RELEVANT_SAME_DEVICES_CODE = "not_relevant_same_devices"


#: #6685: several CVEs, some held on a settled score and the others on the devices already covered.
NOT_RELEVANT_SEVERAL_CODE = "not_relevant_several_cases"


#: #5961: the ``reason_code`` of a member's signal with no new fact on a key a person closed by decision.
DECIDED_NO_NEW_FACT_CODE = "decided_no_new_fact"


#: #6703: the same for a flaw or its fix, held on the devices the closed case covered.
DECIDED_SAME_DEVICES_CODE = "decided_same_devices"


#: #7440: the ``reason_code`` of a silent computer nobody saw active since its case was closed.
SAME_SILENCE_CODE = "same_silence"
