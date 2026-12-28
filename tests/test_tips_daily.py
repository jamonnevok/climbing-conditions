from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from pipeline import config, tips
from pipeline.daily import best_window, climbing_bounds, hours_to_dry, is_climbing_hour, sunrise_sunset
from pipeline.process import process_region
from pipeline.timeutil import floor_hour, iso
from tests.helpers import NOW
from tests.helpers import series

RULES = config.load_tips()


def mk(scores):
    start = NOW.replace(hour=8, minute=0)
    return [{"t": iso(start + timedelta(hours=i)), "score": {"climbing": s}} for i, s in enumerate(scores)]


def test_best_window_prefers_longer_when_close():
    w = best_window(mk([3, 7, 7.2, 7.1, 7.0, 2]), "climbing", [2, 3, 4], 0.3)
    assert w["hours"] == 4 and w["score"] == 7.1


def test_best_window_short_peak():
    w = best_window(mk([3, 9, 9, 3, 3, 3]), "climbing", [2, 3, 4], 0.3)
    assert w["hours"] == 2 and w["score"] == 9


def test_best_window_skips_gaps_and_none():
    assert best_window(mk([None, 5, None, 6]), "climbing", [2, 3, 4], 0.3) is None


def test_hours_to_dry():
    rows = [{"t": str(i), "wet_mm": w} for i, w in enumerate([1.0, 0.6, None, 0.3, 0.15])]
    assert hours_to_dry(rows, 0, 0.2) == (4, "4")
    assert hours_to_dry(rows[:3], 0, 0.2) == (-1, None)


BASE = dict(day_score=6, t_mean_c=10, t_max_c=14, rh_mean=60, spread_mean_c=6, wind_mean_ms=4, wind_max_ms=6,
            rain_prev48_mm=0, wet_start_mm=0, hours_to_dry=0, sun_fraction=0.1, has_better_window=False,
            temp_lo=5, temp_hi=15, dry_ok_mm=0.2, wind_regime_present=False,
            mistral_day=False, mistral_hours=0, mistral_wind_max_ms=None)


def keys(**over):
    return [x["key"] for x in tips.select(RULES, {**BASE, **over}, {})]


def test_neutral_day_has_no_tips():
    assert keys() == []


def test_humid_still_rule():
    assert "humid_still" in keys(rh_mean=90, wind_mean_ms=1)
    assert "humid_still" not in keys(rh_mean=90, wind_mean_ms=5)


def test_warm_cold_rules_use_mode_band():
    assert "warm" in keys(t_max_c=22)
    assert "cold" in keys(t_mean_c=3)
    assert "warm" not in keys(t_max_c=15)
    assert "cold" not in keys(t_mean_c=5)


def test_recent_rain_and_drying_time():
    k = keys(rain_prev48_mm=5, wet_start_mm=0.8, hours_to_dry=6)
    assert k[0] == "recent_rain" and "drying_time" in k
    assert "not_drying" in keys(wet_start_mm=0.8, hours_to_dry=-1)


def test_poor_day_points_to_best_window_first():
    assert keys(day_score=2, has_better_window=True, wind_max_ms=12)[0] == "poor_best_window"


def test_max_tips_respected():
    k = keys(day_score=2, has_better_window=True, rain_prev48_mm=5, wet_start_mm=1, hours_to_dry=3,
             rh_mean=95, wind_mean_ms=1, t_mean_c=1, sun_fraction=0.5)
    assert len(k) == RULES["max_tips"]


def test_unknown_fact_never_triggers():
    assert "warm" not in keys(t_max_c=None)


def test_mistral_tips_each_trigger_only_for_wind_regions():
    mistral = dict(wind_regime_present=True, mistral_day=True,
                   mistral_hours=4, mistral_wind_max_ms=10)
    k = keys(**mistral, wet_start_mm=0.0)
    assert "mistral_shelter" in k
    assert "mistral_cold" in k
    assert "mistral_shelter" not in keys(mistral_day=True)


def test_mistral_drying_requires_recent_wetness_or_rain():
    assert "mistral_drying" not in keys(wind_regime_present=True, mistral_day=True,
                                        rain_prev48_mm=0, wet_start_mm=0)
    assert "mistral_drying" in keys(wind_regime_present=True, mistral_day=True,
                                    rain_prev48_mm=5, wet_start_mm=0)


def test_heat_shade_trigger():
    assert "heat_shade" in keys(wind_regime_present=True, t_max_c=22)
    assert "heat_shade" not in keys(wind_regime_present=False, t_max_c=22)


