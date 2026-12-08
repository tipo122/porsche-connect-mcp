"""Porsche Connect MCP server.

Tools:
  - list_vehicles        (read)  list vehicles on the account
  - vehicle_status       (read)  battery / location / range / key capabilities
  - calculate_route      (read)  ROUTE_CALCULATE: plan route + EV charging stops
  - search_charging      (read)  Porsche charging-POI search (perimeter / path)
  - resolve_destination  (read)  external geocoder -> coords + address tokens
  - send_route_to_car    (WRITE) ROUTE_CALCULATE -> GUIDANCE_START; dry-run by
                                  default, requires confirm=true to actually send.

Safety:
  - Writes to the real car (GUIDANCE_START) only when confirm=true; otherwise
    the tool returns a payload summary and does nothing.
  - VINs are masked in all tool output (last 4 chars only).
  - No passwords / S-PIN / CAPTCHA here: log in once with `porschecli`.

Protocol reference: ../porsche-connect-api-probe/docs/FINDINGS.md
"""
from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import MCPServer

from . import client, geocode, guidance, route
from .session import acquire, mask_vin, release

app = MCPServer(
    name="porsche-connect",
    version="0.1.0",
    instructions=(
        "Plan EV routes with charging stops and send them to a Porsche's "
        "navigation. send_route_to_car writes to the real car and defaults to "
        "dry-run; call it with confirm=true only after the user has reviewed the "
        "plan. VINs are masked in output."
    ),
)

# HTTP client libraries log every request URL at INFO. Porsche API URLs contain
# the VIN (/connect/v1/vehicles/{VIN}/...), so keep them out of the logs
# (stderr locally, Cloud Logging on Cloud Run).
import logging as _logging  # noqa: E402

for _name in ("httpx", "httpcore", "pyporscheconnectapi"):
    _logging.getLogger(_name).setLevel(_logging.WARNING)


async def _get_vehicle(account, vin: str):
    vehicle = await account.get_vehicle(vin)
    if vehicle is None:
        raise ValueError(f"vehicle {mask_vin(vin)} not found on this account")
    return vehicle


def _current_location(vehicle) -> dict[str, float] | None:
    gps = vehicle.data.get("GPS_LOCATION", {}) or {}
    if gps.get("latitude") is not None:
        return {"latitude": gps["latitude"], "longitude": gps["longitude"]}
    loc = gps.get("location")
    if isinstance(loc, str) and "," in loc:
        lat, lon = (float(x) for x in loc.split(",")[:2])
        return {"latitude": lat, "longitude": lon}
    return None


_ROUTE_COMMANDS = ("ROUTE_CALCULATE", "DESTINATIONS_EDIT", "CS_DESTINATION_SYNC", "POI_SEND_TO_CAR")


def _summarize_capabilities(caps: dict[str, Any]) -> dict[str, Any]:
    """Reduce the raw capabilities document to what the route tools care about.

    The raw document repeats the full VIN and embeds every measurement (including
    other stored locations such as departure-timer geofences), so it is never
    returned as-is.
    """
    commands = [c for c in caps.get("commands", []) if isinstance(c, dict)]
    route: dict[str, Any] = {}
    for c in commands:
        if c.get("key") not in _ROUTE_COMMANDS:
            continue
        status = c.get("status") or {}
        entry: dict[str, Any] = {"enabled": bool(status.get("isEnabled"))}
        if status.get("cause"):
            entry["cause"] = status["cause"]
        plug_types = (c.get("metadata") or {}).get("plugTypes")
        if plug_types:
            entry["plugTypes"] = plug_types
        route[c["key"]] = entry
    return {
        "route_commands": route,
        "enabled_commands": sorted(
            c["key"] for c in commands if (c.get("status") or {}).get("isEnabled") and c.get("key")
        ),
    }


def _current_soc(vehicle) -> int | None:
    soc = vehicle.data.get("BATTERY_LEVEL", {})
    if isinstance(soc, dict) and soc.get("percent") is not None:
        return int(soc["percent"])
    return None


