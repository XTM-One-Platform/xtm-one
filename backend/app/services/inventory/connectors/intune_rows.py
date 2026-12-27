# SPDX-License-Identifier: Apache-2.0

"""What an agent read from Microsoft Intune, as rows of the organization profile (#11888).

A managed device or a detected app becomes a profile row, so an agent passes what Intune answered and the
taxonomy stays the platform's. Reached through ``inventory.rows`` by the row format the agent names.
"""

from __future__ import annotations

from typing import Any, Protocol

from app.services.inventory.security_products import security_product_of


class RowMapper(Protocol):
    """Raw objects of a platform -> profile rows; what is no object is left as it is, or out."""

    def __call__(self, rows: list[Any], *, include_owner: bool) -> list[Any]: ...


#: Intune ``operatingSystem`` (lower-cased prefix) -> (category, subcategory) of a managed device.
_SYSTEMS: tuple[tuple[str, tuple[str, str]], ...] = (
    ("ipados", ("mobile_device", "tablet")),
    ("ios", ("mobile_device", "smartphone")),
    ("android", ("mobile_device", "smartphone")),
    ("windows", ("host", "workstation")),
    ("macos", ("host", "workstation")),
    ("mac os", ("host", "workstation")),
    ("linux", ("host", "workstation")),
    ("chrome", ("host", "laptop")),
)


def device_row(device: dict[str, Any], *, include_owner: bool = False) -> dict[str, Any]:
    """An Intune managed device as an asset row (source ``intune``, external_id the device id).

    Category from the operating system (and ``chassisType`` laptop), the OS
    and the compliance state as tags; the primary user's display name is the
    owner only when *include_owner* (the administrator opted in).
    """
    os_name = str(device.get("operatingSystem") or "").strip()
    category, subcategory = "generic_asset", ""
    for prefix, taxonomy in _SYSTEMS:
        if os_name.lower().startswith(prefix):
            category, subcategory = taxonomy
            break
    if category == "host" and str(device.get("chassisType") or "").lower() == "laptop":
        subcategory = "laptop"
    if category == "mobile_device" and "ipad" in str(device.get("model") or "").lower():
        subcategory = "tablet"
    tags = [f"os:{os_name.lower()}"] if os_name else []
    compliance = str(device.get("complianceState") or "").strip().lower()
    if compliance:
        tags.append(f"compliance:{compliance}")
    row: dict[str, Any] = {
        "name": str(device.get("deviceName") or device.get("id") or "").strip()[:200],
        "category": category,
        "subcategory": subcategory,
        "tags": tags,
        "external_id": str(device.get("id") or "").strip()[:200],
    }
    owner = str(device.get("userDisplayName") or "").strip()
    if include_owner and owner:
        # Intune's primary user is the device user (#5583), never an owner.
        row["device_user"] = owner[:200]
    return row


def security_products(apps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The security products among detected apps, as software rows (one per product)."""
    found: dict[str, dict[str, Any]] = {}
    for app in apps:
        for product in security_product_of(str(app.get("displayName") or app.get("name") or "")):
            found.setdefault(product.name, {"product": product.name, "vendor": product.vendor})
    return list(found.values())


def _device_rows(rows: list[Any], *, include_owner: bool) -> list[Any]:
    return [device_row(r, include_owner=include_owner) if isinstance(r, dict) else r for r in rows]


def _security_product_rows(rows: list[Any], *, include_owner: bool) -> list[Any]:
    del include_owner  # an application has no owner
    return security_products([r for r in rows if isinstance(r, dict)])


#: ``rows_format`` -> its mapping.
ROW_MAPPERS: dict[str, RowMapper] = {
    "intune_device": _device_rows,
    "intune_detected_app": _security_product_rows,
}
