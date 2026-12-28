"""End-to-end pipeline tests with fake providers (no network)."""
import json
from copy import deepcopy
from datetime import timedelta

import pytest

import pipeline.__main__ as cli
from pipeline import config, history, timeline
from pipeline.errors import ForecastDownloadError, ObservationDownloadError
from pipeline.process import process_region
from pipeline.timeutil import floor_hour, iso
from providers.base import ForecastProvider, ObservationProvider
from tests.helpers import NOW, series

CFG = {"regions": config.load_regions(), "scoring": config.load_scoring(),
       "pipeline": config.load_pipeline(), "tips": config.load_tips()}
REGION = CFG["regions"][0]


def inputs(now=NOW):
    obs = series("observation", floor_hour(now) - timedelta(hours=72), 70, provider="irm_aws", precip=0.0)
    # rain 30 h ago to exercise wetness
    k = iso(floor_hour(now) - timedelta(hours=30))
    obs.hours[k]["precip_mm"] = 3.0
    fc = series("forecast", floor_hour(now) - timedelta(hours=9), 140, provider="ecmwf", temp=9, td=3)
    return fc, obs


def test_timeline_prefers_observations_and_fills_gaps_from_forecast():
    fc, obs = inputs()
    first_obs, last_obs = sorted(obs.hours)[0], sorted(obs.hours)[-1]
    obs.hours[first_obs]["sw_wm2"] = None   # no forecast covers this hour -> stays missing
    obs.hours[last_obs]["sw_wm2"] = None    # forecast covers it -> filled and labelled
    rows = timeline.build(obs, fc, floor_hour(NOW) - timedelta(hours=72), floor_hour(NOW) + timedelta(hours=5))
    kinds = [r["kind"] for r in rows]
    assert kinds[0] == "obs" and kinds[-1] == "fc"
    assert kinds.index("fc") == 70
    by_t = {r["t"]: r for r in rows}
    assert by_t[first_obs]["sw_wm2"] is None and by_t[first_obs]["fill"] == []
    assert "sw_wm2" in by_t[last_obs]["fill"] and by_t[last_obs]["sw_wm2"] is not None


def test_missing_hours_stay_missing():
    rows = timeline.build(None, None, NOW, NOW + timedelta(hours=2))
    assert all(r["kind"] == "missing" and r["temp_c"] is None for r in rows)


def test_process_region_output_shape():
    fc, obs = inputs()
    out = process_region(REGION, fc, obs, CFG, NOW)
    assert set(out["days"]) == {"climbing"}
    assert len(out["days"]["climbing"]) == 5
    assert out["meta"]["schema"] == 2
    assert len(out["hourly"]["climbing"]) == len(out["hourly"]["t"])
    h = out["hourly"]
    assert len(h["t"]) == len(h["score"]["climbing"]) == len(h["wet_mm"])
    assert out["meta"]["model_run_utc"] == fc.run
    assert out["meta"]["observation_last_utc"]
    assert out["meta"]["sources"]["temp_c"]["observed"] == "irm_aws label"
    assert all(s is None or 0 <= s <= 10 for s in h["score"]["climbing"])
    assert out["now"]["climbing"]["score"] is not None
    assert max(h["wet_mm"][:70]) > 0  # rain was registered
    assert len(h["wind_dir_deg"]) == len(h["gust_ms"]) == len(h["t"])