def test_rules_valid_and_translated():
    assert tips.validate(RULES, config.load_i18n()) == []


def test_summer_day_is_longer_than_winter():
    region = config.load_regions()[0]
    tz = ZoneInfo(region["timezone"])
    winter = sunrise_sunset(date(2026, 12, 21), region["lat"], region["lon"], tz)
    summer = sunrise_sunset(date(2026, 6, 21), region["lat"], region["lon"], tz)
    winter_hours = (winter[1] - winter[0]).total_seconds() / 3600
    summer_hours = (summer[1] - summer[0]).total_seconds() / 3600
    assert winter_hours < 9
    assert summer_hours > 15


def test_polar_night_has_no_climbing_hours():
    tz = ZoneInfo("Europe/Oslo")
    region = {"lat": 80.0, "lon": 0.0}
    sunrise, sunset, start, end = climbing_bounds(date(2026, 12, 21), region, tz, [8, 20])
    assert sunrise is sunset is None
    assert start == end


def test_paris_and_brussels_sunrise_follow_dst_dates():
    for zone in ("Europe/Paris", "Europe/Brussels"):
        tz = ZoneInfo(zone)
        before = sunrise_sunset(date(2026, 3, 28), 50.0, 5.0, tz)[0]
        after = sunrise_sunset(date(2026, 3, 29), 50.0, 5.0, tz)[0]
        assert before.utcoffset() == timedelta(hours=1)
        assert after.utcoffset() == timedelta(hours=2)
        fall_before = sunrise_sunset(date(2026, 10, 24), 50.0, 5.0, tz)[0]
        fall_after = sunrise_sunset(date(2026, 10, 25), 50.0, 5.0, tz)[0]
        assert fall_before.utcoffset() == timedelta(hours=2)
        assert fall_after.utcoffset() == timedelta(hours=1)


def test_climbing_hour_interval_stops_at_sunset():
    region = config.load_regions()[0]
    tz = ZoneInfo(region["timezone"])
    _, sunset, start, end = climbing_bounds(date(2026, 11, 12), region, tz, [8, 20])
    assert end <= sunset
    assert not is_climbing_hour(iso(datetime(2026, 11, 12, 17, tzinfo=timezone.utc)), start, end, tz)


def test_daily_window_stays_before_sunset_and_night_wetness_simulates():
    region = config.load_regions()[0]
    fc = series("forecast", floor_hour(NOW), 72, temp=9, td=8.9, precip=0, sw=0)
    night = iso(datetime(2026, 11, 13, 1, tzinfo=timezone.utc))
    fc.hours[night]["precip_mm"] = 1.0
    cfg = {"regions": config.load_regions(), "scoring": config.load_scoring(),
           "pipeline": config.load_pipeline(), "tips": config.load_tips()}
    out = process_region(region, fc, None, cfg, NOW)
    day = next(item for item in out["days"]["climbing"] if item["date"] == "2026-11-13")
    assert day["sunset"]
    if day["best_window"]:
        assert day["best_window"]["end"] <= day["climbing_end"]
    night_idx = out["hourly"]["t"].index(night)
    assert out["hourly"]["climbing"][night_idx] is False
    assert out["hourly"]["wet_mm"][night_idx] > out["hourly"]["wet_mm"][night_idx - 1]


def test_mistral_tips_ignore_night_and_report_forecast_provenance():
    region = config.load_regions()[1]
    now = datetime(2026, 11, 12, 0, tzinfo=timezone.utc)
    fc = series("forecast", now, 48, temp=9, td=3, precip=0, sw=0)
    for row in fc.hours.values():
        row.update(wind_dir_deg=180, gust_ms=2, wind_ms=2)
    night = iso(datetime(2026, 11, 12, 1, tzinfo=timezone.utc))
    fc.hours[night].update(wind_dir_deg=300, gust_ms=12)
    cfg = {"regions": config.load_regions(), "scoring": config.load_scoring(),
           "pipeline": config.load_pipeline(), "tips": config.load_tips()}
    out = process_region(region, fc, None, cfg, now)
    assert out["hourly"]["mistral_source"][out["hourly"]["t"].index(night)] == "forecast"
    assert not any(tip["key"].startswith("mistral") for tip in out["days"]["climbing"][0]["tips"])
    noon = iso(datetime(2026, 11, 12, 12, tzinfo=timezone.utc))
    fc.hours[noon].update(wind_dir_deg=300, gust_ms=12)
    out = process_region(region, fc, None, cfg, now)
    assert any(tip["key"].startswith("mistral") for tip in out["days"]["climbing"][0]["tips"])