async def _resolve(
    conn,
    *,
    query: str | None = None,
    latitude: float | None = None,
    longitude: float | None = None,
    name: str | None = None,
    method: str = "auto",
) -> dict[str, Any]:
    """Resolve a destination to coords + address tokens.

    method:
      - "auto" (default): Porsche charging-POI DB first (no external dependency),
        external geocoder (Nominatim) as fallback.
      - "porsche": Porsche POI DB only.
      - "nominatim": external geocoder only.

    A place-name `query` can only be geocoded by the external geocoder (Porsche's
    API has no free-text geocoding), so query always goes to Nominatim; `method`
    only chooses the backend for the coordinate -> address (reverse) case.
    Returns a resolved dict with a `source` field, or {"error": ...}.
    """
    # Place name -> must use external geocoder to get coordinates at all.
    if query:
        if method == "porsche":
            return {"error": "Porsche API cannot geocode place names; use coordinates for method=porsche"}
        rows = await geocode.forward(query, limit=1)
        if not rows:
            return {"error": f"no geocoder match for {query!r}"}
        return rows[0]

    if latitude is None or longitude is None:
        return {"error": "pass query, or latitude+longitude"}

    # Coordinate -> address.
    porsche_result: dict[str, Any] | None = None
    porsche_error: str | None = None
    if method in ("auto", "porsche"):
        try:
            porsche_result = await client.nearest_poi_address(conn, latitude, longitude)
        except client.ApiError as exc:
            porsche_result = None
            porsche_error = f"Porsche POI search failed: HTTP {exc.status}: {exc.body}"
        if porsche_result and name:
            porsche_result["tokens"]["name"] = name
        if porsche_result and guidance.is_address_resolved(porsche_result):
            return porsche_result
        if method == "porsche":
            return porsche_result or {"error": porsche_error or "no Porsche POI near those coordinates"}

    # auto fallback, or method == "nominatim".
    try:
        nominatim_result = await geocode.reverse(latitude, longitude)
    except Exception as exc:  # noqa: BLE001
        if porsche_result:
            return porsche_result  # better than nothing
        return {"error": f"geocoder failed: {exc!r}"}
    if name:
        nominatim_result["tokens"]["name"] = name
    return nominatim_result


# --------------------------------------------------------------------------- #
# Read-only tools
# --------------------------------------------------------------------------- #
@app.tool()
async def list_vehicles() -> list[dict[str, Any]]:
    """List the vehicles on the logged-in Porsche account (read-only).

    Returns one entry per vehicle with a masked VIN, model name, model year and
    whether it is currently connected. Use the masked VIN to identify a vehicle;
    pass the full VIN (which you already know, e.g. from your own records) to the
    other tools.
    """
    conn, account = await acquire()
    try:
        vehicles = await account.get_vehicles()
        out = []
        for v in vehicles:
            out.append(
                {
                    "vin_masked": mask_vin(v.vin),
                    "vin": v.vin,
                    "model": v.model_name,
                    "year": v.model_year,
                    "connected": v.connected,
                }
            )
        return out
    finally:
        await release()


@app.tool()
async def vehicle_status(vin: str) -> dict[str, Any]:
    """Read battery, location, range and key capabilities for one vehicle (read-only).

    `vin` is the full vehicle identification number.
    """
    conn, account = await acquire()
    try:
        vehicle = await _get_vehicle(account, vin)
        await vehicle.get_stored_overview()
        try:
            await vehicle.get_capabilities()
            caps = _summarize_capabilities(vehicle.capabilities or {})
        except Exception as exc:  # noqa: BLE001 - capabilities are best-effort
            caps = {"error": repr(exc)}
        loc = _current_location(vehicle)
        return {
            "vin_masked": mask_vin(vin),
            "model": vehicle.model_name,
            "year": vehicle.model_year,
            "connected": vehicle.connected,
            "battery_percent": _current_soc(vehicle),
            "electric_range_km": vehicle.electric_range,
            "remaining_range_km": vehicle.remaining_range,
            "mileage_km": vehicle.mileage,
            "location": loc,
            "capabilities": caps,
        }
    finally:
        await release()


