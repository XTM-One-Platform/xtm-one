"""The built-in KQL Query Writing skill carries the guidance that avoids the common hunting failures (#5351)."""

from app.agents.seed import _resolve_seed_content


def _content() -> str:
    return _resolve_seed_content("skill_content", "cti-kql-writing")


def test_reserved_names_are_bracketed():
    text = _content()
    assert "['first']" in text
    assert "['last']" in text
    assert "reserved word" in text


def test_unfamiliar_columns_are_checked_once_per_table():
    text = _content()
    assert "| getschema" in text
    assert "| take 1" in text
    assert "once per table per run" in text


def test_a_missing_table_in_defender_wording_is_untested_and_never_retried():
    text = _content()
    assert '"Failed to resolve table") marks the query "untested" once: never retry it' in text
    assert "could not be resolved" in text
    assert "untested (table absent)" in text


def test_throttling_runs_the_rest_one_at_a_time():
    text = _content()
    assert "HTTP 429" in text
    assert "one at a time" in text


def test_datetime_and_parser_errors_are_covered():
    text = _content()
    assert "format_datetime" in text
    assert "bin(Timestamp, 1h)" in text
    assert "Query operator expected" in text
    assert "comment line between two pipes" not in text
