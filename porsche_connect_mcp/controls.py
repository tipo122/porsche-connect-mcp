"""Vehicle details (read-only) and remote controls: payload checks and voice text.

Pure helpers, no I/O, so they can be tested offline. The MCP tools in server.py
call the library's RemoteServices (pyporscheconnectapi) to send the commands.

Never returned: departure-timer geofence coordinates, raw capability documents,
the VIN. Temperatures from the API are in Kelvin; we speak Celsius.
"""
from __future__ import annotations

import os
from typing import Any

K = 273.15
ZONES = ("front_left", "front_right", "rear_left", "rear_right")
_ZONE_API = {"front_left": "frontLeft", "front_right": "frontRight",
             "rear_left": "rearLeft", "rear_right": "rearRight"}


def _lang() -> str:
    return "en" if os.environ.get("SPEECH_LANG", "ja").lower().startswith("en") else "ja"


def _c(kelvin: float | None) -> float | None:
    return None if kelvin is None else round(kelvin - K, 1)


def _m(data: dict[str, Any], key: str) -> dict[str, Any]:
    v = data.get(key)
    return v if isinstance(v, dict) else {}


_OPENINGS = {
    "DOOR_FRONT_LEFT": ("front left door", "運転席側前ドア"),
    "DOOR_FRONT_RIGHT": ("front right door", "助手席側前ドア"),
    "DOOR_REAR_LEFT": ("rear left door", "左後ドア"),
    "DOOR_REAR_RIGHT": ("rear right door", "右後ドア"),
    "LID_FRONT": ("front trunk", "フロントトランク"),
    "LID_REAR": ("rear trunk", "リアトランク"),
    "WINDOW_FRONT_LEFT": ("front left window", "左前の窓"),
    "WINDOW_FRONT_RIGHT": ("front right window", "右前の窓"),
    "WINDOW_REAR_LEFT": ("rear left window", "左後の窓"),
    "WINDOW_REAR_RIGHT": ("rear right window", "右後の窓"),
}


def details(data: dict[str, Any]) -> dict[str, Any]:
    """Pick the useful, non-sensitive measurements out of vehicle.data."""
    lang_idx = 0 if _lang() == "en" else 1
    open_items = [names[lang_idx] for key, names in _OPENINGS.items()
                  if _m(data, f"OPEN_STATE_{key}").get("isOpen")]
    hvac = _m(data, "HVAC_SUMMARY")
    zones = hvac.get("climateZonesEnabled") or {}
    charging = _m(data, "CHARGING_SUMMARY")
    rate = _m(data, "CHARGING_RATE")
    settings = _m(data, "CHARGING_SETTINGS")
    alerts = _m(data, "INSTRUMENT_CLUSTER_ALERTS")
    tires = {}
    for pos in ("FRONT_LEFT", "FRONT_RIGHT", "REAR_LEFT", "REAR_RIGHT"):
        t = _m(data, f"TIRE_PRESSURE_{pos}")
        if t.get("actualPressureBar") is not None:
            tires[pos.lower()] = {"bar": t.get("actualPressureBar"), "difference_bar": t.get("differenceBar")}
    departures = []
    for d in (_m(data, "DEPARTURES").get("list") or []):
        if isinstance(d, dict):  # the geofence `circle` is a stored location: never returned
            departures.append({
                "enabled": d.get("isEnabled"),
                "time": d.get("triggerDateTimeWithOffset") or d.get("triggerDateTime"),
                "climatisation": d.get("isClimatizationEnabled"),
                "charging": d.get("chargingOption"),
            })
    return {
        "locked": _m(data, "LOCK_STATE_VEHICLE").get("isLocked"),
        "open": open_items,
        "parking_brake_on": _m(data, "PARKING_BRAKE").get("isOn"),
        "parking_light_on": _m(data, "PARKING_LIGHT").get("isOn"),
        "climate": {
            "status": hvac.get("status"),
            "target_c": _c(hvac.get("targetTemperature")),
            "outdoor_c": _c(hvac.get("outdoorTemperature")),
            "zones": [z for z, api in _ZONE_API.items() if zones.get(api)],
        },
        "charging": {
            "status": charging.get("status"),
            "mode": charging.get("mode"),
            "target_percent": settings.get("targetSoc", charging.get("targetSoC")),
            "power_kw": rate.get("chargingPower"),
            "rate_km_per_h": rate.get("chargingRate-kph"),
            "target_time": charging.get("targetDateTimeWithOffset"),
            "direct_charging": _m(data, "DIRECT_CHARGING").get("status"),
        },
        "battery_percent": _m(data, "BATTERY_LEVEL").get("percent"),
        "range_km": _m(data, "E_RANGE").get("kilometers"),
        "mileage_km": _m(data, "MILEAGE").get("kilometers"),
        "service_due": {"km": _m(data, "MAIN_SERVICE_RANGE").get("kilometers"),
                        "days": _m(data, "MAIN_SERVICE_TIME").get("days")},
        "tires": tires,
        "warnings": {k: len(alerts.get(k) or []) for k in ("criticals", "warnings", "infos")},
        "warning_messages": [a for k in ("criticals", "warnings") for a in (alerts.get(k) or [])][:5],
        "departure_timers": departures,
        "software_update": _m(data, "OTA_UPDATE_DETAILS").get("updateState"),
    }


