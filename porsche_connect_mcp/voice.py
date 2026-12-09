"""Short, read-aloud summaries for voice clients (e.g. Claude voice mode in CarPlay).

Each tool puts one `speech` string first in its result: distance, total time,
arrival time, each charging stop (where, how long, to what %), arrival SoC.
No IDs, no coordinates. Language: SPEECH_LANG=ja (default) or en.
"""
from __future__ import annotations

import os
from datetime import datetime
from typing import Any


def _lang() -> str:
    return "en" if os.environ.get("SPEECH_LANG", "ja").lower().startswith("en") else "ja"


def _km(m: float | None) -> str | None:
    if m is None:
        return None
    km = m / 1000
    return f"{km:.0f} km" if km >= 10 else f"{km:.1f} km"


def _duration(s: float | None, lang: str) -> str | None:
    if s is None:
        return None
    mins = int(round(s / 60))
    h, m = divmod(mins, 60)
    if lang == "en":
        return f"{h} h {m} min" if h else f"{m} min"
    return f"{h}時間{m}分" if h else f"{m}分"


def _clock(iso: str | None) -> str | None:
    """'2026-01-02T14:05:00+01:00' -> '14:05' (the API gives local time with offset)."""
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso).strftime("%H:%M")
    except ValueError:
        return None


def _stop_place(stop: dict[str, Any]) -> str:
    city = (stop.get("address") or {}).get("city")
    op = stop.get("operator") or stop.get("name") or "charger"
    return f"{op} ({city})" if city else op


def route_speech(
    summary: dict[str, Any],
    stops: list[dict[str, Any]],
    *,
    destination: str | None = None,
    via: list[str] | None = None,
) -> str:
    lang = _lang()
    via = [v for v in (via or []) if v]
    dist = _km(summary.get("length_m"))
    total = _duration(summary.get("travel_time_s"), lang)
    arrive = _clock(summary.get("arrival_time"))
    arr_soc = summary.get("arrival_soc")
    parts: list[str] = []
    if lang == "en":
        head = f"To {destination}" if destination else ""
        if via:
            head += (" via " if head else "Via ") + ", ".join(via)
        head += ": " if head else ""
        head += ", ".join(x for x in (dist, f"about {total} including charging" if total else None,
                                      f"arriving around {arrive}" if arrive else None) if x)
        parts.append(head + ".")
        if stops:
            parts.append(f"{len(stops)} charging stop{'s' if len(stops) > 1 else ''}:")
            for i, s in enumerate(stops, 1):
                mins = _duration(s.get("charging_time_s"), lang)
                kw = f", {int(s['power_kw'])} kW" if s.get("power_kw") else ""
                parts.append(f"{i}) {_stop_place(s)}, {mins or '?'} to {s.get('target_soc')}%{kw}.")
        else:
            parts.append("No charging stop needed.")
        if arr_soc is not None:
            parts.append(f"Battery at arrival {arr_soc}%.")
        return " ".join(parts)

    head = f"{'、'.join(via)}を経由して" if via else ""
    head += f"{destination}まで" if destination else ""
    head += "、".join(x for x in (dist, f"充電込みで約{total}" if total else None,
                                 f"到着は{arrive}ごろ" if arrive else None) if x)
    parts.append(head + "。")
    if stops:
        parts.append(f"充電は{len(stops)}回。")
        for i, s in enumerate(stops, 1):
            mins = _duration(s.get("charging_time_s"), lang)
            kw = f"、{int(s['power_kw'])}kW" if s.get("power_kw") else ""
            parts.append(f"{i}回目は{_stop_place(s)}で約{mins or '?'}、{s.get('target_soc')}%まで{kw}。")
    else:
        parts.append("途中の充電は不要。")
    if arr_soc is not None:
        parts.append(f"到着時の残量は{arr_soc}%。")
    return "".join(parts)


def dry_run_speech(route: str, destination_line: str) -> str:
    if _lang() == "en":
        return (f"{route} Destination: {destination_line}. Not sent to the car yet. "
                "Say yes if you want me to send it.")
    return f"{route}目的地は{destination_line}。まだ車には送っていません。送ってよければ「送って」と言ってください。"


def sent_speech(destination_line: str) -> str:
    if _lang() == "en":
        return f"Sent the route to {destination_line} to the car's navigation."
    return f"{destination_line}へのルートを車のナビに送りました。"


def status_speech(status: dict[str, Any]) -> str:
    lang = _lang()
    model = status.get("model") or ""
    soc = status.get("battery_percent")
    rng = status.get("electric_range_km") or status.get("remaining_range_km")
    connected = status.get("connected")
    if lang == "en":
        bits = [f"battery {soc}%" if soc is not None else None,
                f"range about {rng} km" if rng is not None else None,
                None if connected else "the car is offline, values may be stale"]
        return f"{model}: " + ", ".join(b for b in bits if b) + "."
    bits = [f"バッテリー{soc}%" if soc is not None else None,
            f"航続距離は約{rng}km" if rng is not None else None,
            None if connected else "車がオフラインのため値が古い可能性あり"]
    return f"{model}、" + "、".join(b for b in bits if b) + "。"