def test_be_namur_legacy_output_regression():
    import hashlib

    fc, obs = inputs()
    out = process_region(REGION, fc, obs, CFG, NOW)
    old_vars = ("temp_c", "dewpoint_c", "rh", "precip_mm", "wind_ms", "cloud_pct", "sw_wm2")
    h = out["hourly"]
    legacy = {
        "region": out["region"], "now": out["now"], "days": out["days"],
        "meta": {k: v for k, v in out["meta"].items() if k != "sources"},
        "sources": {k: v for k, v in out["meta"]["sources"].items() if k in old_vars},
        "hourly": {k: h[k] for k in ("t", "kind", "fill", *old_vars, "wet_mm", "score", "drivers")},
    }
    signature = hashlib.sha256(json.dumps(legacy, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    assert signature == "962d642813cffab71098d4da93e70e4ecb4753b27a8c6f8c64c0f66bac68753f"


def test_namur_calibration_days_keep_sunny_score_and_gradual_rain_recovery():
    import csv

    from pipeline.daily import climbing_bounds, is_climbing_hour
    from pipeline.scoring import score_rows
    from pipeline.timeutil import parse
    from pipeline.wetness import simulate
    from zoneinfo import ZoneInfo

    scoring = CFG["scoring"]
    region = REGION
    tz = ZoneInfo(region["timezone"])

    def forecast(run):
        with open("history/forecast/be-namur/2026-11.csv", newline="", encoding="utf-8") as handle:
            data = [item for item in csv.DictReader(handle) if item["run"] == run]
        rows = []
        for item in data:
            row = {"t": item["t"], "kind": "fc", "mistral": False}
            for name in ("temp_c", "dewpoint_c", "rh", "precip_mm", "wind_ms", "sw_wm2"):
                value = item.get(name)
                row[name] = float(value) if value else None
            rows.append(row)
        simulate(rows, scoring["wetness"])
        score_rows(rows, "climbing", scoring, region["lat"], region["lon"])
        return rows

    sunny = forecast("2026-11-19T06:00Z")
    sunny_hours = [row for row in sunny if parse(row["t"]).astimezone(tz).date().isoformat() == "2026-11-21"
                   and is_climbing_hour(row["t"], *climbing_bounds(
                       parse(row["t"]).astimezone(tz).date(), region, tz, scoring["daily"]["hours_local"])[2:], tz)]
    assert max(row["score"]["climbing"] for row in sunny_hours) >= 8.5

    rainy = forecast("2026-11-22T06:00Z")
    rainy_hours = [row for row in rainy if parse(row["t"]).astimezone(tz).date().isoformat() == "2026-11-25"
                   and is_climbing_hour(row["t"], *climbing_bounds(
                       parse(row["t"]).astimezone(tz).date(), region, tz, scoring["daily"]["hours_local"])[2:], tz)]
    active = [row["score"]["climbing"] for row in rainy_hours
              if row["precip_mm"] >= scoring["rain"]["active_mm_h"]]
    assert active and all(score == scoring["caps"]["active_rain"] for score in active)
    last_active = max(i for i, row in enumerate(rainy_hours)
                      if row["precip_mm"] >= scoring["rain"]["active_mm_h"])
    recovery = [row["score"]["climbing"] for row in rainy_hours[last_active + 1:last_active + 4]]
    assert len(recovery) == 3
    assert recovery[0] < recovery[1] < recovery[2] < 8


class FakeFc(ForecastProvider):
    name = "ecmwf"
    calls = 0

    def latest_run(self, horizon_end):
        return floor_hour(NOW) - timedelta(hours=9), 132

    def fetch(self, regions, run, max_lead, horizon_end):
        FakeFc.calls += 1
        out = {}
        for r in regions:
            fc, _ = inputs()
            fc.meta.update({"resolution": r.get("forecast", {}).get("ecmwf", {}).get("resolution", "0p25"),
                            "max_lead_h": 132})
            out[r["id"]] = fc
        return out


class BrokenFc(FakeFc):
    def latest_run(self, horizon_end):
        raise ForecastDownloadError("simulated outage")


class FakeObs(ObservationProvider):
    name = "irm_aws"

    def fetch(self, region, start, end):
        return inputs()[1]


class BrokenObs(ObservationProvider):
    def fetch(self, region, start, end):
        raise RuntimeError("simulated IRM outage")


class FakeFranceObs(ObservationProvider):
    name = "meteofrance_obs"

    def fetch(self, region, start, end, **kwargs):
        obs = deepcopy(inputs()[1])
        obs.provider = self.name
        obs.label = "Météo-France fixture"
        obs.meta.update(last_complete_hour=max(obs.hours), provisional=True)
        return obs


class BrokenFranceArchive(ObservationProvider):
    name = "meteofrance_archive"

    def fetch(self, region, start, end, **kwargs):
        raise ObservationDownloadError("archive fixture unavailable")


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "WORK", tmp_path / "work")
    monkeypatch.setattr(cli, "DIST", tmp_path / "dist")
    monkeypatch.setattr(cli, "HISTORY", tmp_path / "history")
    monkeypatch.setattr(cli, "utcnow", lambda: NOW)
    monkeypatch.setitem(cli.FORECAST, "ecmwf", FakeFc)
    monkeypatch.setitem(cli.FORECAST, "openmeteo", BrokenFc)
    monkeypatch.setitem(cli.OBSERVATION, "irm_aws", FakeObs)
    monkeypatch.setitem(cli.OBSERVATION, "openmeteo_past", BrokenObs)
    monkeypatch.setitem(cli.OBSERVATION, "meteofrance_obs", FakeFranceObs)
    monkeypatch.setitem(cli.OBSERVATION, "meteofrance_archive", BrokenFranceArchive)
    monkeypatch.setitem(cli.OBSERVATION, "openmeteo_past", BrokenObs)
    return tmp_path


def run(*cmd):
    return cli.main(list(cmd))


def test_full_update_then_reuse_same_run(sandbox):
    FakeFc.calls = 0
    assert run("update") == 0
    assert FakeFc.calls == 1
    d = json.loads((sandbox / "dist/data/be-namur/latest.json").read_text())
    assert d["meta"]["forecast_provider"] == "ecmwf" and not d["meta"]["forecast_reused"]
    assert (sandbox / "dist/index.html").exists() and (sandbox / "dist/site-config.json").exists()
    obs_files = list((sandbox / "history/observed/be-namur").glob("*.csv"))
    fc_files = list((sandbox / "history/forecast/be-namur").glob("*.csv"))
    assert obs_files and fc_files
    n_fc = sum(1 for _ in open(fc_files[0]))
    # second run: same model run -> no new download, no new forecast history
    assert run("update") == 0
    assert FakeFc.calls == 1
    d2 = json.loads((sandbox / "dist/data/be-namur/latest.json").read_text())
    assert d2["meta"]["forecast_reused"] is True
    for region_id in ("fr-calanques", "fr-sainte-victoire"):
        fr = json.loads((sandbox / f"dist/data/{region_id}/latest.json").read_text())
        assert fr["meta"]["forecast_provider"] == "ecmwf"
        assert fr["meta"]["observation_provider"].startswith("meteofrance_obs")
    assert sum(1 for _ in open(fc_files[0])) == n_fc


def test_same_ecmwf_run_is_reused_even_if_requested_lead_grows(sandbox, monkeypatch):
    FakeFc.calls = 0
    assert run("update") == 0

    class LongerLead(FakeFc):
        def latest_run(self, horizon_end):
            run_time, _ = super().latest_run(horizon_end)
            return run_time, 150

    monkeypatch.setitem(cli.FORECAST, "ecmwf", LongerLead)
    assert run("fetch-previous") == 0
    assert run("fetch-forecast") == 0
    assert FakeFc.calls == 1
    for region in CFG["regions"]:
        forecast = json.loads((sandbox / f"work/inputs/{region['id']}/forecast.json").read_text())
        assert forecast["meta"]["reused"]


def test_forecast_fallback_names_failed_and_used_provider(sandbox, monkeypatch):
    class FallbackFc(FakeFc):
        def fetch(self, regions, run, max_lead, horizon_end):
            result = super().fetch(regions, run, max_lead, horizon_end)
            for value in result.values():
                value.provider = "openmeteo"
            return result

    monkeypatch.setitem(cli.FORECAST, "ecmwf", BrokenFc)
    monkeypatch.setitem(cli.FORECAST, "openmeteo", FallbackFc)
    assert run("update") == 0
    for region in CFG["regions"]:
        data = json.loads((sandbox / f"dist/data/{region['id']}/latest.json").read_text())
        assert {"kind": "forecast", "failed": "ecmwf", "used": "openmeteo"} in data["meta"]["provider_failures"]


def test_summary_lists_forecast_action_regions_and_stage_duration(sandbox, monkeypatch):
    summary = sandbox / "summary"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    assert run("update") == 0
    assert run("fetch-previous") == 0
    assert run("fetch-forecast") == 0
    contents = summary.read_text()
    assert "### fetch-forecast" in contents
    assert all(region["id"] in contents for region in CFG["regions"])
    assert "reused, 0 ECMWF bytes" in contents


def test_france_checks_archive_when_live_hours_already_complete(tmp_path, monkeypatch):
    from providers.meteo_france import OBSERVATION_VARS
    end = floor_hour(NOW)
    fr = CFG["regions"][1]
    live = series("observation", end - timedelta(hours=24), 24, provider="meteofrance_obs")
    previous = tmp_path / "work/previous" / fr["id"] / "inputs.json"
    cli._write(previous, {"observation": live.to_dict()})
    monkeypatch.setattr(cli, "WORK", tmp_path / "work")
    monkeypatch.setattr(cli, "HISTORY", tmp_path / "history")
    monkeypatch.setattr(cli, "utcnow", lambda: NOW)
    calls = []

    class Archive:
        def __init__(self, _cfg):
            pass

        def fetch(self, region, start, end, needed=None):
            calls.append(needed)
            return series("observation", start, 1, provider="meteofrance_archive")

    for row in live.hours.values():
        for var in OBSERVATION_VARS:
            row.setdefault(var, 1.0)
    cli._write(previous, {"observation": live.to_dict()})
    monkeypatch.setitem(cli.OBSERVATION, "meteofrance_archive", Archive)
    cli._fetch_obs(fr, {"pipeline": CFG["pipeline"]}, {}, 72,
                   ["meteofrance_obs", "meteofrance_archive"])
    assert calls and all(key < iso(end - timedelta(hours=24)) for key in calls[0])


def test_forecast_outage_falls_back_to_previous_and_flags_it(sandbox, monkeypatch):
    assert run("update") == 0
    monkeypatch.setitem(cli.FORECAST, "ecmwf", BrokenFc)
    assert run("update") == 0
    d = json.loads((sandbox / "dist/data/be-namur/latest.json").read_text())
    assert d["meta"]["forecast_stale"] is True
    assert any("reusing previous forecast" in w for w in d["meta"]["warnings"])


def test_total_outage_without_previous_refuses_to_publish(sandbox, monkeypatch):
    monkeypatch.setitem(cli.FORECAST, "ecmwf", BrokenFc)
    assert run("fetch-previous") == 0
    assert run("fetch-forecast") == 50
    assert not (sandbox / "dist/data/be-namur/latest.json").exists()


def test_observation_outage_is_labelled_not_invented(sandbox, monkeypatch):
    monkeypatch.setitem(cli.OBSERVATION, "irm_aws", BrokenObs)
    assert run("update") == 0
    d = json.loads((sandbox / "dist/data/be-namur/latest.json").read_text())
    assert d["meta"]["observation_provider"] is None
    assert not any(k.startswith("obs") for k in d["hourly"]["kind"])
    assert any("no observations" in w for w in d["meta"]["warnings"])


def test_france_past_fallback_fills_missing_cloud_and_shortwave(tmp_path, monkeypatch):
    start = floor_hour(NOW) - timedelta(hours=72)
    mf_obs = series("observation", start, 72, provider="meteofrance_obs")
    for row in mf_obs.hours.values():
        row["cloud_pct"] = None
        row["sw_wm2"] = None
    past_obs = series("observation", start, 72, provider="openmeteo_past", cloud=20, sw=250)
    calls = []

    class FranceObs:
        def __init__(self, _cfg):
            pass

        def fetch(self, region, start, end, needed=None):
            return mf_obs

    class PastObs:
        def __init__(self, _cfg):
            pass

        def fetch(self, region, start, end):
            calls.append((region["id"], start, end))
            return past_obs

    monkeypatch.setattr(cli, "WORK", tmp_path / "work")
    monkeypatch.setattr(cli, "HISTORY", tmp_path / "history")
    monkeypatch.setattr(cli, "utcnow", lambda: NOW)
    monkeypatch.setitem(cli.OBSERVATION, "meteofrance_obs", FranceObs)
    monkeypatch.setitem(cli.OBSERVATION, "openmeteo_past", PastObs)
    fr_region = next(region for region in CFG["regions"] if region["country"] == "FR")

    result = cli._fetch_obs(fr_region, {"pipeline": CFG["pipeline"]}, {}, 72,
                            ["meteofrance_obs", "openmeteo_past"])

    assert calls == [(fr_region["id"], start, floor_hour(NOW))]
    assert all(row["sw_wm2"] == 250 for row in result.hours.values())


def test_rescore_from_previous_keeps_data_time(sandbox):
    assert run("update") == 0
    before = json.loads((sandbox / "dist/data/be-namur/latest.json").read_text())
    assert run("fetch-previous") == 0
    assert run("score", "--from-previous") == 0
    after = json.loads((sandbox / "dist/data/be-namur/latest.json").read_text())
    assert after["meta"]["processed_utc"] == before["meta"]["processed_utc"]
    assert after["meta"]["rescored_from_previous"] is True


def test_daily_history_observations_only(sandbox):
    assert run("daily-history") == 0
    files = list((sandbox / "history/observed/be-namur").glob("*.csv"))
    assert files
    for region_id in ("fr-calanques", "fr-sainte-victoire"):
        assert list((sandbox / f"history/observed/{region_id}").glob("*.csv"))
    lines = open(files[0]).read().strip().splitlines()
    assert 1 < len(lines) <= 25
    assert not (sandbox / "history/forecast").exists()
    # idempotent
    assert run("daily-history") == 0
    assert len(open(files[0]).read().strip().splitlines()) == len(lines)


def test_validate_catches_bad_scores(sandbox):
    assert run("update") == 0
    p = sandbox / "dist/data/be-namur/latest.json"
    d = json.loads(p.read_text())
    d["hourly"]["score"]["climbing"][0] = 42
    p.write_text(json.dumps(d))
    assert run("validate") == 40
