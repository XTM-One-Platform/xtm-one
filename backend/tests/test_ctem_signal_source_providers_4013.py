"""#4013: a source several providers saw reads as its providers, by name, never as ``shodan+censys``."""

from __future__ import annotations

from sqlalchemy.dialects import postgresql

from app.models.ctem_signal import CtemSignal
from app.services import ctem_signals as signals


def _sql(condition: object) -> str:
    return str(condition.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))  # type: ignore[attr-defined]


def test_a_joined_source_reads_as_its_providers_in_order() -> None:
    assert signals.provider_keys("shodan+censys") == ["shodan", "censys"]
    assert signals.provider_keys(" Shodan + censys + shodan ") == ["shodan", "censys"]
    assert signals.provider_keys("opencti") == ["opencti"]
    assert signals.provider_keys("") == []
    assert signals.provider_keys(None) == []


def test_a_joined_source_is_named_by_each_product() -> None:
    assert signals.provider_name("shodan+censys") == "Shodan, Censys"
    assert signals.provider_name("censys+gti") == "Censys, Google Threat Intelligence"
    assert signals.provider_name("shodan") == "Shodan"
    assert signals.provider_name("red team notes") == "red team notes"


def test_the_list_and_detail_shapes_carry_the_providers() -> None:
    signal = CtemSignal(source_provider="shodan+censys", source_external_id=None, evidence={})
    shape = signals._source_shape(signal)
    assert shape["providers"] == ["shodan", "censys"]
    assert shape["name"] == "Shodan, Censys"
    assert shape["provider"] == "shodan+censys"


def test_a_filter_on_one_provider_keeps_the_sources_it_shares() -> None:
    sql = _sql(signals.provider_condition(["censys"]))
    assert "= 'censys'" in sql
    assert "LIKE 'censys+%%'" in sql or "LIKE 'censys+%'" in sql
    assert "'%%+censys'" in sql or "'%+censys'" in sql
    assert "'%%+censys+%%'" in sql or "'%+censys+%'" in sql


def test_a_joined_value_picked_before_the_fix_matches_itself_only() -> None:
    sql = _sql(signals.provider_condition(["shodan+censys"]))
    assert "= 'shodan+censys'" in sql
    assert "LIKE" not in sql


def test_a_filter_escapes_like_wildcards() -> None:
    condition = signals.provider_condition(["my_tool"])
    likes = [c.right.value for c in condition.clauses if c.operator.__name__ == "like_op"]
    assert likes == ["my\\_tool+%", "%+my\\_tool", "%+my\\_tool+%"]