@app.tool()
async def calculate_route(
    vin: str,
    destination_latitude: float,
    destination_longitude: float,
    start_latitude: float | None = None,
    start_longitude: float | None = None,
    current_soc: int | None = None,
    min_charge_at_destination: int = 10,
    min_charge_at_charging_stops: int = 10,
) -> dict[str, Any]:
    """Plan a route with EV charging stops (ROUTE_CALCULATE, read-only; nothing sent to the car).

    If start coordinates are omitted, the car's current location is used. If
    current_soc is omitted, the car's live battery level is used (required by the
    backend; without it ROUTE_CALCULATE returns 400 45F01). Returns a route
    summary plus the list of planned charging stops (name, operator, power, uuid,
    address, plug type) — exactly the data send_route_to_car needs.
    """
    conn, account = await acquire()
    try:
        vehicle = await _get_vehicle(account, vin)
        await vehicle.get_stored_overview()
        start = (
            {"latitude": start_latitude, "longitude": start_longitude}
            if start_latitude is not None and start_longitude is not None
            else _current_location(vehicle)
        )
        if start is None:
            return {"error": "no start location: pass start_latitude/longitude or ensure the car reports GPS"}
        soc = current_soc if current_soc is not None else _current_soc(vehicle)
        payload = route.build_payload(
            vin,
            start,
            {"latitude": destination_latitude, "longitude": destination_longitude},
            current_soc=soc,
            min_charge_at_destination=min_charge_at_destination,
            min_charge_at_charging_stops=min_charge_at_charging_stops,
        )
        try:
            resp = await client.send_command(conn, vin, "ROUTE_CALCULATE", payload)
        except client.ApiError as exc:
            return {"error": "ROUTE_CALCULATE failed", "status": exc.status, "body": exc.body}
        return {
            "vin_masked": mask_vin(vin),
            "start": start,
            "current_soc": soc,
            "result": (resp.get("status") or {}).get("result"),
            "summary": route.route_summary(resp),
            "charging_stops": route.parse_charging_stops(resp),
        }
    finally:
        await release()


@app.tool()
async def search_charging(
    latitude: float | None = None,
    longitude: float | None = None,
    radius_m: int = 3000,
    path: list[dict[str, float]] | None = None,
    search_distance_m: int = 2000,
) -> dict[str, Any]:
    """Search Porsche's charging-POI database (read-only).

    Two modes:
      - perimeter: pass latitude + longitude (+ optional radius_m) for chargers
        around a point.
      - path: pass `path` as a list of {latitude, longitude} points (+ optional
        search_distance_m) for chargers along a route.
    Returns id, name, coordinates, operator and max power for each POI. The `id`
    is Porsche's charging-park identifier.
    """
    conn, _ = await acquire()
    try:
        if path:
            body = {
                "path": {
                    "coordinates": [{"lat": p["latitude"], "lon": p["longitude"]} for p in path],
                    "searchDistance": search_distance_m,
                }
            }
        elif latitude is not None and longitude is not None:
            body = {"perimeter": {"center": {"lat": latitude, "lon": longitude}, "radius": radius_m}}
        else:
            return {"error": "pass latitude+longitude (perimeter) or path (list of points)"}
        try:
            data = await client.poi_search(conn, body)
        except client.ApiError as exc:
            return {"error": "charging search failed", "status": exc.status, "body": exc.body}
        pois = data.get("pois", []) if isinstance(data, dict) else []
        results = []
        for p in pois:
            pos = (p.get("location") or {}).get("position", {})
            ch = p.get("charging", {}) or {}
            cpo = (ch.get("charge_point_operator") or {}).get("name")
            max_kw = None
            for dev in ch.get("charging_devices", []) or []:
                for cp in dev.get("charging_points", []) or []:
                    kw = (cp.get("power_specs") or {}).get("nominal_power_output")
                    if kw and (max_kw is None or kw > max_kw):
                        max_kw = kw
            results.append(
                {
                    "id": p.get("id"),
                    "name": p.get("name"),
                    "latitude": pos.get("lat"),
                    "longitude": pos.get("lon"),
                    "operator": cpo,
                    "max_kw": max_kw,
                }
            )
        return {"count": len(results), "pois": results}
    finally:
        await release()


