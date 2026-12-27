# SPDX-License-Identifier: Apache-2.0

"""The security products an inventory recognises among the applications a device manager reports (#8987).

A detected application carries a name, a version and a publisher, and no category: Microsoft Graph's
``detectedApp`` has none. So what makes one a security product is this table of the products, each with the
words its application names hold. Read only by the row mapping an agent asks for (``rows_format``
``intune_detected_app``), documented as the security products among the applications; a sync stores every
application as it is reported and does not read it.
"""

from __future__ import annotations

from typing import NamedTuple


class SecurityProduct(NamedTuple):
    #: What the names of its applications hold, lower case.
    app: str
    name: str
    vendor: str


SECURITY_PRODUCTS: tuple[SecurityProduct, ...] = (
    SecurityProduct("microsoft defender", "Microsoft Defender", "Microsoft"),
    SecurityProduct("crowdstrike", "CrowdStrike Falcon", "CrowdStrike"),
    SecurityProduct("sentinelone", "SentinelOne", "SentinelOne"),
    SecurityProduct("sophos", "Sophos Endpoint", "Sophos"),
    SecurityProduct("harfanglab", "HarfangLab", "HarfangLab"),
    SecurityProduct("cortex xdr", "Cortex XDR", "Palo Alto Networks"),
    SecurityProduct("globalprotect", "GlobalProtect", "Palo Alto Networks"),
    SecurityProduct("trend micro", "Trend Micro Apex One", "Trend Micro"),
    SecurityProduct("eset", "ESET Endpoint Security", "ESET"),
    SecurityProduct("bitdefender", "Bitdefender GravityZone", "Bitdefender"),
    SecurityProduct("tanium", "Tanium", "Tanium"),
    SecurityProduct("qualys", "Qualys Cloud Agent", "Qualys"),
    SecurityProduct("tenable", "Tenable Nessus Agent", "Tenable"),
    SecurityProduct("rapid7", "Rapid7 Insight Agent", "Rapid7"),
    SecurityProduct("zscaler", "Zscaler Client Connector", "Zscaler"),
    SecurityProduct("netskope", "Netskope Client", "Netskope"),
    SecurityProduct("1password", "1Password", "1Password"),
    SecurityProduct("bitlocker", "BitLocker", "Microsoft"),
)


def security_product_of(app_name: str) -> list[SecurityProduct]:
    """The security products *app_name* names, in the order of the table."""
    low = app_name.lower()
    return [product for product in SECURITY_PRODUCTS if product.app in low]
