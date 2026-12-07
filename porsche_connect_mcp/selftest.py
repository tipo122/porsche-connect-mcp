"""Offline self-check: imports, tool registration, payload builders.

Runs without a session file or network. Used by `make test`:
    docker compose exec -T dev python -m porsche_connect_mcp.selftest
Exits non-zero on failure.
"""
from __future__ import annotations

import asyncio
import sys

EXPECTED_TOOLS = {
    "list_vehicles",
    "vehicle_status",
    "calculate_route",
    "search_charging",
    "resolve_destination",
    "send_route_to_car",
}


async def _check_tools() -> list[str]:
    from .server import app

    tools = await app.list_tools()
    names = {t.name for t in tools}
    missing = EXPECTED_TOOLS - names
    if missing:
        raise AssertionError(f"missing tools: {sorted(missing)}")
    return sorted(names)


def _check_builders() -> None:
    from . import guidance, route
    from .client import _haversine_m, _poi_address_tokens

    # ROUTE_CALCULATE: the mandatory SoC fields must be present (else 400 45F01).
    rc = route.build_payload(
        "VIN", {"latitude": 0, "longitude": 0}, {"latitude": 1, "longitude": 1}, current_soc=55
    )
    assert "currentChargeInSoC" in rc and rc["minChargeAtDestinationInSoC"] == 10

    # GUIDANCE_START: charging POI + resolved destination entry.
    stops = [
        {
            "latitude": 1.0, "longitude": 2.0, "name": "CP", "operator": "EnBW",
            "power_kw": 300, "uuid": "u-1", "category_ids": [101],
            "address": {"city": "Muc", "street": "Str", "postalCode": "80000"},
            "plug_type": "Combo_to_IEC_62196_Type_1_Base", "plug_and_charge": "SUPPORTED",
            "target_soc": 80, "charging_time_s": 600,
        }
    ]
    dest = {
        "latitude": 48.1, "longitude": 11.5,
        "tokens": {
            "name": "Dest", "city": "Muc", "street": "Rd", "houseNumber": "1",
            "postCode": "80331", "state": "BY", "country": "Germany", "countryCode": "DE",
        },
    }
    gs = guidance.build_payload(stops, dest)
    poi = gs["guidanceDestinations"][0]["destination"]
    assert poi["entryType"] == "POI"
    assert poi["chargingStationInformation"]["maxPowerSupply"] == "300000"
    assert poi["chargingStationInformation"]["plugTypeSet"] == ["DC_TYPE1_CCS"]
    final = gs["guidanceDestinations"][-1]
    assert final["destination"]["entryType"] == "OFFROAD_LOCATION"
    assert final["isUserCreated"] is True
    assert guidance.is_address_resolved(dest) is True

    # client helpers
    assert 1100 < _haversine_m(48.10, 11.50, 48.11, 11.50) < 1125
    t = _poi_address_tokens({"country_code": "de", "city": "München", "country": "Germany"})
    assert t["countryCode"] == "DE" and t["city"] == "München"


def main() -> None:
    try:
        names = asyncio.run(_check_tools())
        _check_builders()
    except Exception as exc:  # noqa: BLE001
        print(f"SELFTEST FAILED: {exc!r}")
        sys.exit(1)
    print("SELFTEST OK")
    print("tools:", ", ".join(names))


if __name__ == "__main__":
    main()
