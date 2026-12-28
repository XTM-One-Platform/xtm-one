"""Every extra field the catalogue declares on an OAuth provider is explained in the OAuth Defaults form.

The form (Settings > Integrations > OAuth Defaults) lists each field with a translated label, a
help line and an info bubble (``knownExtraField``). A field it does not list shows the catalogue's
English description as its label in every language, so a field added to the catalogue fails here
until the form lists it. A secret one is listed as ``secret``: it is typed masked.
"""

from __future__ import annotations

import re
from pathlib import Path

from app.api.v1.integration_catalog import PROVIDER_CATALOG
from app.api.v1.integrations import _is_sensitive_setting_name

_FORM = Path(__file__).resolve().parents[2] / "frontend" / "src" / "pages" / "settings" / "OAuthDefaultsSection.tsx"


def _listed_fields() -> dict[str, str]:
    """Each key ``knownExtraField`` lists, with the source of what it returns."""
    source = _FORM.read_text(encoding="utf-8")
    block = re.search(r"const knownExtraField = .*?\n  \};\n", source, re.DOTALL)
    assert block, "knownExtraField not found in OAuthDefaultsSection.tsx"
    return dict(re.findall(r'\n      case "(\w+)":\n(.*?)(?=\n      (?:case|default)\b)', block.group(0), re.DOTALL))


def _declared_fields() -> dict[str, list[str]]:
    """Each extra field an OAuth provider declares, with the providers declaring it."""
    declared: dict[str, list[str]] = {}
    for provider, entry in PROVIDER_CATALOG.items():
        if entry.get("auth_type") == "oauth":
            for key in entry.get("extra_fields") or {}:
                declared.setdefault(key, []).append(provider)
    return declared


def test_the_form_lists_every_extra_field_of_an_oauth_provider():
    declared = _declared_fields()
    assert declared, "no OAuth provider of the catalogue declares an extra field"
    missing = {key: providers for key, providers in declared.items() if key not in _listed_fields()}
    assert not missing, f"add a label, a help line and an info text to knownExtraField for: {missing}"


def test_every_listed_field_has_a_label_a_help_line_and_an_info_text():
    incomplete = {
        key: absent
        for key, body in _listed_fields().items()
        if (absent := [part for part in ("label", "helper", "info") if f"{part}: t_i18n(" not in body])
    }
    assert not incomplete


def test_the_secret_fields_are_typed_masked():
    listed = _listed_fields()
    unmasked = [
        key
        for key in _declared_fields()
        if _is_sensitive_setting_name(key) and key in listed and "secret: true" not in listed[key]
    ]
    assert not unmasked, f"mark as secret in knownExtraField: {unmasked}"
