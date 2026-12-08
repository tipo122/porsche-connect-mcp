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


async def _check_token_writeback() -> None:
    """Token write-back, end to end through the library's real refresh path.

    A fake identity server rotates the refresh token on refresh; we check the
    rotated token is persisted, unchanged tokens are not re-saved, a broken
    token is never saved, and the connection/HTTP client is reused across calls.
    """
    import json
    import tempfile
    import time
    from pathlib import Path

    import httpx
    from pyporscheconnectapi.connection import Connection

    from . import session as S

    refresh_calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/oauth/token":
            form = dict(x.split("=", 1) for x in req.content.decode().split("&"))
            refresh_calls.append(form["refresh_token"])
            n = len(refresh_calls)
            return httpx.Response(200, json={
                "access_token": f"AT{n}", "refresh_token": f"RT{n}", "expires_in": 3600,
            })
        if req.url.path.endswith("/connect/v1/vehicles"):
            assert req.headers["Authorization"].startswith("Bearer AT"), req.headers
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "porsche.session"
        expired = {"access_token": "AT0", "refresh_token": "RT0", "expires_at": int(time.time()) - 10}
        path.write_text(json.dumps(expired))
        sess = S.PorscheSession(S.FileTokenStore(path))
        # Inject the fake transport into the session's own client.
        sess._conn = Connection(token=json.loads(path.read_text()),
                                async_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        sess._saved = S._fingerprint(sess._conn.token)

        # Call 1: expired -> library refreshes with RT0 -> rotated RT1 must be persisted.
        conn = await sess.connection()
        await conn.get("/connect/v1/vehicles")
        await sess.persist_if_changed()
        stored = json.loads(path.read_text())
        assert refresh_calls == ["RT0"], refresh_calls
        assert stored["refresh_token"] == "RT1" and stored["access_token"] == "AT1", stored
        assert (path.stat().st_mode & 0o777) == 0o600, oct(path.stat().st_mode)

        # Call 2: token still valid -> no refresh, same connection, no re-save.
        mtime = path.stat().st_mtime_ns
        conn2 = await sess.connection()
        assert conn2 is conn and not conn.asyncClient.is_closed
        await conn2.get("/connect/v1/vehicles")
        await sess.persist_if_changed()
        assert refresh_calls == ["RT0"] and path.stat().st_mtime_ns == mtime

        # Broken token (refresh failed): never saved, cache dropped.
        conn.token["access_token"] = None
        await sess.persist_if_changed()
        assert json.loads(path.read_text())["refresh_token"] == "RT1"
        assert sess._conn is None

    # The library's default client is shared and closed by Connection.close();
    # our session must not use it.
    lib_default = Connection(token={}).asyncClient
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "porsche.session"
        p.write_text(json.dumps({"access_token": "a", "refresh_token": "r", "expires_at": 9_999_999_999}))
        c = await S.PorscheSession(S.FileTokenStore(p)).connection()
        assert c.asyncClient is not lib_default


async def _check_secret_manager_store() -> None:
    """SecretManagerTokenStore against a fake metadata server + Secret Manager API."""
    import base64
    import json

    import httpx

    from .session import SecretManagerTokenStore

    versions = {1: "ENABLED", 2: "ENABLED", 3: "ENABLED"}
    payloads = {3: {"refresh_token": "RT3"}}
    destroyed = []
    res = "projects/p/secrets/porsche-session"

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if "metadata.google.internal" in url:
            assert req.headers["Metadata-Flavor"] == "Google"
            return httpx.Response(200, json={"access_token": "gtok", "expires_in": 3600})
        assert req.headers["Authorization"] == "Bearer gtok"
        if url.endswith("/versions/latest:access"):
            data = base64.b64encode(json.dumps(payloads[max(payloads)]).encode()).decode()
            return httpx.Response(200, json={"payload": {"data": data}})
        if url.endswith(":addVersion"):
            n = max(versions) + 1
            versions[n] = "ENABLED"
            payloads[n] = json.loads(base64.b64decode(json.loads(req.content)["payload"]["data"]))
            return httpx.Response(200, json={"name": f"{res}/versions/{n}"})
        if req.url.path.endswith("/versions") and req.method == "GET":
            vs = [{"name": f"{res}/versions/{n}"} for n, s in versions.items() if s == "ENABLED"]
            return httpx.Response(200, json={"versions": vs})
        if url.endswith(":destroy"):
            n = int(req.url.path.split("/")[-1].split(":")[0])
            versions[n] = "DESTROYED"
            destroyed.append(n)
            return httpx.Response(200, json={})
        return httpx.Response(404, text=url)

    store = SecretManagerTokenStore(res, client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    assert (await store.load()) == {"refresh_token": "RT3"}
    await store.save({"refresh_token": "RT4"})
    assert payloads[4] == {"refresh_token": "RT4"}
    assert sorted(destroyed) == [1, 2], destroyed  # keep newest 2 (3, 4)
    assert (await store.load()) == {"refresh_token": "RT4"}


async def _check_live_findings() -> None:
    """Regressions found against the live API (2026-12-07)."""
    from . import client
    from .server import _summarize_capabilities

    # pois/search rejects `orderByDistance` with 400 10_00: never send it.
    sent: list[dict] = []

    class FakeConn:
        async def post(self, url, json=None):
            sent.append(json)
            return {"pois": [
                {"name": "far", "location": {"position": {"lat": 1.0, "lon": 1.0},
                                             "address": {"city": "Far"}}},
                {"name": "near", "location": {"position": {"lat": 0.001, "lon": 0.0},
                                              "address": {"city": "Near", "street": "S",
                                                          "zipcode": "1", "country_code": "us"}}},
            ]}

    r = await client.nearest_poi_address(FakeConn(), 0.0, 0.0)
    assert "orderByDistance" not in sent[0]["perimeter"], sent[0]
    assert r["tokens"]["city"] == "Near" and r["tokens"]["countryCode"] == "US", r

    # vehicle_status must not echo the raw capabilities (full VIN, measurements).
    raw = {
        "vin": "FULLVIN", "measurements": [{"key": "DEPARTURES", "value": {"x": 1}}],
        "commands": [
            {"key": "ROUTE_CALCULATE", "status": {"isEnabled": True},
             "metadata": {"plugTypes": ["DC"]}},
            {"key": "POI_SEND_TO_CAR", "status": {"isEnabled": False, "cause": "NOT_SUPPORTED"}},
            {"key": "LOCK", "status": {"isEnabled": True}},
        ],
    }
    summ = _summarize_capabilities(raw)
    assert "FULLVIN" not in repr(summ) and "DEPARTURES" not in repr(summ), summ
    assert summ["route_commands"]["ROUTE_CALCULATE"] == {"enabled": True, "plugTypes": ["DC"]}
    assert summ["route_commands"]["POI_SEND_TO_CAR"]["cause"] == "NOT_SUPPORTED"
    assert summ["enabled_commands"] == ["LOCK", "ROUTE_CALCULATE"]


def main() -> None:
    try:
        names = asyncio.run(_check_tools())
        _check_builders()
        asyncio.run(_check_token_writeback())
        asyncio.run(_check_secret_manager_store())
        asyncio.run(_check_live_findings())
    except Exception as exc:  # noqa: BLE001
        import traceback

        traceback.print_exc()
        print(f"SELFTEST FAILED: {exc!r}")
        sys.exit(1)
    print("SELFTEST OK")
    print("tools:", ", ".join(names))


if __name__ == "__main__":
    main()
