# SPDX-License-Identifier: Apache-2.0

"""The data context of post-quantum prioritization (#3879): label to lifetime, matching, suggestions."""

from app.services.ctem.scoping import data_context as dc

SECRET = dc.DataLabel(id="s-hc", name="Highly Confidential", kind="sensitivity", priority=4)
GENERAL = dc.DataLabel(id="s-gen", name="General", kind="sensitivity", priority=1)
PUBLIC = dc.DataLabel(id="s-pub", name="Public", kind="sensitivity", priority=0)
KEEP_25 = dc.DataLabel(id="r-25", name="Keep 25 years", kind="retention", retention_years=25)
KEEP_2 = dc.DataLabel(id="r-2", name="Keep 2 years", kind="retention", retention_years=2)
NO_DURATION = dc.DataLabel(id="r-x", name="Record", kind="retention", retention_years=None)
LABELS = {lab.id: lab for lab in (SECRET, GENERAL, PUBLIC, KEEP_25, KEEP_2, NO_DURATION)}


def _assets() -> list[dc.InventoryAsset]:
    return [
        dc.InventoryAsset(
            id="a-hr",
            name="hr-db01",
            group_ids=("g-hr",),
            identifiers={"fqdn": ["hr-db01.corp.example"]},
        ),
        dc.InventoryAsset(
            id="a-web",
            name="web-cache",
            group_ids=("g-web",),
            identifiers={"cloud_resource_id": ["/subscriptions/1/resourceGroups/rg/providers/x/web-cache"]},
        ),
    ]


def _read() -> dc.DataContextRead:
    return dc.DataContextRead(
        provider="purview",
        stores=[
            dc.DataStore(
                id="st-hr",
                name="payroll",
                qualified_name="mssql://hr-db01.corp.example/payroll",
                label_ids=("s-hc", "r-25"),
            ),
            dc.DataStore(
                id="st-web",
                name="cache",
                qualified_name="/subscriptions/1/resourceGroups/rg/providers/x/web-cache/",
                label_ids=("s-gen", "r-2"),
            ),
            dc.DataStore(
                id="st-lost", name="old-share", qualified_name="smb://nas-unknown.corp.example/old", label_ids=("s-hc",)
            ),
        ],
        labels=LABELS,
    )


def test_rank_reads_the_label_name():
    assert dc.sensitivity_rank(SECRET) == 4
    assert dc.sensitivity_rank(GENERAL) == 1
    assert dc.sensitivity_rank(PUBLIC) == 0
    assert dc.sensitivity_rank(dc.DataLabel(id="x", name="Confidential \\ Finance", kind="sensitivity")) == 3
    assert dc.sensitivity_rank(dc.DataLabel(id="y", name="Blue", kind="sensitivity")) == -1


def test_longest_retention_wins_over_the_default():
    years, source = dc.store_lifetime([SECRET, KEEP_2, KEEP_25], dc.lifetime_defaults())
    assert (years, source) == (25, "retention")


def test_label_without_duration_falls_back_to_the_sensitivity_default():
    years, source = dc.store_lifetime([SECRET, NO_DURATION], dc.lifetime_defaults())
    assert (years, source) == (dc.DEFAULT_LIFETIME_BY_RANK[4], "default")


def test_no_lifetime_is_invented():
    assert dc.store_lifetime([PUBLIC], dc.lifetime_defaults()) == (None, "")
    assert dc.store_lifetime([], dc.lifetime_defaults()) == (None, "")
    assert dc.store_lifetime([dc.DataLabel(id="b", name="Blue", kind="sensitivity")], dc.lifetime_defaults()) == (
        None,
        "",
    )


def test_defaults_are_configurable_by_rank_name():
    table = dc.lifetime_defaults({"highly_confidential": 40, "public": 1, "nonsense": 9, "secret": "x"})
    assert table[4] == 40 and table[0] == 1 and table[5] == dc.DEFAULT_LIFETIME_BY_RANK[5]
    assert dc.lifetime_defaults({"secret": 500})[5] == dc.MAX_YEARS


def test_store_identifiers_read_host_fqdn_and_resource_id():
    ids = dc.store_identifiers(dc.DataStore(id="1", name="payroll", qualified_name="mssql://HR-DB01.corp.example/p"))
    assert ids["fqdn"] == {"hr-db01.corp.example"} and "hr-db01" in ids["hostname"]
    res = dc.store_identifiers(dc.DataStore(id="2", name="c", qualified_name="/subscriptions/1/rg/x/"))
    assert "cloud_resource_id" in res and "fqdn" not in res
    ip = dc.store_identifiers(dc.DataStore(id="3", name="", qualified_name="mssql://10.0.0.4/db"))
    assert "fqdn" not in ip and "hostname" not in ip


def test_matching_maps_on_the_strongest_identifier_and_lists_the_rest():
    result = dc.match_stores(_read().stores, _assets())
    assert result.mapped["st-hr"] == (["a-hr"], "fqdn")
    assert result.mapped["st-web"] == (["a-web"], "cloud_resource_id")
    assert [s.id for s in result.unmatched] == ["st-lost"]


def test_two_groups_get_different_lifetimes_with_evidence():
    out = dc.suggest_for_groups(_read(), _assets())
    hr, web = out["groups"]["g-hr"], out["groups"]["g-web"]
    assert hr["sensitivity_lifetime_years"] == 25 and hr["lifetime_source"] == "retention"
    assert hr["classification"] == "Highly Confidential"
    assert hr["decryption_horizon_years"] == dc.DEFAULT_DECRYPTION_HORIZON_YEARS
    assert web["sensitivity_lifetime_years"] == 2 and web["classification"] == "General"
    assert hr["evidence"][0]["store"] == "payroll" and hr["evidence"][0]["matched_on"] == "fqdn"
    assert {lab["name"] for lab in hr["evidence"][0]["labels"]} == {"Highly Confidential", "Keep 25 years"}
    assert out["not_mapped"] == [
        {
            "store": "old-share",
            "store_id": "st-lost",
            "qualified_name": "smb://nas-unknown.corp.example/old",
            "labels": ["Highly Confidential"],
        }
    ]


def test_group_filter_and_unlabelled_group():
    read = dc.DataContextRead(
        provider="purview",
        stores=[dc.DataStore(id="s", name="x", qualified_name="mssql://hr-db01.corp.example/x")],
        labels=LABELS,
    )
    out = dc.suggest_for_groups(read, _assets(), group_ids=["g-hr"])
    assert list(out["groups"]) == ["g-hr"]
    assert out["groups"]["g-hr"]["sensitivity_lifetime_years"] is None
    assert out["groups"]["g-hr"]["decryption_horizon_years"] is None
    assert dc.suggest_for_groups(read, _assets(), group_ids=["g-web"])["groups"] == {}


def test_empty_read_changes_nothing():
    out = dc.suggest_for_groups(dc.DataContextRead(provider="purview"), _assets())
    assert out == {"provider": "purview", "groups": {}, "not_mapped": []}
