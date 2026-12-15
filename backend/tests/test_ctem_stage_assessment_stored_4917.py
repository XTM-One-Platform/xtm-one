"""#4917: a delegated stage assessment is known stored by a re-read, never by the analyst's text.

The stage analysts only see a read tool, so they inferred nothing stored their
answer and wrote a "not stored" caveat into the stored record; the posture
Event refresh read the stored assessments in the same round as its delegations
and reported fresh assessments as not saved.
"""

from app.agents.builtin_agents import (_CTEM_BOARD_REPORT_PROMPT,
                                       _CTEM_POSTURE_EVENT_PROMPT, _STAGE_DEFS,
                                       _stage_persona, _stage_prompt)


def test_every_stage_analyst_is_told_its_json_is_the_stored_assessment():
    for d in _STAGE_DEFS:
        for text in (_stage_persona(d), _stage_prompt(d)):
            assert "The JSON you return IS the stored assessment of this stage" in text, d["key"]
            assert "no write tool exists or is needed" in text, d["key"]
            assert "caveats[] holds only caveats about the data, never about saving" in text, d["key"]


def test_event_refresh_reads_before_delegating_and_rereads_after_collecting():
    text = _CTEM_POSTURE_EVENT_PROMPT
    read_before = text.index("(a) read its stored assessment")
    delegate = text.index("(b) delegate a fresh assessment")
    collect = text.index("(c) collect every task result")
    reread = text.index("(d) only then read")
    assert read_before < delegate < collect < reread
    assert "history=1" in text[read_before:delegate]


def test_event_refresh_judges_saved_by_generated_at_never_by_the_analyst_text():
    text = _CTEM_POSTURE_EVENT_PROMPT
    assert "generated_at newer than the read before delegating" in text
    assert "an analyst's own statement about saving is never evidence" in text
    # The debounce is recorded only for a stage the re-read shows saved.
    assert "Record each stage the re-read shows saved" in text
    assert "not saved" in text


def test_board_report_rereads_a_delegated_stage_before_reporting_it():
    text = _CTEM_BOARD_REPORT_PROMPT
    delegate = text.index("delegate a stage to its analyst")
    collect = text.index("collect the task result")
    reread = text.index("read get_ctem_stage_assessment again")
    assert delegate < collect < reread
    assert "an analyst's own statement about saving is never evidence" in text
