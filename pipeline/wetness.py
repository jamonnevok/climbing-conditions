"""Simple stateful wet-rock index (mm of water film on the rock).

Each hour:  W = clip(W + precip - drying, 0, max_mm)
  drying [mm/h] = k_vpd * VPD[kPa] * (1 + k_wind * min(wind, wind_cap)) + k_rad * SW[W/m2] / 1000
This is a deliberately simple, calibratable proxy (see README limitations): it treats
the region as one exposed, horizontal-ish surface and ignores seepage and shade.
"""
from __future__ import annotations

from .physics import vpd_kpa


def drying_rate(t_c, td_c, wind_ms, sw_wm2, cfg, mistral=False, drying_boost=1.5) -> float:
    w = min(wind_ms, cfg["wind_cap_ms"])
    wind_factor = cfg["k_wind"] * w * (drying_boost if mistral else 1.0)
    return (cfg["k_vpd"] * vpd_kpa(t_c, td_c) * (1 + wind_factor)
            + cfg["k_rad"] * max(0.0, sw_wm2) / 1000.0)


def simulate(rows: list[dict], cfg: dict, initial_mm: float = 0.0,
             wind_regimes: dict | None = None) -> None:
    """Adds row["wet_mm"] (None when inputs are missing: the state is then carried
    unchanged and the hour is flagged, never filled with invented drying)."""
    w = initial_mm
    for row in rows:
        need = (row.get("precip_mm"), row.get("temp_c"), row.get("dewpoint_c"), row.get("wind_ms"), row.get("sw_wm2"))
        if any(v is None for v in need):
            row["wet_mm"] = None
            continue
        p, t, td, wind, sw = need
        mistral_cfg = (wind_regimes or {}).get("mistral")
        boost = float(mistral_cfg.get("drying_boost", 1.5)) if mistral_cfg else 1.0
        w = min(cfg["max_mm"], max(0.0, w + p * cfg["rain_retention"] -
                                  drying_rate(t, td, wind, sw, cfg,
                                              mistral=bool(mistral_cfg and row.get("mistral")),
                                              drying_boost=boost)))
        row["wet_mm"] = w
