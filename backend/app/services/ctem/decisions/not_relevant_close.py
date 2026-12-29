# SPDX-License-Identifier: Apache-2.0

"""CTEM Cases: what holds an agent's ``not_relevant`` close, and which person's decision lifts it (#6415, #6646).

Two things hold it, whatever the autonomy level:

- the newest scoping verdict, ``proven affected`` or not settled below the bar
  (``ctem_cases.not_relevant_close_refusal``);
- a check that proved the exposure, until a later conclusive pass (``ctem_case_check_evidence.open_exposure``),
  scoped or not. A failed detection or behaviour test says a control missed: it holds nothing.

Only a person's decision that chose this close lifts it (``close_answers.not_relevant_answer``), and only when
it was given on the facts that hold the close: an answer older than the first statement of the current verdict (the
same words, score and bar; restating them later changes nothing) or than the first check that proved the exposure
was given on other facts.

Reads only: ``ctem_cases_store.update_case`` writes. A person's own close is never held. The case sweep's own
not-relevant close asks the same :func:`~app.services.ctem.cases.not_relevant_hold.holds_of` and says what its inventory read answers
(``ctem_case_unaffected_close.unanswered``, #6661).
"""

from __future__ import annotations
