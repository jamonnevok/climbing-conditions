"""Daily score, best 2-4 h window, drying time, outlook."""
from __future__ import annotations

import math
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from .timeutil import H, iso, parse


def local(t_iso: str, tz: ZoneInfo) -> datetime:
    return parse(t_iso).astimezone(tz)


def is_daytime(t_iso: str, tz: ZoneInfo, hours: list[int]) -> bool:
    return hours[0] <= local(t_iso, tz).hour < hours[1]


def sunrise_sunset(day: date, lat: float, lon: float, tz: ZoneInfo):
    """NOAA sunrise/sunset approximation for the local calendar date."""
    noon = datetime(day.year, day.month, day.day, 12, tzinfo=timezone.utc)
    gamma = 2 * math.pi / 365 * (day.timetuple().tm_yday - 1 + (12 - 12) / 24)
    decl = (0.006918 - 0.399912 * math.cos(gamma) + 0.070257 * math.sin(gamma)
            - 0.006758 * math.cos(2 * gamma) + 0.000907 * math.sin(2 * gamma)
            - 0.002697 * math.cos(3 * gamma) + 0.00148 * math.sin(3 * gamma))
    eqtime = 229.18 * (0.000075 + 0.001868 * math.cos(gamma) - 0.032077 * math.sin(gamma)
                       - 0.014615 * math.cos(2 * gamma) - 0.040849 * math.sin(2 * gamma))
    latitude = math.radians(lat)
    cos_hour_angle = ((math.sin(math.radians(-0.833)) - math.sin(latitude) * math.sin(decl))
                      / (math.cos(latitude) * math.cos(decl)))
    if cos_hour_angle <= -1:
        return datetime.combine(day, datetime.min.time(), tz), datetime.combine(day, datetime.max.time(), tz)
    if cos_hour_angle >= 1:
        return None, None
    hour_angle = math.degrees(math.acos(cos_hour_angle))
    solar_noon = noon + timedelta(minutes=-4 * lon - eqtime)
    sunrise = (solar_noon - timedelta(minutes=4 * hour_angle)).astimezone(tz)
    sunset = (solar_noon + timedelta(minutes=4 * hour_angle)).astimezone(tz)
    return sunrise, sunset


def climbing_bounds(day: date, region: dict, tz: ZoneInfo, hours: list[int]):
    sunrise, sunset = sunrise_sunset(day, region["lat"], region["lon"], tz)
    configured_start = datetime.combine(day, datetime.min.time(), tz) + timedelta(hours=hours[0])
    configured_end = datetime.combine(day, datetime.min.time(), tz) + timedelta(hours=hours[1])
    if sunrise is None and sunset is None:
        return sunrise, sunset, configured_start, configured_start
    start = max(configured_start, sunrise) if sunrise else configured_start
    end = min(configured_end, sunset) if sunset else configured_end
    return sunrise, sunset, start, end


def is_climbing_hour(t_iso: str, start: datetime, end: datetime, tz: ZoneInfo) -> bool:
    hour_start = parse(t_iso).astimezone(tz)
    hour_end = (parse(t_iso) + H).astimezone(tz)
    return start <= hour_start and hour_end <= end


def climbing_hour_count(day: date, start: datetime, end: datetime, tz: ZoneInfo) -> int:
    t = datetime.combine(day, datetime.min.time(), tz).astimezone(timezone.utc)
    day_end = (datetime.combine(day + timedelta(days=1), datetime.min.time(), tz)
               .astimezone(timezone.utc))
    count = 0
    while t < day_end:
        if is_climbing_hour(iso(t), start, end, tz):
            count += 1
        t += H
    return count


def best_window(rows: list[dict], mode: str, lengths: list[int], tolerance: float):
    """Best contiguous run of scored hours. Picks the best 2 h mean, then the
    longest window whose mean is within `tolerance` of it."""
    best = {}
    for L in lengths:
        for i in range(len(rows) - L + 1):
            seg = rows[i:i + L]
            if any(r["score"].get(mode) is None for r in seg):
                continue
            if any(parse(b["t"]) - parse(a["t"]) != H for a, b in zip(seg, seg[1:])):
                continue
            mean = sum(r["score"][mode] for r in seg) / L
            if L not in best or mean > best[L][0]:
                best[L] = (mean, seg[0]["t"], iso(parse(seg[-1]["t"]) + H))
    if not best:
        return None
    ref = best[min(best)][0]
    L = max(k for k, v in best.items() if v[0] >= ref - tolerance)
    mean, start, end = best[L]
    return {"start": start, "end": end, "score": round(mean, 1), "hours": L}


def hours_to_dry(rows: list[dict], start_idx: int, dry_ok: float):
    """Hours from rows[start_idx] until wet_mm <= dry_ok. -1 if not within the timeline."""
    for j in range(start_idx, len(rows)):
        w = rows[j].get("wet_mm")
        if w is not None and w <= dry_ok:
            return j - start_idx, rows[j]["t"]
    return -1, None


def day_groups(rows: list[dict], tz: ZoneInfo, now: datetime, n_days: int):
    today = now.astimezone(tz).date()
    groups = []
    for d in range(n_days):
        date = today + timedelta(days=d)
        idx = [i for i, r in enumerate(rows) if local(r["t"], tz).date() == date]
        groups.append((date, idx))
    return groups
