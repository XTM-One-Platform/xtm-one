# SPDX-License-Identifier: Apache-2.0

"""#4148: Store apps Intune reports with a certificate publisher and a package identity read as readable software."""

from __future__ import annotations

import pytest

from app.services import software_names as names
from app.services.ctem.assets.inventory_rows import publisher_key
from app.services.inventory import asset_identity as identity
from app.services.inventory import software_store as sw
from app.services.inventory.connectors import microsoft

MS_DN = "CN=Microsoft Corporation, O=Microsoft Corporation, L=Redmond, S=Washington, C=US"
WIN_DN = "CN=Microsoft Windows, O=Microsoft Corporation, L=Redmond, S=Washington, C=US"


@pytest.mark.parametrize(
    ("subject", "vendor"),
    [
        (MS_DN, "Microsoft Corporation"),
        (WIN_DN, "Microsoft Corporation"),
        ("CN=Brave Software Inc", "Brave Software Inc"),
        ('CN="Acme, Inc.", C=US', "Acme, Inc."),
        ("CN=EB51A5DA-0E72-4863-82E4-EA21C1F8DFE3", ""),
        ("cn=microsoft corporation o=microsoft corporation l=redmond", "microsoft corporation"),
    ],
)
def test_the_vendor_of_a_certificate_subject_is_its_organization_else_its_common_name(
    subject: str, vendor: str
) -> None:
    assert names.certificate_vendor(subject) == vendor


@pytest.mark.parametrize("plain", ["Google LLC", "Microsoft Corporation", "", "Auteurs de Brave", "Common Name Corp"])
def test_a_plain_publisher_is_not_a_certificate_subject(plain: str) -> None:
    assert names.certificate_vendor(plain) is None
    assert names.normalize_software(plain, "Google Chrome") == {
        "vendor": plain,
        "product": "Google Chrome",
        "raw_vendor": "",
        "raw_product": "",
    }


@pytest.mark.parametrize(
    ("identity_name", "readable"),
    [
        ("Microsoft.BingNews", "Bing News"),
        ("Microsoft.MicrosoftEdge.Stable", "Microsoft Edge"),
        ("AppUp.IntelArcSoftware", "Intel Arc Software"),
        ("NVIDIACorp.NVIDIAControlPanel", "NVIDIA Control Panel"),
        ("DellInc.DellCommandUpdate", "Dell Command Update"),
        ("Microsoft.VP9VideoExtensions", "VP9 Video Extensions"),
        ("MSTeams", "Microsoft Teams"),
        ("Clipchamp.Clipchamp", "Clipchamp"),
        ("Google Chrome", "Google Chrome"),
    ],
)
def test_a_package_identity_reads_as_a_product_name(identity_name: str, readable: str) -> None:
    assert names.readable_package_name(identity_name) == readable


def test_intune_store_apps_get_a_readable_vendor_and_product_and_keep_what_was_reported() -> None:
    apps = [
        {"displayName": "Microsoft.BingNews", "version": "4.55.62231.0", "publisher": MS_DN},
        {"displayName": "Microsoft.MicrosoftEdge.Stable", "version": "131.0.2903.70", "publisher": MS_DN},
        {"displayName": "MSTeams", "version": "24335.206.3315.1830", "publisher": MS_DN},
        {"displayName": "MicrosoftWindows.Client.WebExperience", "version": "524.33200.0.0", "publisher": WIN_DN},
        {
            "displayName": "AppUp.IntelArcSoftware",
            "version": "25.40",
            "publisher": "CN=EB51A5DA-0E72-4863-82E4-EA21C1F8DFE3",
        },
        {
            "displayName": "NVIDIACorp.NVIDIAControlPanel",
            "version": "8.1",
            "publisher": "CN=D6816951-877F-493B-B4EE-41AB9419C326",
        },
        {"displayName": "Contoso.Widget", "version": "1.0", "publisher": "CN=33F0F141-36F3-4EC2-A77D-51B53D0BA0E4"},
        {"displayName": "Google Chrome", "version": "131.0", "publisher": "Google LLC"},
        {"displayName": "Brave", "version": "1.73", "publisher": "Auteurs de Brave"},
    ]
    software = microsoft.intune_software(apps)
    by_product = {s["product"]: s for s in software}
    assert not [s for s in software if s["vendor"].upper().startswith("CN=")]
    assert by_product["Microsoft Bing News"] == {
        "vendor": "Microsoft Corporation",
        "product": "Microsoft Bing News",
        "version": "4.55.62231.0",
        "raw_vendor": MS_DN,
        "raw_product": "Microsoft.BingNews",
    }
    assert by_product["Microsoft Edge"]["vendor"] == "Microsoft Corporation"
    assert by_product["Microsoft Teams"]["raw_product"] == "MSTeams"
    assert by_product["Microsoft Client Web Experience"]["vendor"] == "Microsoft Corporation"
    assert by_product["Intel Arc Software"]["vendor"] == "Intel"
    assert by_product["NVIDIA Control Panel"]["vendor"] == "NVIDIA"
    # A Store publisher id with no known prefix: no vendor, the fold joins the known record.
    assert by_product["Contoso Widget"]["vendor"] == ""
    # A plain publisher is stored as reported, with no raw keys.
    assert by_product["Google Chrome"] == {"vendor": "Google LLC", "product": "Google Chrome", "version": "131.0"}
    assert by_product["Brave"] == {"vendor": "Auteurs de Brave", "product": "Brave", "version": "1.73"}


