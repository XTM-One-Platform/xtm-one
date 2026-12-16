# SPDX-License-Identifier: Apache-2.0

"""#5261: the typed software rows become Software entities (``s5261soft01``), planned without I/O."""

import importlib.util
import pathlib

_REVISION = (
    pathlib.Path(__file__).resolve().parents[1]
    / "alembic"
    / "versions"
    / "s5261soft01_software_rows_to_software_entities.py"
)
_CPE_TOMCAT = "cpe:2.3:a:apache:tomcat:*:*:*:*:*:*:*:*"
_CPE_TEAMS = "cpe:2.3:a:microsoft:teams:*:*:*:*:*:*:*:*"


def _migration():
    spec = importlib.util.spec_from_file_location("s5261soft01", _REVISION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _store():
    return [
        {"id": "s1", "vendor_key": "apache", "product_key": "tomcat", "cpe": "", "cpe_override": ""},
        {"id": "s2", "vendor_key": "microsoft", "product_key": "teams", "cpe": _CPE_TEAMS, "cpe_override": ""},
    ]


def test_a_row_held_by_a_synced_software_gives_its_cpe_only_when_the_software_has_none():
    plans = _migration().plan_rows(
        [
            {"product": "Tomcat", "vendor": "Apache", "cpe": _CPE_TOMCAT},
            {"product": "Teams", "vendor": "Microsoft", "cpe": "cpe:2.3:a:other:teams:*:*:*:*:*:*:*:*"},
        ],
        _store(),
    )
    assert [p["action"] for p in plans] == ["cpe", "held"]
    assert plans[0] == {"action": "cpe", "row": plans[0]["row"], "software_id": "s1", "cpe": _CPE_TOMCAT}
    assert plans[1]["software_id"] == "s2"


def test_a_vendorless_row_matches_the_one_software_of_its_product():
    plans = _migration().plan_rows([{"product": "teams"}], _store())
    assert plans[0]["action"] == "held" and plans[0]["software_id"] == "s2"


def test_a_row_no_software_holds_becomes_a_hand_software_with_its_version_and_source():
    plans = _migration().plan_rows(
        [{"product": "Nginx", "vendor": "F5", "version": "1.25", "cpe": "not a cpe", "source": "csv"}], _store()
    )
    soft = plans[0]["software"]
    assert plans[0]["action"] == "create"
    assert (soft["vendor"], soft["product"], soft["name"]) == ("F5", "Nginx", "F5 Nginx")
    assert (soft["version"], soft["source"], soft["cpe_override"], soft["bad_cpe"]) == ("1.25", "csv", "", True)


def test_a_typed_cpe_is_kept_as_the_override_of_the_created_software_and_an_empty_source_reads_manual():
    plans = _migration().plan_rows([{"product": "Redis", "cpe": "cpe:2.3:a:redis:redis:*:*:*:*:*:*:*:*"}], [])
    soft = plans[0]["software"]
    assert soft["cpe_override"] == "cpe:2.3:a:redis:redis:*:*:*:*:*:*:*:*"
    assert soft["source"] == "manual"


def test_two_rows_of_one_new_software_create_it_once_and_a_row_with_no_product_is_skipped():
    plans = _migration().plan_rows(
        [{"product": "Nginx", "vendor": "F5"}, {"product": "nginx", "vendor": "f5"}, {"product": ""}], []
    )
    assert [p["action"] for p in plans] == ["create", "held", "skipped"]
    assert plans[1]["software_id"] == plans[0]["software_id"]


def test_the_name_drops_a_vendor_the_product_already_starts_with_and_a_company_form():
    migration = _migration()
    assert migration.display("Microsoft Corp", "Microsoft Teams") == "Microsoft Teams"
    assert migration.display("Google LLC", "Chrome") == "Google Chrome"
    assert migration.display("", "curl") == "curl"
