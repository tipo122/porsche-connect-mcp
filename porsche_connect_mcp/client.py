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