def test_normalizing_is_idempotent() -> None:
    first = names.normalize_software(MS_DN, "Microsoft.BingNews")
    again = names.normalize_software(first["vendor"], first["product"])
    assert (again["vendor"], again["product"], again["raw_vendor"]) == (first["vendor"], first["product"], "")


def test_a_certificate_publisher_folds_with_the_plain_publisher() -> None:
    assert publisher_key(MS_DN) == publisher_key("Microsoft Corporation") == "microsoft"
    assert publisher_key("cn=microsoft corporation, o=microsoft corporation, l=redmond") == "microsoft"
    assert publisher_key("Google, LLC") == "google"


def test_the_store_and_win32_edge_merge_into_one_installation_and_keep_the_raw_strings() -> None:
    store_app = identity.SourceRecord(
        source="intune",
        external_id="d1",
        software=[{"vendor": MS_DN, "product": "Microsoft.MicrosoftEdge.Stable", "version": "131.0"}],
    )
    win32 = identity.SourceRecord(
        source="openaev",
        external_id="e1",
        software=[{"vendor": "Microsoft Corporation", "product": "Microsoft Edge", "version": "131.0"}],
    )
    merged = identity.merge_software([store_app, win32])
    assert len(merged) == 1
    assert (merged[0]["vendor"], merged[0]["product"]) == ("Microsoft Corporation", "Microsoft Edge")
    assert merged[0]["raw_vendor"] == MS_DN and merged[0]["raw_product"] == "Microsoft.MicrosoftEdge.Stable"
    assert sorted(merged[0]["sources"]) == ["intune", "openaev"]


def test_the_software_rows_fold_the_store_and_win32_vendor_spellings() -> None:
    rows = sw.software_rows(
        [
            {"vendor": "Microsoft Corporation", "product": "Microsoft Edge", "version": "131.0", "sources": ["intune"]},
            {"vendor": "Microsoft", "product": "Microsoft Edge", "version": "130.0", "sources": ["defender"]},
        ]
    )
    assert list(rows) == [("microsoft", "microsoft edge", "")]


def test_the_display_name_never_repeats_a_localised_publisher() -> None:
    assert sw.display_name("Auteurs de Brave", "Brave") == "Brave"
    assert sw.display_name("Microsoft Corporation", "Microsoft Bing News") == "Microsoft Bing News"
    assert sw.display_name("Intel", "Intel Arc Software") == "Intel Arc Software"
    assert sw.display_name("F5", "nginx") == "F5 nginx"


def test_a_defender_vendor_is_never_a_certificate_subject_and_stays_as_reported() -> None:
    by_machine = microsoft.defender_software_by_machine(
        [{"deviceId": "m1", "softwareVendor": "microsoft", "softwareName": "edge", "softwareVersion": "131.0"}]
    )
    assert by_machine == {"m1": [{"vendor": "microsoft", "product": "edge", "version": "131.0"}]}
