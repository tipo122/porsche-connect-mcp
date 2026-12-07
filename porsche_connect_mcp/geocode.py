"""External geocoder adapter.

Porsche's own API cannot do free-text geocoding or reverse geocoding
(place-name search is delegated to Google Places; see FINDINGS.md §9.2), yet
GUIDANCE_START requires the final destination to carry resolved address tokens
(city/street/houseNumber/postCode/state/country + countryCode) or it returns
424 Failed Dependency (§13.6). So the orchestrator resolves addresses with an
external geocoder.

Default backend: OpenStreetMap Nominatim. It is free and needs no key, but its
usage policy asks for a descriptive User-Agent and <=1 request/second. We keep
the User-Agent generic (no personal data) and do light rate limiting. Override
the endpoint with PORSCHE_GEOCODER_URL if you run your own Nominatim.
"""
from __future__ import annotations

import asyncio
import os
import time
from typing import Any

import httpx

_NOMINATIM = os.environ.get("PORSCHE_GEOCODER_URL", "https://nominatim.openstreetmap.org")
_USER_AGENT = os.environ.get("PORSCHE_GEOCODER_UA", "porsche-connect-mcp/0.1 (self-hosted)")
_MIN_INTERVAL = 1.1  # seconds between calls, per Nominatim usage policy

_last_call = 0.0
_lock = asyncio.Lock()


async def _throttle() -> None:
    global _last_call
    async with _lock:
        wait = _MIN_INTERVAL - (time.monotonic() - _last_call)
        if wait > 0:
            await asyncio.sleep(wait)
        _last_call = time.monotonic()


def _address_tokens(addr: dict[str, Any]) -> dict[str, Any]:
    """Map a Nominatim `address` object to GUIDANCE_START token fields."""
    city = (
        addr.get("city")
        or addr.get("town")
        or addr.get("village")
        or addr.get("municipality")
        or addr.get("hamlet")
        or ""
    )
    return {
        "name": None,  # filled by caller from the query / POI name
        "city": city,
        "street": addr.get("road") or "",
        "houseNumber": addr.get("house_number") or "",
        "postCode": addr.get("postcode") or "",
        "state": addr.get("state") or addr.get("region") or "",
        "country": addr.get("country") or "",
        "countryCode": (addr.get("country_code") or "").upper(),
    }


async def forward(query: str, *, limit: int = 1) -> list[dict[str, Any]]:
    """Geocode a place name / address to coordinates + address tokens."""
    await _throttle()
    params = {"q": query, "format": "jsonv2", "addressdetails": 1, "limit": limit}
    async with httpx.AsyncClient(headers={"User-Agent": _USER_AGENT}, timeout=20.0) as c:
        resp = await c.get(f"{_NOMINATIM}/search", params=params)
        resp.raise_for_status()
        rows = resp.json()
    out = []
    for r in rows:
        tokens = _address_tokens(r.get("address", {}))
        tokens["name"] = r.get("name") or query
        out.append(
            {
                "latitude": float(r["lat"]),
                "longitude": float(r["lon"]),
                "display_name": r.get("display_name"),
                "tokens": tokens,
                "source": "nominatim",
            }
        )
    return out


async def reverse(lat: float, lon: float) -> dict[str, Any]:
    """Reverse geocode coordinates to address tokens."""
    await _throttle()
    params = {"lat": lat, "lon": lon, "format": "jsonv2", "addressdetails": 1}
    async with httpx.AsyncClient(headers={"User-Agent": _USER_AGENT}, timeout=20.0) as c:
        resp = await c.get(f"{_NOMINATIM}/reverse", params=params)
        resp.raise_for_status()
        r = resp.json()
    tokens = _address_tokens(r.get("address", {}))
    tokens["name"] = r.get("name") or r.get("display_name", "").split(",")[0]
    return {
        "latitude": lat,
        "longitude": lon,
        "display_name": r.get("display_name"),
        "tokens": tokens,
        "source": "nominatim",
    }
