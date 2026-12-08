"""Google Places (New) Text Search adapter: the same provider the official app uses.

The official app resolves place names with Google Places (FINDINGS.md §9.2), using
a key embedded in the app. We never use that key: each self-hoster brings their
own key (env GOOGLE_PLACES_API_KEY, restricted to places.googleapis.com). When no
key is set, callers fall back to Nominatim (geocode.py).

Google returns a structured address, including Japanese block addresses that
OpenStreetMap often lacks, and the establishment's own name (e.g. a hotel), so
the destination reaches the car with its real name and full address tokens.
"""
from __future__ import annotations

import os
import re
import unicodedata
from typing import Any

import httpx

_URL = "https://places.googleapis.com/v1/places:searchText"
_FIELDS = ",".join(
    f"places.{f}" for f in ("id", "displayName", "formattedAddress", "location", "addressComponents", "types")
)
_NUMERIC = re.compile(r"^[0-9]+([-‐−][0-9]+)*$")


def api_key() -> str:
    return os.environ.get("GOOGLE_PLACES_API_KEY", "").strip()


def enabled() -> bool:
    return bool(api_key())


def _language() -> str | None:
    # Names/addresses in the driver's language (e.g. a hotel's Japanese name).
    lang = os.environ.get("PLACES_LANGUAGE") or os.environ.get("SPEECH_LANG") or "ja"
    return lang.strip() or None


def _norm(text: str) -> str:
    return unicodedata.normalize("NFKC", text or "").strip()


def address_tokens(components: list[dict[str, Any]]) -> dict[str, Any]:
    """Map Places `addressComponents` to GUIDANCE_START token fields.

    Western addresses have `route` + `street_number`. Japanese ones have no
    route: the town (sublocality, e.g. 紀尾井町 / 丸の内1丁目) becomes the street
    and the numeric block parts (sublocality_level_3..5 + premise + subpremise)
    become the house number, e.g. 紀尾井町 + "4-1".
    """
    by_type: dict[str, dict[str, Any]] = {}
    for c in components:
        for t in c.get("types", []):
            by_type.setdefault(t, c)

    def long(t: str) -> str:
        return _norm(by_type.get(t, {}).get("longText", ""))

    def short(t: str) -> str:
        return _norm(by_type.get(t, {}).get("shortText", ""))

    street = long("route")
    house = long("street_number")
    if not street:
        street_parts: list[str] = []
        number_parts: list[str] = []
        for t in (
            "sublocality_level_1", "sublocality_level_2", "sublocality_level_3",
            "sublocality_level_4", "sublocality_level_5", "premise", "subpremise",
        ):
            v = long(t)
            if not v:
                continue
            (number_parts if _NUMERIC.match(v) else street_parts).append(v)
        street = "".join(street_parts)
        house = house or "-".join(number_parts)
    elif not house:
        house = long("premise")

    city = long("locality") or long("postal_town") or long("administrative_area_level_2")
    return {
        "name": None,
        "city": city,
        "street": street,
        "houseNumber": house,
        "postCode": long("postal_code"),
        "state": long("administrative_area_level_1"),
        "country": long("country"),
        "countryCode": short("country").upper(),
    }


async def search(
    query: str,
    *,
    limit: int = 1,
    bias: tuple[float, float] | None = None,
    client: httpx.AsyncClient | None = None,
) -> list[dict[str, Any]]:
    """Text-search a place name/address. Returns resolved dicts (source=google_places)."""
    key = api_key()
    if not key:
        raise RuntimeError("GOOGLE_PLACES_API_KEY is not set")
    body: dict[str, Any] = {"textQuery": query, "maxResultCount": max(1, min(limit, 5))}
    lang = _language()
    if lang:
        body["languageCode"] = lang
    if bias:
        body["locationBias"] = {
            "circle": {"center": {"latitude": bias[0], "longitude": bias[1]}, "radius": 50000.0}
        }
    headers = {"X-Goog-Api-Key": key, "X-Goog-FieldMask": _FIELDS}
    own = client is None
    c = client or httpx.AsyncClient(timeout=20.0)
    try:
        resp = await c.post(_URL, json=body, headers=headers)
    finally:
        if own:
            await c.aclose()
    if resp.status_code != 200:
        # Never echo the key; the error body does not contain it.
        raise RuntimeError(f"Places HTTP {resp.status_code}: {resp.text[:300]}")
    out = []
    for p in resp.json().get("places", []):
        loc = p.get("location") or {}
        if "latitude" not in loc:
            continue
        tokens = address_tokens(p.get("addressComponents", []))
        tokens["name"] = (p.get("displayName") or {}).get("text") or query
        out.append(
            {
                "latitude": float(loc["latitude"]),
                "longitude": float(loc["longitude"]),
                "display_name": p.get("formattedAddress"),
                "tokens": tokens,
                "place_types": p.get("types", [])[:3],
                "source": "google_places",
                "attribution": "Google Maps",
            }
        )
    return out
