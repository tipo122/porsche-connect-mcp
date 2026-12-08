"""Thin wrappers over the Porsche Connect "new" API (api.ppa.porsche.com/app).

All vehicle commands share one endpoint:
    POST /connect/v1/vehicles/{VIN}/commands   body {"key": <CMD>, "payload": {...}}

We route everything through pyporscheconnectapi's Connection so the OAuth token
is refreshed automatically and the correct headers/base URL are applied. On HTTP
errors the library raises PorscheExceptionError carrying the status and response
body; we convert that into a structured dict so the MCP layer can show the real
backend error (e.g. ROUTE_CALCULATE 400 `45F01`, GUIDANCE_START 424).
"""
from __future__ import annotations

import math
from typing import Any

from pyporscheconnectapi.connection import Connection
from pyporscheconnectapi.exceptions import PorscheExceptionError


class ApiError(Exception):
    def __init__(self, status: int | None, body: str | None, url: str | None = None):
        self.status = status
        self.body = body
        self.url = url
        super().__init__(f"HTTP {status}: {body}")


def _wrap(exc: PorscheExceptionError) -> ApiError:
    code = getattr(exc, "code", None)
    body = getattr(exc, "response_body", None) or getattr(exc, "message", None)
    url = getattr(exc, "request_url", None)
    return ApiError(code if isinstance(code, int) else None, body, url)


async def send_command(conn: Connection, vin: str, key: str, payload: dict[str, Any]) -> dict:
    """POST a single vehicle command. Returns the parsed JSON response.

    Raises ApiError on a 4xx/5xx so callers can report status + body.
    """
    envelope = {"key": key, "payload": payload}
    try:
        return await conn.post(f"/connect/v1/vehicles/{vin}/commands", json=envelope)
    except PorscheExceptionError as exc:
        raise _wrap(exc) from exc


async def poi_search(conn: Connection, body: dict[str, Any]) -> dict:
    """POST to the charging POI search endpoint (read-only).

    body is a PoiManagementGeoQueryBody: one of {perimeter, path, boundingBox,
    address}. Returns the parsed {"pois": [...], "paging": {...}} response.
    """
    try:
        return await conn.post("/poi-search/poi-api-porsche/v1/pois/search", json=body)
    except PorscheExceptionError as exc:
        raise _wrap(exc) from exc


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def _poi_address_tokens(address: dict[str, Any]) -> dict[str, Any]:
    """Map a POI `location.address` object to GUIDANCE_START token fields.

    The poi-api returns a full structured address per POI (verified live):
    {country_code, street, number, zipcode, city, city_district, state,
    state_code, country}. (name is filled by the caller.)
    """
    return {
        "name": None,
        "city": address.get("city") or address.get("city_district") or "",
        "street": address.get("street") or "",
        "houseNumber": str(address.get("number") or "") if address.get("number") else "",
        "postCode": address.get("zipcode") or "",
        "state": address.get("state") or "",
        "country": address.get("country") or "",
        "countryCode": (address.get("country_code") or "").upper(),
    }


async def nearest_poi_address(
    conn: Connection, lat: float, lon: float, *, radius_m: int = 1500
) -> dict[str, Any] | None:
    """Resolve coordinates to address tokens using Porsche's charging-POI DB.

    Does a perimeter search, picks the geographically nearest POI and returns its
    structured address mapped to GUIDANCE_START tokens. city/state/zipcode/
    country are the POI's municipality (good); street/houseNumber are the nearest
    POI's own (approximate). Returns None if no POI is within radius.

    Note: these are charging POIs, so this gives the right *municipality* for any
    coordinate but not the exact building street number — use the external
    geocoder when house-number precision matters.
    """
    # No `orderByDistance`: the live API rejects it with HTTP 400 errorCode 10_00
    # (verified 2026-12-07) despite the schema listing it. We sort locally below.
    body = {"perimeter": {"center": {"lat": lat, "lon": lon}, "radius": radius_m}}
    data = await poi_search(conn, body)
    pois = data.get("pois", []) if isinstance(data, dict) else []
    if not pois:
        return None
    best = None
    best_d = None
    for p in pois:
        pos = (p.get("location") or {}).get("position", {})
        plat, plon = pos.get("lat"), pos.get("lon")
        if plat is None or plon is None:
            continue
        d = _haversine_m(lat, lon, plat, plon)
        if best_d is None or d < best_d:
            best, best_d = p, d
    if best is None:
        return None
    address = (best.get("location") or {}).get("address") or {}
    if not address:
        return None
    tokens = _poi_address_tokens(address)
    return {
        "latitude": lat,
        "longitude": lon,
        "display_name": None,
        "tokens": tokens,
        "source": "porsche_poi",
        "nearest_poi": {"name": best.get("name"), "distance_m": round(best_d or 0)},
    }