@app.tool()
async def resolve_destination(
    query: str | None = None,
    latitude: float | None = None,
    longitude: float | None = None,
    name: str | None = None,
    method: str = "auto",
) -> dict[str, Any]:
    """Resolve a destination to coordinates + address tokens (read-only).

    Pass either `query` (a place name/address) or `latitude`+`longitude`. Returns
    the coordinates, display name, a `source` field, and the address tokens
    (city/street/houseNumber/postCode/state/country/countryCode) that
    GUIDANCE_START needs for the final destination. `ready_for_guidance` is true
    when the tokens are complete enough to avoid a 424 Failed Dependency (§13.6).

    For a coordinate -> address, `method` chooses the backend:
      - "auto" (default): Porsche's charging-POI database first (no external
        dependency; gives the correct municipality), external geocoder
        (Nominatim) as fallback for house-number precision.
      - "porsche": Porsche POI DB only.
      - "nominatim": external geocoder only.
    A place-name `query` always uses the external geocoder (Porsche cannot
    geocode names). `name` overrides the destination's display name in the
    tokens. Call with different `method` values to compare both before sending.
    """
    conn, _ = await acquire()
    try:
        resolved = await _resolve(
            conn, query=query, latitude=latitude, longitude=longitude, name=name, method=method
        )
    finally:
        await release()
    if "error" in resolved:
        return resolved
    resolved["ready_for_guidance"] = guidance.is_address_resolved(resolved)
    return resolved


