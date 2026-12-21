"""Read the DIAL X license used by Core. Only Core checks out or returns entitlement units."""

from __future__ import annotations

from .cloud import Cloud
from .errors import CommandError, InstallerError

# The Marketplace product identifier is the SKU that DIAL X Core requests.
PRODUCT_SKU = "prod-kkyqpv4x6klt6"


def _read(cloud: Cloud, operation: str, *args: str) -> dict:
    try:
        data = cloud.aws_json("license-manager", operation, *args)
    except CommandError as error:
        raise InstallerError(f"License Manager {operation} failed in {cloud.region}.",
                             error.stderr or "Check the caller's permissions and access to License Manager.") from error
    if not isinstance(data, dict):
        raise InstallerError(f"License Manager {operation} returned no data in {cloud.region}.")
    return data


def consumed(cloud: Cloud) -> list[tuple[str, str, str]]:
    """Use the first ACTIVE license for this SKU, as Core does. Zero consumption is valid."""
    data = _read(cloud, "list-received-licenses", "--filters", f"Name=ProductSKU,Values={PRODUCT_SKU}")
    license_arn = next((item.get("LicenseArn") for item in data.get("Licenses", [])
                        if item.get("ProductSKU", "").lower() == PRODUCT_SKU
                        and item.get("ReceivedMetadata", {}).get("ReceivedStatus") == "ACTIVE"), None)
    if not license_arn:
        raise InstallerError(f"No ACTIVE DIAL X license for {PRODUCT_SKU} in {cloud.region}.",
                             "Check the received license in AWS License Manager in this account and Region. "
                             "Marketplace image access alone does not confirm license visibility.")
    usage = _read(cloud, "get-license-usage", "--license-arn", license_arn)
    entries = usage.get("LicenseUsage", {}).get("EntitlementUsages")
    if not isinstance(entries, list):
        raise InstallerError(f"License Manager returned no entitlement usage for DIAL X in {cloud.region}.")
    return [(entry["Name"], str(entry["ConsumedValue"]), str(entry.get("MaxCount", "?")))
            for entry in entries if entry.get("ConsumedValue") not in (None, 0, "0")
            and entry.get("Name") != "AWS::Marketplace::Usage"]


def describe(rows: list[tuple[str, str, str]]) -> str:
    return ", ".join(f"{name} {used}/{maximum}" for name, used, maximum in rows)
