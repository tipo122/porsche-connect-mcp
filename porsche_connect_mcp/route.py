"""ROUTE_CALCULATE payload builder and response parser.

FINDINGS.md §13.5: the charging-planner parameters are mandatory. A payload with
only `locations` returns HTTP 400 `45F01`. Adding currentChargeInSoC and the two
minCharge* fields makes it succeed. The response is synchronous
(status.result == "PERFORMED") and carries routes[0].legs[].
"""
from __future__ import annotations

from typing import Any

# Maps a ROUTE_CALCULATE plug type to the GUIDANCE_START plugTypeSet value.
# FINDINGS: "Combo_to_IEC_62196_Type_1_Base" -> "DC_TYPE1_CCS".
_PLUG_MAP = {
    "Combo_to_IEC_62196_Type_1_Base": "DC_TYPE1_CCS",
}


def plug_type_to_set(plug: str | None) -> str:
    if not plug:
        return "DC_TYPE1_CCS"
    return _PLUG_MAP.get(plug, plug)


def build_payload(
    vin: str,
    start: dict[str, float],
    destination: dict[str, float],
    *,
    current_soc: int | None,
    min_charge_at_destination: int = 10,
    min_charge_at_charging_stops: int = 10,
    traffic: bool = True,
    stopovers: list[dict[str, float]] | None = None,
) -> dict[str, Any]:
    """Build the ROUTE_CALCULATE payload.

    `stopovers` are user via points, in driving order. They go into
    additionalWaypoints with waypointType "stopover", as the official app does
    for "Add stopover"; it uses "chargingWaypoint" for a charger the user picked.

    start/destination are {"latitude": .., "longitude": ..}. The SoC fields are
    required by the backend (otherwise 400 45F01); current_soc may be None only
    if you accept the planner's default, but passing the car's live SoC is best.
    """
    payload: dict[str, Any] = {
        "spin": None,
        "vin": vin,
        "locations": {"start": start, "destination": destination},
        "minChargeAtDestinationInSoC": min_charge_at_destination,
        "minChargeAtChargingStopsInSoC": min_charge_at_charging_stops,
        "traffic": traffic,
    }
    if current_soc is not None:
        payload["currentChargeInSoC"] = int(current_soc)
    if stopovers:
        payload["additionalWaypoints"] = [
            {
                "waypoint": {"latitude": p["latitude"], "longitude": p["longitude"]},
                "chargingParkID": None,
                "waypointType": "stopover",
                "pauseTimeInSeconds": None,
            }
            for p in stopovers
        ]
    return payload


def leg_sequence(route_response: dict[str, Any]) -> list[str]:
    """What each intermediate leg ends at, in order: "charging" or "stopover".

    With stopovers, the route's legs end at a charger (the leg summary carries
    chargingInformationAtEndOfLeg) or at the next stopover (no charging info).
    The final leg ends at the destination and is not included.
    """
    data = route_response.get("data", route_response)
    routes = data.get("routes") or []
    if not routes:
        return []
    legs = routes[0].get("legs") or []
    return [
        "charging" if (leg.get("summary") or {}).get("chargingInformationAtEndOfLeg") else "stopover"
        for leg in legs[:-1]
    ]


def parse_charging_stops(route_response: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract charging stops from a ROUTE_CALCULATE response.

    Each stop i is the end point of leg i (legs[i].points[-1]) together with
    legs[i].summary.chargingInformationAtEndOfLeg. The final leg has no charging
    info (its end point is the destination), so it is skipped here.
    """
    data = route_response.get("data", route_response)
    routes = data.get("routes") or []
    if not routes:
        return []
    legs = routes[0].get("legs") or []
    stops: list[dict[str, Any]] = []
    for leg in legs:
        info = (leg.get("summary") or {}).get("chargingInformationAtEndOfLeg")
        if not info:
            continue
        points = leg.get("points") or []
        end = points[-1] if points else {}
        conn_info = info.get("chargingConnectionInfo") or {}
        loc = info.get("chargingParkLocation") or {}
        stops.append(
            {
                "latitude": end.get("latitude"),
                "longitude": end.get("longitude"),
                "name": info.get("chargingParkName"),
                "operator": info.get("chargingParkOperatorName"),
                "power_kw": info.get("chargingParkPowerInkW"),
                "uuid": info.get("chargingParkUuid"),
                "external_id": info.get("chargingParkExternalId"),
                "category_ids": info.get("chargingParkCategoryIds") or [],
                "address": {
                    "city": loc.get("city"),
                    "street": loc.get("street"),
                    "postalCode": loc.get("postalCode"),
                },
                "plug_type": conn_info.get("chargingPlugType"),
                "plug_and_charge": conn_info.get("plugAndChargeSupport"),
                "target_soc": info.get("targetChargeInSoC"),
                "charging_time_s": info.get("chargingTimeInSeconds"),
            }
        )
    return stops


def route_summary(route_response: dict[str, Any]) -> dict[str, Any]:
    """Pull the top-level summary for display."""
    data = route_response.get("data", route_response)
    routes = data.get("routes") or []
    if not routes:
        return {}
    summary = routes[0].get("summary") or {}
    veh = data.get("vehicleInformation") or {}
    return {
        "length_m": summary.get("lengthInMeters"),
        "travel_time_s": summary.get("travelTimeInSeconds"),
        "charging_stops": summary.get("chargingStops"),
        "total_charging_time_s": summary.get("totalChargingTimeInSeconds"),
        "departure_soc": summary.get("departureChargeInSoC"),
        "arrival_soc": summary.get("remainingChargeAtArrivalInSoC"),
        "battery_consumption_kwh": summary.get("batteryConsumptionInkWh"),
        "departure_time": summary.get("departureTime"),
        "arrival_time": summary.get("arrivalTime"),
        "vehicle_name": veh.get("vehicleName"),
        "battery_capacity_kwh": veh.get("batteryCapacityNetto"),
    }