# --------------------------------------------------------------------------- #
# Write tool (sends to the car) — dry-run by default
# --------------------------------------------------------------------------- #
@app.tool()
async def send_route_to_car(
    vin: str,
    destination_query: str | None = None,
    destination_latitude: float | None = None,
    destination_longitude: float | None = None,
    start_latitude: float | None = None,
    start_longitude: float | None = None,
    current_soc: int | None = None,
    min_charge_at_destination: int = 10,
    min_charge_at_charging_stops: int = 10,
    destination_resolver: str = "auto",
    confirm: bool = False,
) -> dict[str, Any]:
    """Send a planned EV route to the car's navigation (ROUTE_CALCULATE -> GUIDANCE_START).

    THIS WRITES TO THE REAL CAR. It is dry-run by default: with confirm=false it
    resolves the destination, runs ROUTE_CALCULATE, builds the GUIDANCE_START
    payload and returns a summary WITHOUT sending GUIDANCE_START. Review the
    summary, then call again with confirm=true to actually send.

    Give the destination as either destination_query (a place name/address, which
    is geocoded) or destination_latitude+destination_longitude (resolved to
    address tokens). The final destination must be address-resolved or
    GUIDANCE_START fails with 424; charging stops come from ROUTE_CALCULATE and
    are resolved automatically. `destination_resolver` is auto/porsche/nominatim
    for the coordinate case (see resolve_destination).
    """
    if not destination_query and (destination_latitude is None or destination_longitude is None):
        return {"error": "pass destination_query, or destination_latitude+destination_longitude"}

    conn, account = await acquire()
    try:
        # 1) Resolve the destination (needs full address tokens for GUIDANCE_START).
        dest = await _resolve(
            conn,
            query=destination_query,
            latitude=destination_latitude,
            longitude=destination_longitude,
            method=destination_resolver,
        )
        if "error" in dest:
            return dest
        if not guidance.is_address_resolved(dest):
            return {
                "error": "destination address could not be resolved well enough for "
                "GUIDANCE_START (would 424). Try a more specific destination_query, "
                "or destination_resolver='nominatim'.",
                "resolved": dest,
            }

        vehicle = await _get_vehicle(account, vin)
        await vehicle.get_stored_overview()
        start = (
            {"latitude": start_latitude, "longitude": start_longitude}
            if start_latitude is not None and start_longitude is not None
            else _current_location(vehicle)
        )
        if start is None:
            return {"error": "no start location: pass start_latitude/longitude or ensure the car reports GPS"}
        soc = current_soc if current_soc is not None else _current_soc(vehicle)

        # 2) ROUTE_CALCULATE (always runs; it is a read/plan, not a car write).
        rc_payload = route.build_payload(
            vin,
            start,
            {"latitude": dest["latitude"], "longitude": dest["longitude"]},
            current_soc=soc,
            min_charge_at_destination=min_charge_at_destination,
            min_charge_at_charging_stops=min_charge_at_charging_stops,
        )
        try:
            rc_resp = await client.send_command(conn, vin, "ROUTE_CALCULATE", rc_payload)
        except client.ApiError as exc:
            return {"error": "ROUTE_CALCULATE failed", "status": exc.status, "body": exc.body}

        stops = route.parse_charging_stops(rc_resp)
        summary = route.route_summary(rc_resp)

        # 3) Build the GUIDANCE_START payload (charging POIs + final destination).
        gs_payload = guidance.build_payload(
            stops,
            dest,
            min_charge_at_destination=min_charge_at_destination,
            min_charge_at_charging_stops=min_charge_at_charging_stops,
        )

        plan = {
            "vin_masked": mask_vin(vin),
            "start": start,
            "current_soc": soc,
            "destination": {
                "name": dest["tokens"].get("name"),
                "latitude": dest["latitude"],
                "longitude": dest["longitude"],
                "address": dest.get("display_name"),
                # What GUIDANCE_START will actually carry, so the dry run can be
                # reviewed (porsche_poi tokens are the nearest charger's street).
                "source": dest.get("source"),
                "tokens": dest.get("tokens"),
                **({"nearest_poi": dest["nearest_poi"]} if dest.get("nearest_poi") else {}),
            },
            "route_summary": summary,
            "charging_stops": [
                {"name": s["name"], "operator": s["operator"], "power_kw": s["power_kw"],
                 "target_soc": s["target_soc"]}
                for s in stops
            ],
            "guidance_destination_count": len(gs_payload["guidanceDestinations"]),
        }

        if not confirm:
            plan["dry_run"] = True
            plan["note"] = (
                "Dry run: ROUTE_CALCULATE ran, GUIDANCE_START was NOT sent. "
                "Review this plan, then call again with confirm=true to send it to the car."
            )
            return plan

        # 4) GUIDANCE_START — the real write to the car.
        try:
            gs_resp = await client.send_command(conn, vin, "GUIDANCE_START", gs_payload)
        except client.ApiError as exc:
            return {"error": "GUIDANCE_START failed", "status": exc.status, "body": exc.body, "plan": plan}

        plan["dry_run"] = False
        plan["result"] = (gs_resp.get("status") or {}).get("result")
        plan["sent"] = True
        return plan
    finally:
        await release()


def main() -> None:
    """Run the server.

    Transport is chosen by MCP_TRANSPORT (default "stdio"), so the stdio behaviour
    used by local MCP clients is unchanged. Set MCP_TRANSPORT=streamable-http to
    serve over HTTP (e.g. on Cloud Run): it binds 0.0.0.0:$PORT at path /mcp and
    runs stateless (no sticky sessions), which suits a scale-to-zero service.
    """
    import os

    transport = os.environ.get("MCP_TRANSPORT", "stdio")
    if transport in ("http", "streamable-http"):
        app.run(
            "streamable-http",
            host=os.environ.get("HOST", "0.0.0.0"),  # noqa: S104 - Cloud Run requires 0.0.0.0
            port=int(os.environ.get("PORT", "8080")),
            streamable_http_path=os.environ.get("MCP_PATH", "/mcp"),
            stateless_http=True,
        )
    else:
        app.run("stdio")


if __name__ == "__main__":
    main()