def details_speech(d: dict[str, Any]) -> str:
    en = _lang() == "en"
    cl, ch = d["climate"], d["charging"]
    bits: list[str | None] = []
    if en:
        bits.append("locked" if d["locked"] else ("UNLOCKED" if d["locked"] is False else None))
        bits.append(("open: " + ", ".join(d["open"])) if d["open"] else "all doors and windows closed")
        if cl.get("status") == "ON":
            bits.append(f"climate on at {cl['target_c']} °C")
        if cl.get("outdoor_c") is not None:
            bits.append(f"outside {cl['outdoor_c']:.0f} °C")
        if ch.get("status") == "CHARGING":
            bits.append(f"charging at {ch.get('power_kw')} kW to {ch.get('target_percent')}%")
        elif ch.get("status"):
            bits.append(f"charging: {ch['status'].lower().replace('_', ' ')}, target {ch.get('target_percent')}%")
        n = d["warnings"]["criticals"] + d["warnings"]["warnings"]
        bits.append(f"{n} warning(s) on the dash" if n else "no warnings")
        sd = d["service_due"]
        if sd.get("days") is not None:
            bits.append(f"service due in {sd['days']} days or {sd['km']} km")
        return ", ".join(b for b in bits if b).capitalize() + "."
    bits.append("施錠中" if d["locked"] else ("施錠されていません" if d["locked"] is False else None))
    bits.append(("開いている所: " + "・".join(d["open"])) if d["open"] else "ドアと窓はすべて閉まっています")
    if cl.get("status") == "ON":
        bits.append(f"エアコンは{cl['target_c']}度で作動中")
    if cl.get("outdoor_c") is not None:
        bits.append(f"外気温{cl['outdoor_c']:.0f}度")
    st = ch.get("status")
    if st == "CHARGING":
        bits.append(f"{ch.get('power_kw')}kWで{ch.get('target_percent')}%まで充電中")
    elif st == "NOT_PLUGGED":
        bits.append(f"充電ケーブルは未接続、充電目標{ch.get('target_percent')}%")
    elif st:
        bits.append(f"充電状態は{st}、目標{ch.get('target_percent')}%")
    n = d["warnings"]["criticals"] + d["warnings"]["warnings"]
    bits.append(f"警告が{n}件あります" if n else "警告はありません")
    sd = d["service_due"]
    if sd.get("days") is not None:
        bits.append(f"次の点検まで{sd['days']}日または{sd['km']}km")
    return "、".join(b for b in bits if b) + "。"


# ----------------------------------------------------------------------------- #
# Climate
# ----------------------------------------------------------------------------- #
def climate_plan(
    capability: dict[str, Any] | None,
    current_hvac: dict[str, Any] | None,
    temperature_c: float | None,
    zones: list[str] | None,
) -> dict[str, Any]:
    """Validate and build REMOTE_CLIMATIZER_START arguments. Returns {"error"} or kwargs."""
    md = (capability or {}).get("metadata") or {}
    available = md.get("climateZonesAvailable") or {}
    if temperature_c is None:
        k = (current_hvac or {}).get("targetTemperature") or md.get("defaultTemperature") or 293.15
    else:
        k = round(float(temperature_c) + K, 2)
    lo, hi = md.get("minTemperature"), md.get("maxTemperature")
    if lo is not None and hi is not None and not (lo - 0.01 <= k <= hi + 0.01):
        return {"error": f"temperature must be between {lo - K:.1f} and {hi - K:.1f} °C"}
    if zones is None:
        cur = (current_hvac or {}).get("climateZonesEnabled") or {}
        zones = [z for z, api in _ZONE_API.items() if cur.get(api)] or ["front_left"]
    bad = [z for z in zones if z not in _ZONE_API]
    if bad:
        return {"error": f"unknown zones {bad}; use {list(ZONES)}"}
    if available:
        missing = [z for z in zones if available.get(_ZONE_API[z]) is False]
        if missing:
            return {"error": f"this car has no climate zone {missing}"}
    return {
        "target_temperature": k,
        "front_left": "front_left" in zones,
        "front_right": "front_right" in zones,
        "rear_left": "rear_left" in zones,
        "rear_right": "rear_right" in zones,
        "temperature_c": round(k - K, 1),
        "zones": zones,
    }


def climate_speech(on: bool, plan: dict[str, Any] | None, ok: bool) -> str:
    en = _lang() == "en"
    if not ok:
        return "The car did not confirm the climate command." if en else "エアコンの操作を車が確認できませんでした。"
    if not on:
        return "Climate control stopped." if en else "エアコンを停止しました。"
    t = plan["temperature_c"] if plan else None
    return (f"Climate control started at {t} °C." if en else f"エアコンを{t}度で開始しました。")


# ----------------------------------------------------------------------------- #
# Confirmed actions (lock, honk/flash, charging)
# ----------------------------------------------------------------------------- #
def action_text(action: str, params: dict[str, Any]) -> str:
    en = _lang() == "en"
    if action == "lock":
        return "lock the car" if en else "車をロック"
    if action == "honk_flash":
        if params.get("honk"):
            return "honk the horn and flash the lights" if en else "ホーンを鳴らしてライトを点滅"
        return "flash the lights" if en else "ライトを点滅"
    if action == "charge_start":
        return "start charging now" if en else "今すぐ充電を開始"
    if action == "charge_stop":
        return "stop the immediate charge" if en else "即時充電を停止"
    if action == "charge_target":
        p = params.get("target_percent")
        return f"set the charge target to {p}%" if en else f"充電目標を{p}%に設定"
    return action


def ask_speech(action: str, params: dict[str, Any]) -> str:
    t = action_text(action, params)
    return (f"I will {t}. Shall I send it?" if _lang() == "en" else f"{t}します。送ってよいですか？")


def done_speech(action: str, params: dict[str, Any], ok: bool) -> str:
    t = action_text(action, params)
    if _lang() == "en":
        return f"Done: {t}." if ok else f"The car did not confirm: {t}."
    return f"{t}しました。" if ok else f"{t}を車が確認できませんでした。"
