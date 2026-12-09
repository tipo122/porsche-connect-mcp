"""GUIDANCE_START payload builder (the "send route to car" command).

FINDINGS.md §13.4–§13.6:
  - The payload is {spin, guidanceDestinations[], expirationTime, routeOptions,
    evRouteOptions}.
  - Charging stops are entryType "POI" with full POI metadata and
    chargingStationInformation + vwPoiReference{vwGroupId = chargingParkUuid}.
    Their address comes from ROUTE_CALCULATE, so they resolve fine.
  - The final destination MUST carry resolved address tokens and
    isUserCreated=true, or GUIDANCE_START returns 424 Failed Dependency. A raw
    pin (coords+name only, empty tokens) is rejected.
"""
from __future__ import annotations

from typing import Any

from .route import plug_type_to_set

# Defaults observed in the genuine app (§13.4).
ROUTE_OPTIONS: dict[str, Any] = {
    "avoidTollRoads": False,
    "avoidVignette": False,
    "avoidMotorways": False,
    "avoidFerries": False,
    "avoidCarTrains": False,
    "avoidSeasonallyLimited": None,
    "preferHighPass": None,
    "avoidHovLanes": False,
}
EV_ROUTE_OPTIONS: dict[str, Any] = {
    "tripPlaner": True,
    "minChargeAtDestination": 10,
    "minChargeAtChargingStops": 10,
    "preferBrandChargingServices": [],
    "preferPlugAndCharge": False,
    "preferSelectedPartner": None,
    "allowChargingPlugAdapter": False,
}


def _tok(value: str | None) -> list[str]:
    return [value] if value else []


def charging_poi_entry(stop: dict[str, Any]) -> dict[str, Any]:
    """Build a guidanceDestination for a charging stop (from route.parse_charging_stops)."""
    addr = stop.get("address") or {}
    power_kw = stop.get("power_kw")
    # maxPowerSupply is watts as a string (§ background: str(int(kW*1000))).
    max_power = str(int(power_kw * 1000)) if power_kw else None
    plug = plug_type_to_set(stop.get("plug_type"))
    category_ids = [str(c) for c in (stop.get("category_ids") or [])]
    return {
        "destination": {
            "entryType": "POI",
            "tokens": {
                "name": _tok(stop.get("name")),
                "city": _tok(addr.get("city")),
                "street": _tok(addr.get("street")),
                "postCode": _tok(addr.get("postalCode")),
                "cityPart": [],
                "houseNumber": [],
                "country": [],
                "category": [],
                "brand": [],
                "state": [],
            },
            "metaTokens": {
                "countryAbbreviation": [],
                "stateAbbreviation": [],
                "countryCode": [],
                "categoryId": category_ids,
                "icon": [],
                "uri": [],
            },
            "locationTokens": {
                "geoLocation": [
                    {
                        "location": {
                            "latitude": stop.get("latitude"),
                            "longitude": stop.get("longitude"),
                            "altitude": None,
                        },
                        "name": stop.get("name") or "",
                    }
                ],
                "accessPoints": [],
                "imprecise": [],
            },
            "entryFlags": {
                "poiFuelTypeElectric": True,
                "electricHighpowerChargeLvl3": True,
                "plugAndCharge": bool(stop.get("plug_and_charge")),
                "electricPlugTypeCcs1": True,
            },
            "isFromOnlineSearch": False,
            "chargingStationInformation": {
                "chargingPointOperator": stop.get("operator"),
                "maxPowerSupply": max_power,
                "plugTypeSet": [plug],
            },
        },
        "googleReference": None,
        "vwPoiReference": {"vwGroupId": stop["uuid"]} if stop.get("uuid") else None,
        "telephoneNumbers": None,
        "hasBeenReached": False,
        "isUserCreated": False,
        "destinationMemoryUid": None,
        "manualChargingTime": None,
    }


def destination_entry(resolved: dict[str, Any]) -> dict[str, Any]:
    """Build a guidanceDestination for the final destination.

    `resolved` is the output of resolve_destination / geocode.forward (one row):
    {latitude, longitude, tokens:{name, city, street, houseNumber, postCode,
    state, country, countryCode}}. Address tokens must be filled and
    isUserCreated=true, or GUIDANCE_START returns 424 (§13.6).
    """
    t = resolved.get("tokens", {})
    return {
        "destination": {
            "entryType": "OFFROAD_LOCATION",
            "tokens": {
                "name": _tok(t.get("name")),
                "city": _tok(t.get("city")),
                "street": _tok(t.get("street")),
                "postCode": _tok(t.get("postCode")),
                "cityPart": [],
                "houseNumber": _tok(t.get("houseNumber")),
                "country": _tok(t.get("country")),
                "category": [],
                "brand": [],
                "state": _tok(t.get("state")),
            },
            "metaTokens": {
                "countryAbbreviation": [],
                "stateAbbreviation": [],
                "countryCode": _tok(t.get("countryCode")),
                "categoryId": [],
                "icon": [],
                "uri": [],
            },
            "locationTokens": {
                "geoLocation": [
                    {
                        "location": {
                            "latitude": resolved.get("latitude"),
                            "longitude": resolved.get("longitude"),
                            "altitude": None,
                        },
                        "name": t.get("name") or "",
                    }
                ],
                "accessPoints": [],
                "imprecise": [],
            },
            "entryFlags": None,
            "isFromOnlineSearch": False,
            "chargingStationInformation": None,
        },
        "googleReference": None,
        "vwPoiReference": None,
        "telephoneNumbers": None,
        "hasBeenReached": False,
        "isUserCreated": True,
        "destinationMemoryUid": None,
        "manualChargingTime": None,
    }


def is_address_resolved(resolved: dict[str, Any]) -> bool:
    """True if the destination has enough address tokens to avoid a 424."""
    t = resolved.get("tokens", {}) or {}
    # City + country + countryCode is the minimum that reliably resolves.
    return bool(t.get("city") and t.get("country") and t.get("countryCode"))


def build_payload(
    charging_stops: list[dict[str, Any]],
    destination: dict[str, Any],
    *,
    min_charge_at_destination: int = 10,
    min_charge_at_charging_stops: int = 10,
    stopovers: list[dict[str, Any]] | None = None,
    sequence: list[str] | None = None,
) -> dict[str, Any]:
    """Assemble the GUIDANCE_START payload: the stops in driving order, then the destination.

    Without stopovers this is the charging POIs in order. With stopovers
    (resolved places, like `destination`), `sequence` is route.leg_sequence():
    it says, leg by leg, whether the next stop is a charger or the next stopover.
    """
    ev = dict(EV_ROUTE_OPTIONS)
    ev["minChargeAtDestination"] = min_charge_at_destination
    ev["minChargeAtChargingStops"] = min_charge_at_charging_stops
    stopovers = stopovers or []
    if not stopovers:
        guidance_destinations = [charging_poi_entry(s) for s in charging_stops]
    else:
        if sequence is None or sequence.count("stopover") != len(stopovers) \
                or sequence.count("charging") != len(charging_stops):
            raise ValueError("route legs do not match the stopovers and charging stops")
        chargers, vias = iter(charging_stops), iter(stopovers)
        guidance_destinations = [
            charging_poi_entry(next(chargers)) if kind == "charging" else destination_entry(next(vias))
            for kind in sequence
        ]
    guidance_destinations.append(destination_entry(destination))
    return {
        "spin": None,
        "guidanceDestinations": guidance_destinations,
        "expirationTime": None,
        "routeOptions": dict(ROUTE_OPTIONS),
        "evRouteOptions": ev,
    }
