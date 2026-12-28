"""From normalised inputs to the compact JSON consumed by the frontend."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from providers.base import VARS, HourlySeries
from . import daily, tips, timeline, wetness
from .errors import ScoringError
from .scoring import classify_mistral, score_rows
from .timeutil import H, floor_hour, iso, parse

SCHEMA_VERSION = 2
N_DAYS = 5


def _r(v, n=1):
    return None if v is None else round(v, n)


def _mean(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


def build_rows(region, fc, obs, scoring_cfg, now, lookback_h, horizon_h):
    start = floor_hour(now) - timedelta(hours=lookback_h)
    end = floor_hour(now) + timedelta(hours=horizon_h)
    if fc and fc.hours:
        end = min(end, parse(max(fc.hours)) + H)
    elif obs and obs.meta.get("last_complete_hour"):
        end = parse(obs.meta["last_complete_hour"]) + H
    rows = timeline.build(obs, fc, start, end)
    classify_mistral(rows, region.get("wind_regimes"))
    wetness.simulate(rows, scoring_cfg["wetness"], wind_regimes=region.get("wind_regimes"))
    score_rows(rows, "climbing", scoring_cfg, region["lat"], region["lon"], region.get("wind_regimes"))
    return rows


def _day_block(rows, idx, ref_idx, expected_hours, mode, mode_cfg, scfg, tz,
               all_windows, tips_cfg, now, region):
    dcfg = scfg["daily"]
    scores = [rows[i]["score"][mode] for i in idx]
    known = [s for s in scores if s is not None]
    day_score = _r(_mean(known)) if expected_hours and len(known) >= expected_hours / 2 else None
    ref_rows = [rows[i] for i in ref_idx]
    window = daily.best_window(ref_rows, mode, dcfg["window_lengths"], dcfg["window_tolerance"])
    drv = Counter(d for r in ref_rows for d in (r["drivers"].get(mode) or []) if d != "missing")
    block = {"score": day_score, "partial": bool(expected_hours) and len(known) < expected_hours,
             "best_window": window, "drivers": [d for d, _ in drv.most_common(2)], "tips": [],
             "remaining": bool(ref_idx)}
    if not ref_idx:
        return block
    i0 = ref_idx[0]
    lo, hi = mode_cfg["temp_ideal_c"]
    prev = [rows[j]["precip_mm"] for j in range(max(0, i0 - 48), i0)]
    prev_known = [p for p in prev if p is not None]
    wet0 = next((rows[j]["wet_mm"] for j in range(i0, -1, -1) if rows[j].get("wet_mm") is not None), None)
    htd, dry_at = daily.hours_to_dry(rows, i0, scfg["wetness"]["dry_ok_mm"])
    spreads = [r["temp_c"] - r["dewpoint_c"] for r in ref_rows
               if r.get("temp_c") is not None and r.get("dewpoint_c") is not None]
    later = [w for w in all_windows if w and w["start"] >= rows[i0]["t"]
             and not (window and w["start"] == window["start"])]
    better = max(later, key=lambda w: w["score"], default=None)
    has_better = bool(better and better["score"] >= 5 and (day_score is None or better["score"] >= day_score + 1.5))
    mistral_rows = [r for r in ref_rows if r.get("mistral")]
    mistral_speeds = [r["gust_ms"] if (region.get("wind_regimes", {}).get("mistral", {}).get("use_gusts") and r.get("gust_ms") is not None)
                      else r["wind_ms"] for r in mistral_rows
                      if (r.get("gust_ms") if region.get("wind_regimes", {}).get("mistral", {}).get("use_gusts") else r.get("wind_ms")) is not None]
    facts = {
        "day_score": day_score,
        "t_mean_c": _mean(r["temp_c"] for r in ref_rows),
        "t_max_c": max((r["temp_c"] for r in ref_rows if r["temp_c"] is not None), default=None),
        "rh_mean": _mean(r["rh"] for r in ref_rows),
        "spread_mean_c": _mean(spreads),
        "wind_mean_ms": _mean(r["wind_ms"] for r in ref_rows),
        "wind_max_ms": max((r["wind_ms"] for r in ref_rows if r["wind_ms"] is not None), default=None),
        "rain_prev48_mm": sum(prev_known) if len(prev_known) >= 36 else None,
        "wet_start_mm": wet0,
        "hours_to_dry": htd,
        "sun_fraction": _mean(r.get("sun_factor") for r in ref_rows),
        "has_better_window": has_better,
        "temp_lo": lo, "temp_hi": hi,
        "dry_ok_mm": scfg["wetness"]["dry_ok_mm"],
    }
    if region.get("wind_regimes"):
        facts.update({
            "wind_regime_present": True,
            "mistral_day": bool(mistral_rows),
            "mistral_hours": len(mistral_rows),
            "mistral_wind_max_ms": max(mistral_speeds, default=None),
        })
    params = {"hours_to_dry": htd, "dry_at": dry_at}
    if has_better:
        params.update(window_day=better["start"], window_start=better["start"],
                      window_end=better["end"], window_score=better["score"])
    block["tips"] = tips.select(tips_cfg, facts, params)
    block["facts"] = {k: (_r(v, 2) if isinstance(v, float) else v) for k, v in facts.items()}
    return block


def process_region(region, fc: HourlySeries | None, obs: HourlySeries | None, cfg: dict, now: datetime,
                   extra_meta: dict | None = None) -> dict:
    try:
        return _process_region(region, fc, obs, cfg, now, extra_meta)
    except ScoringError:
        raise
    except Exception as e:
        raise ScoringError(f"{region['id']}: {e!r}") from e


def _process_region(region, fc, obs, cfg, now, extra_meta):
    scfg, pcfg, tips_cfg = cfg["scoring"], cfg["pipeline"], cfg["tips"]
    tz = ZoneInfo(region["timezone"])
    rows = build_rows(region, fc, obs, scfg, now, pcfg["observations"]["lookback_hours"],
                      pcfg["forecast"]["horizon_hours"])

    hours = scfg["daily"]["hours_local"]
    groups = daily.day_groups(rows, tz, now, N_DAYS)
    now_h = iso(floor_hour(now))
    days = {}
    climbing_by_time = {}
    day_bounds = {}
    expected_hours = {}
    for date, idx in groups:
        sunrise, sunset, start, end = daily.climbing_bounds(date, region, tz, hours)
        day_bounds[date] = (sunrise, sunset, start, end)
        expected_hours[date] = daily.climbing_hour_count(date, start, end, tz)
        for i in idx:
            climbing_by_time[rows[i]["t"]] = daily.is_climbing_hour(rows[i]["t"], start, end, tz)
    mcfg = scfg["modes"]["climbing"]
    mode = "climbing"
    windows = []
    for date, idx in groups:
        ref = [rows[i] for i in idx if climbing_by_time.get(rows[i]["t"]) and rows[i]["t"] >= now_h]
        windows.append(daily.best_window(ref, mode, scfg["daily"]["window_lengths"],
                                         scfg["daily"]["window_tolerance"]))
    out = []
    for (date, idx), window in zip(groups, windows):
        day_idx = [i for i in idx if climbing_by_time.get(rows[i]["t"])]
        ref_idx = [i for i in day_idx if rows[i]["t"] >= now_h]
        block = _day_block(rows, day_idx, ref_idx, expected_hours[date], mode, mcfg, scfg, tz,
                           windows, tips_cfg, now, region)
        sunrise, sunset, start, end = day_bounds[date]
        block.update({
            "date": date.isoformat(),
            "sunrise": sunrise.isoformat() if sunrise else None,
            "sunset": sunset.isoformat() if sunset else None,
            "climbing_start": start.isoformat(),
            "climbing_end": end.isoformat(),
        })
        out.append(block)
    days[mode] = out

    now_row = next((r for r in rows if r["t"] == now_h), None)
    hourly = {"t": [r["t"] for r in rows], "kind": [r["kind"] for r in rows],
              "fill": [r["fill"] for r in rows]}
    for v in VARS:
        hourly[v] = [_r(r[v], 2 if v == "precip_mm" else 1) for r in rows]
    hourly["mistral"] = [bool(r.get("mistral")) for r in rows]
    regime = (region.get("wind_regimes") or {}).get("mistral", {})
    wind_var = "gust_ms" if regime.get("use_gusts") else "wind_ms"
    def mistral_source(row):
        if not row.get("mistral"):
            return None
        if row["kind"] == "fc" or (row["kind"] == "obs_model" and not row.get("modelled_vars")):
            return "forecast"
        forecast_vars = set(row.get("fill", ())) | set(row.get("modelled_vars", ()))
        forecast_count = sum(var in forecast_vars for var in ("wind_dir_deg", wind_var))
        return ("observed", "mixed", "forecast")[forecast_count]
    hourly["mistral_source"] = [mistral_source(r) for r in rows]
    hourly["wet_mm"] = [_r(r.get("wet_mm"), 2) for r in rows]
    hourly["score"] = {m: [r["score"][m] for r in rows] for m in scfg["modes"]}
    hourly["drivers"] = {m: [r["drivers"][m] for r in rows] for m in scfg["modes"]}
    hourly["climbing"] = [climbing_by_time.get(r["t"], False) for r in rows]

    obs_rows = [r["t"] for r in rows if r["kind"].startswith("obs")]
    sources = {}
    for v in VARS:
        sources[v] = {"observed": obs.sources.get(v) if obs else None, "forecast": fc.sources.get(v) if fc else None}
    meta = {
        "schema": SCHEMA_VERSION,
        "processed_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "model_run_utc": fc.run if fc else None,
        "forecast_provider": fc.provider if fc else None,
        "forecast_label": fc.label if fc else None,
        "forecast_meta": fc.meta if fc else None,
        "observation_provider": obs.provider if obs else None,
        "observation_label": obs.label if obs else None,
        "observation_modelled": bool(obs and obs.modelled),
        "observation_last_utc": iso(parse(obs_rows[-1]) + H) if obs_rows else None,
        "observation_provisional": bool(obs and obs.meta.get("provisional")),
        "station": obs.meta.get("station") if obs else None,
        "timeline_start_utc": rows[0]["t"] if rows else None,
        "timeline_end_utc": iso(parse(rows[-1]["t"]) + H) if rows else None,
        "sources": sources,
        "warnings": [],
    }
    if extra_meta:
        meta.update(extra_meta)
    return {"region": {k: region[k] for k in ("id", "country", "name", "lat", "lon", "timezone")},
            "meta": meta,
            "now": {m: {"t": now_h, "score": now_row["score"][m] if now_row else None,
                        "drivers": now_row["drivers"][m] if now_row else [],
                        "kind": now_row["kind"] if now_row else None} for m in scfg["modes"]},
            "days": days, "hourly": hourly}
