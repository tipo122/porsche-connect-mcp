"""Offline self-check: imports, tool registration, payload builders.

Runs without a session file or network. Used by `make test`:
    docker compose exec -T dev python -m porsche_connect_mcp.selftest
Exits non-zero on failure.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys

EXPECTED_TOOLS = {
    "list_vehicles",
    "vehicle_status",
    "calculate_route",
    "search_charging",
    "resolve_destination",
    "send_route_to_car",
    "vehicle_details",
    "set_climate",
    "set_charging",
    "lock_car",
    "honk_flash",
}
READ_ONLY_TOOLS = {
    "list_vehicles", "vehicle_status", "calculate_route", "search_charging",
    "resolve_destination", "vehicle_details",
}
# Writes that need a dry run + explicit yes. set_climate writes too, but is
# sent at once (harmless, reversible), so it is not marked destructive.
DESTRUCTIVE_TOOLS = {"send_route_to_car", "set_charging", "lock_car", "honk_flash"}


async def _check_tools() -> list[str]:
    from .server import app

    tools = await app.list_tools()
    names = {t.name for t in tools}
    missing = EXPECTED_TOOLS - names
    if missing:
        raise AssertionError(f"missing tools: {sorted(missing)}")
    # Every tool carries a title and annotations; only the car-writing tool is
    # destructive, everything else is read-only.
    for t in tools:
        a = t.annotations
        assert t.title and a is not None and a.title, f"{t.name}: missing title/annotations"
        if t.name in READ_ONLY_TOOLS:
            assert a.read_only_hint is True and a.destructive_hint is False, t.name
        else:
            assert a.read_only_hint is False, t.name
            assert a.destructive_hint is (t.name in DESTRUCTIVE_TOOLS), t.name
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

    # Stopovers: ROUTE_CALCULATE carries them like the app's "Add stopover", and
    # GUIDANCE_START interleaves them with chargers in the order of the legs.
    rc = route.build_payload(
        "VIN", {"latitude": 0, "longitude": 0}, {"latitude": 1, "longitude": 1}, current_soc=55,
        stopovers=[{"latitude": 0.5, "longitude": 0.5}],
    )
    wp = rc["additionalWaypoints"]
    assert len(wp) == 1 and wp[0]["waypointType"] == "stopover" and wp[0]["waypoint"]["latitude"] == 0.5
    assert "additionalWaypoints" not in route.build_payload(
        "VIN", {"latitude": 0, "longitude": 0}, {"latitude": 1, "longitude": 1}, current_soc=55)
    resp = {"data": {"routes": [{"legs": [
        {"summary": {}}, {"summary": {"chargingInformationAtEndOfLeg": {"x": 1}}}, {"summary": {}},
    ]}]}}
    assert route.leg_sequence(resp) == ["stopover", "charging"]
    via = dict(dest, tokens=dict(dest["tokens"], name="Via"))
    gs = guidance.build_payload(stops, dest, stopovers=[via], sequence=route.leg_sequence(resp))
    kinds = [g["destination"]["entryType"] for g in gs["guidanceDestinations"]]
    assert kinds == ["OFFROAD_LOCATION", "POI", "OFFROAD_LOCATION"], kinds
    assert gs["guidanceDestinations"][0]["destination"]["tokens"]["name"] == ["Via"]
    try:
        guidance.build_payload(stops, dest, stopovers=[via], sequence=["charging"])
        raise AssertionError("mismatched legs must be refused")
    except ValueError:
        pass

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


_OAUTH_ENV = {
    "PUBLIC_URL": "https://mcp.example.test",
    "OAUTH_SIGNING_KEY": "k" * 48,
    "OWNER_PASSPHRASE": "correct horse battery staple",
}


async def _oauth_flow() -> None:
    """Full connector flow against the real app (run in a subprocess with _OAUTH_ENV).

    discovery -> 401 challenge -> DCR (redirect allowlist) -> authorize -> owner
    login (wrong / right passphrase) -> token (PKCE) -> authenticated MCP call ->
    refresh; plus code reuse, wrong resource and lockout.
    """
    import base64
    import hashlib
    import secrets
    from urllib.parse import parse_qs, urlparse

    import httpx

    from .server import _oauth, app

    base = _OAUTH_ENV["PUBLIC_URL"]
    cb = "https://claude.ai/api/mcp/auth_callback"
    star = app.streamable_http_app(stateless_http=True, host="0.0.0.0")
    async with star.router.lifespan_context(star):
        t = httpx.ASGITransport(app=star)
        async with httpx.AsyncClient(transport=t, base_url=base) as c:
            init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-06-18", "capabilities": {},
                "clientInfo": {"name": "selftest", "version": "0"}}}
            mcp_headers = {"Accept": "application/json, text/event-stream"}

            # Unauthenticated -> 401 with resource_metadata pointer.
            r = await c.post("/mcp", json=init, headers=mcp_headers)
            assert r.status_code == 401, r.status_code
            assert "/.well-known/oauth-protected-resource/mcp" in r.headers["www-authenticate"], r.headers

            prm = (await c.get("/.well-known/oauth-protected-resource/mcp")).json()
            assert prm["resource"] == f"{base}/mcp", prm
            asm = (await c.get("/.well-known/oauth-authorization-server")).json()
            assert asm["code_challenge_methods_supported"] == ["S256"], asm
            assert asm["registration_endpoint"] == f"{base}/register", asm

            # DCR: foreign redirect refused, claude.ai callback accepted.
            reg = {"redirect_uris": ["https://evil.example/cb"], "client_name": "x",
                   "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"]}
            assert (await c.post("/register", json=reg)).status_code == 400
            reg["redirect_uris"] = [cb]
            reg["client_name"] = "Claude"
            r = await c.post("/register", json=reg)
            assert r.status_code == 201, r.text
            client = r.json()
            cid, csec = client["client_id"], client["client_secret"]
            assert cid.startswith("c.") and csec

            verifier = secrets.token_urlsafe(48)
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
            q = {"response_type": "code", "client_id": cid, "redirect_uri": cb, "state": "st1",
                 "code_challenge": challenge, "code_challenge_method": "S256", "resource": f"{base}/mcp"}

            # Wrong resource is refused.
            r = await c.get("/authorize", params={**q, "resource": "https://other.example/mcp"})
            assert r.status_code == 302 and "invalid_target" in r.headers["location"], r.headers

            r = await c.get("/authorize", params=q)
            assert r.status_code == 302, r.text
            login = urlparse(r.headers["location"])
            assert login.path == "/oauth/login"
            req = parse_qs(login.query)["req"][0]
            page = await c.get("/oauth/login", params={"req": req})
            assert page.status_code == 200 and "Claude" in page.text
            assert page.headers["cache-control"] == "no-store"

            bad = await c.post("/oauth/login", data={"req": req, "passphrase": "nope"})
            assert bad.status_code == 401 and "code=" not in bad.headers.get("location", "")
            ok = await c.post("/oauth/login", data={"req": req, "passphrase": _OAUTH_ENV["OWNER_PASSPHRASE"]})
            assert ok.status_code == 302, ok.text
            loc = urlparse(ok.headers["location"])
            assert f"{loc.scheme}://{loc.netloc}{loc.path}" == cb
            params = parse_qs(loc.query)
            assert params["state"] == ["st1"]
            code = params["code"][0]

            tok_req = {"grant_type": "authorization_code", "code": code, "redirect_uri": cb,
                       "code_verifier": "wrong" * 10, "client_id": cid, "client_secret": csec,
                       "resource": f"{base}/mcp"}
            assert (await c.post("/token", data=tok_req)).status_code == 400  # bad PKCE
            tok_req["code_verifier"] = verifier
            r = await c.post("/token", data=tok_req)
            assert r.status_code == 200, r.text
            tok = r.json()
            assert tok["token_type"].lower() == "bearer" and tok["refresh_token"]
            assert (await c.post("/token", data=tok_req)).status_code == 400  # code reuse

            # Wrong client secret is refused.
            assert (await c.post("/token", data={**tok_req, "client_secret": "x"})).status_code == 401

            r = await c.post("/mcp", json=init,
                             headers={**mcp_headers, "Authorization": f"Bearer {tok['access_token']}"})
            assert r.status_code == 200, (r.status_code, r.text[:300])
            assert "porsche-connect" in r.text

            # Forged / tampered access tokens are refused.
            bad_at = tok["access_token"][:-2] + ("AA" if not tok["access_token"].endswith("AA") else "BB")
            r = await c.post("/mcp", json=init, headers={**mcp_headers, "Authorization": f"Bearer {bad_at}"})
            assert r.status_code == 401

            r = await c.post("/token", data={"grant_type": "refresh_token", "refresh_token": tok["refresh_token"],
                                             "client_id": cid, "client_secret": csec})
            assert r.status_code == 200 and r.json()["access_token"], r.text

            assert (await c.get("/healthz")).text == "ok"

    # Lockout after repeated failures, even for the right passphrase.
    for _ in range(5):
        assert not _oauth.check_passphrase("wrong")
    assert not _oauth.check_passphrase(_OAUTH_ENV["OWNER_PASSPHRASE"])


async def _check_places() -> None:
    """Google Places adapter: address mapping (JP/DE), mocked search, resolver fallback."""
    import json
    import os

    import httpx

    from . import geocode, guidance, places, server

    def comp(types, long, short=None):
        return {"types": types, "longText": long, "shortText": short or long}

    jp = places.address_tokens([
        comp(["premise"], "１"), comp(["sublocality_level_4", "sublocality"], "４"),
        comp(["sublocality_level_2", "sublocality"], "紀尾井町"),
        comp(["locality", "political"], "千代田区"),
        comp(["administrative_area_level_1", "political"], "東京都"),
        comp(["country", "political"], "日本", "JP"), comp(["postal_code"], "102-8578"),
    ])
    assert jp["street"] == "紀尾井町" and jp["houseNumber"] == "4-1", jp
    assert jp["city"] == "千代田区" and jp["countryCode"] == "JP" and jp["postCode"] == "102-8578", jp
    chome = places.address_tokens([
        comp(["premise"], "９"), comp(["sublocality_level_3", "sublocality"], "１丁目"),
        comp(["sublocality_level_2", "sublocality"], "丸の内"),
        comp(["locality", "political"], "千代田区"), comp(["country", "political"], "日本", "JP"),
    ])
    assert chome["street"] == "丸の内1丁目" and chome["houseNumber"] == "9", chome
    de = places.address_tokens([
        comp(["street_number"], "2-6"), comp(["route"], "Promenadeplatz", "Promenadepl."),
        comp(["locality", "political"], "München"),
        comp(["administrative_area_level_1", "political"], "Bayern", "BY"),
        comp(["country", "political"], "Germany", "DE"), comp(["postal_code"], "80333"),
    ])
    assert de["street"] == "Promenadeplatz" and de["houseNumber"] == "2-6" and de["countryCode"] == "DE", de

    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["key"] = req.headers.get("X-Goog-Api-Key")
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, json={"places": [{
            "id": "x", "displayName": {"text": "Test Hotel"}, "formattedAddress": "addr",
            "location": {"latitude": 35.68, "longitude": 139.73}, "types": ["lodging"],
            "addressComponents": [
                comp(["sublocality_level_2", "sublocality"], "紀尾井町"),
                comp(["sublocality_level_4", "sublocality"], "4"), comp(["premise"], "1"),
                comp(["locality", "political"], "千代田区"),
                comp(["administrative_area_level_1", "political"], "東京都"),
                comp(["country", "political"], "日本", "JP"), comp(["postal_code"], "102-8578"),
            ],
        }]})

    os.environ["GOOGLE_PLACES_API_KEY"] = "test-key"
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            rows = await places.search("Test Hotel 東京", bias=(35.0, 139.0), client=c)
        assert seen["key"] == "test-key" and seen["body"]["textQuery"] == "Test Hotel 東京", seen
        assert seen["body"]["locationBias"]["circle"]["center"]["latitude"] == 35.0, seen
        r = rows[0]
        assert r["source"] == "google_places" and r["tokens"]["name"] == "Test Hotel", r
        assert guidance.is_address_resolved(r), r

        # Resolver: Places first; on failure fall back to Nominatim with a warning.
        orig_search, orig_forward = places.search, geocode.forward

        async def fake_places(query, **kw):
            return rows

        async def broken_places(query, **kw):
            raise RuntimeError("Places HTTP 403")

        async def fake_forward(query, limit=1):
            return [{"latitude": 1.0, "longitude": 2.0, "tokens": {"name": query}, "source": "nominatim"}]

        try:
            places.search, geocode.forward = fake_places, fake_forward
            got = await server._resolve(None, query="hotel")
            assert got["source"] == "google_places", got
            got = await server._resolve(None, query="hotel", method="nominatim")
            assert got["source"] == "nominatim", got
            places.search = broken_places
            got = await server._resolve(None, query="hotel")
            assert got["source"] == "nominatim" and "403" in got["warning"], got
            got = await server._resolve(None, query="hotel", method="google")
            assert "error" in got, got
        finally:
            places.search, geocode.forward = orig_search, orig_forward
    finally:
        os.environ.pop("GOOGLE_PLACES_API_KEY", None)
    async def no_key_forward(query, limit=1):
        return [{"latitude": 1.0, "longitude": 2.0, "tokens": {"name": query}, "source": "nominatim"}]
    orig_forward = geocode.forward
    try:
        geocode.forward = no_key_forward
        got = await server._resolve(None, query="hotel")
        assert got["source"] == "nominatim", got  # no key -> OpenStreetMap
    finally:
        geocode.forward = orig_forward


async def _check_controls() -> None:
    """Car controls: details never leak locations, climate validation, two-step actions."""
    from . import controls, server

    data = {
        "LOCK_STATE_VEHICLE": {"isLocked": False},
        "OPEN_STATE_WINDOW_FRONT_LEFT": {"isOpen": True},
        "OPEN_STATE_DOOR_FRONT_LEFT": {"isOpen": False},
        "HVAC_SUMMARY": {"status": "OFF", "targetTemperature": 294.65, "outdoorTemperature": 286.15,
                         "climateZonesEnabled": {"frontLeft": True, "frontRight": False}},
        "CHARGING_SUMMARY": {"status": "NOT_PLUGGED", "mode": "DIRECT", "targetSoC": 80},
        "CHARGING_SETTINGS": {"targetSoc": 80},
        "INSTRUMENT_CLUSTER_ALERTS": {"infos": [], "warnings": [], "criticals": []},
        "MAIN_SERVICE_TIME": {"days": 96}, "MAIN_SERVICE_RANGE": {"kilometers": 22048},
        "DEPARTURES": {"list": [{"id": 1, "isEnabled": False, "triggerDateTime": "2026-01-01T10:00:00",
                                 "circle": {"location": "SECRET_LAT,SECRET_LON", "radius": 250}}]},
        "GPS_LOCATION": {"location": "SECRET_LAT,SECRET_LON"},
    }
    os.environ["SPEECH_LANG"] = "ja"
    try:
        d = controls.details(data)
        assert "SECRET" not in json.dumps(d), "details leaked a stored location"
        assert d["locked"] is False and d["open"] == ["左前の窓"], d
        assert d["climate"]["target_c"] == 21.5 and d["climate"]["outdoor_c"] == 13.0, d
        sp = controls.details_speech(d)
        assert "施錠されていません" in sp and "左前の窓" in sp and "警告はありません" in sp, sp
        assert controls.ask_speech("lock", {}) == "車をロックします。送ってよいですか？"
    finally:
        os.environ.pop("SPEECH_LANG")

    cap = {"metadata": {"defaultTemperature": 294.65, "minTemperature": 289.15, "maxTemperature": 302.65,
                        "climateZonesAvailable": {"frontLeft": True, "frontRight": True,
                                                  "rearLeft": False, "rearRight": False}}}
    hvac = data["HVAC_SUMMARY"]
    plan = controls.climate_plan(cap, hvac, 22, None)
    assert plan["temperature_c"] == 22.0 and plan["front_left"] and not plan["front_right"], plan
    assert controls.climate_plan(cap, hvac, None, None)["temperature_c"] == 21.5
    assert "error" in controls.climate_plan(cap, hvac, 35, None)
    assert "error" in controls.climate_plan(cap, hvac, 22, ["rear_left"])
    assert "error" in controls.climate_plan(cap, hvac, 22, ["roof"])
    both = controls.climate_plan(cap, hvac, 20, ["front_left", "front_right"])
    assert both["front_right"] and both["target_temperature"] == 293.15, both

    vin = "TESTVIN0000000001"
    ask = await server.lock_car(vin)
    assert ask["sent"] is False and ask["action_token"], ask
    tok = ask["action_token"]
    assert server._check_action_token(tok, vin, "lock", {}) is None
    assert server._check_action_token(tok, "OTHERVIN000000001", "lock", {})
    assert server._check_action_token(tok, vin, "honk_flash", {"honk": True})
    assert "error" in await server.lock_car(vin, confirm=True)  # no token -> refused, nothing sent
    ch = await server.set_charging(vin, "set_target", target_percent=80)
    assert ch["sent"] is False
    assert server._check_action_token(ch["action_token"], vin, "charge_target", {"target_percent": 90})
    assert "error" in await server.set_charging(vin, "set_target", target_percent=10)
    assert "error" in await server.set_charging(vin, "unlock")
    hf = await server.honk_flash(vin, honk=True)
    assert hf["sent"] is False and "ホーン" in hf["speech"] or "horn" in hf["speech"], hf


def _check_oauth_subprocess() -> None:
    import os
    import subprocess

    env = {**os.environ, **_OAUTH_ENV, "MCP_TRANSPORT": "streamable-http"}
    r = subprocess.run([sys.executable, "-m", "porsche_connect_mcp.selftest", "--oauth-flow"],
                       env=env, capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        raise AssertionError("oauth flow failed:\n" + r.stdout[-3000:] + r.stderr[-3000:])


def _check_voice_and_plan_token() -> None:
    import os

    from . import voice
    from .server import _check_plan_token, _make_plan_token

    summary = {"length_m": 312400, "travel_time_s": 12300, "arrival_time": "2026-01-02T14:05:00+01:00",
               "arrival_soc": 12}
    stops = [{"operator": "OpCo", "name": "Long POI name", "address": {"city": "Town"},
              "power_kw": 300, "charging_time_s": 1080, "target_soc": 70, "uuid": "u-123",
              "latitude": 1.5, "longitude": 2.5}]
    os.environ["SPEECH_LANG"] = "ja"
    ja = voice.route_speech(summary, stops, destination="City Hall")
    assert "312 km" in ja and "3時間25分" in ja and "14:05" in ja and "18分" in ja and "70%" in ja, ja
    assert "u-123" not in ja and "1.5" not in ja
    assert "Hakoneを経由してCity Hallまで" in voice.route_speech(summary, stops, destination="City Hall",
                                                             via=["Hakone"])
    os.environ["SPEECH_LANG"] = "en"
    en = voice.route_speech(summary, [], destination="City Hall")
    assert "To City Hall via A, B:" in voice.route_speech(summary, [], destination="City Hall", via=["A", "B"])
    assert "No charging stop" in en and "arriving around 14:05" in en, en
    os.environ.pop("SPEECH_LANG")
    assert "55%" in voice.status_speech({"model": "M", "battery_percent": 55, "electric_range_km": 210,
                                         "connected": True})

    dest = {"latitude": 10.0, "longitude": 20.0}
    tok = _make_plan_token("VIN1", dest)
    assert _check_plan_token(tok, "VIN1", dest) is None
    assert _check_plan_token(None, "VIN1", dest)
    assert _check_plan_token(tok, "VIN2", dest)
    assert _check_plan_token(tok, "VIN1", {"latitude": 10.01, "longitude": 20.0})
    assert _check_plan_token(tok[:-3] + "xyz", "VIN1", dest)
    via = [{"latitude": 11.0, "longitude": 21.0}]
    tok = _make_plan_token("VIN1", dest, via)
    assert _check_plan_token(tok, "VIN1", dest, via) is None
    assert _check_plan_token(tok, "VIN1", dest)  # stopover dropped
    assert _check_plan_token(tok, "VIN1", dest, [{"latitude": 11.5, "longitude": 21.0}])


def main() -> None:
    if "--oauth-flow" in sys.argv:
        asyncio.run(_oauth_flow())
        print("OAUTH FLOW OK")
        return
    try:
        names = asyncio.run(_check_tools())
        _check_builders()
        asyncio.run(_check_token_writeback())
        asyncio.run(_check_secret_manager_store())
        asyncio.run(_check_live_findings())
        asyncio.run(_check_places())
        asyncio.run(_check_controls())
        _check_voice_and_plan_token()
        _check_oauth_subprocess()
    except Exception as exc:  # noqa: BLE001
        import traceback

        traceback.print_exc()
        print(f"SELFTEST FAILED: {exc!r}")
        sys.exit(1)
    print("SELFTEST OK")
    print("tools:", ", ".join(names))


if __name__ == "__main__":
    main()
