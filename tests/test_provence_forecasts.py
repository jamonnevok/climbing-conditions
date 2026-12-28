from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from providers.ecmwf import _idw
from providers.ecmwf import EcmwfProvider
from providers.openmeteo import _correct_altitude
from pipeline import config
from tests.helpers import NOW


def point(value, distance, lat, lon):
    return SimpleNamespace(value=value, distance=distance, lat=lat, lon=lon)


def test_land_aware_weighting_excludes_sea_cells():
    near = [point(10, 1, 43.0, 5.0), point(100, 2, 43.1, 5.1)]
    land = [point(0.1, 1, 43.0, 5.0), point(0.9, 2, 43.1, 5.1)]
    assert _idw(near, land) == pytest.approx(100)


def test_land_aware_falls_back_to_nearest_when_all_cells_are_sea():
    near = [point(10, 1, 43.0, 5.0), point(100, 2, 43.1, 5.1)]
    land = [point(0.1, 1, 43.0, 5.0), point(0.4, 2, 43.1, 5.1)]
    assert _idw(near, land) == 10


def test_openmeteo_altitude_correction_recomputes_relative_humidity():
    rows = {"2026-12-27T12:00Z": {"temp_c": 10.0, "dewpoint_c": 5.0, "rh": 99.0}}
    region = {"forecast": {"target_altitude_m": 931, "temperature_lapse_c_per_km": 6.5,
                           "dewpoint_lapse_c_per_km": 2.0}}
    _correct_altitude(rows, region, 100)
    row = rows["2026-12-27T12:00Z"]
    assert row["temp_c"] == pytest.approx(15.4015)
    assert row["dewpoint_c"] == pytest.approx(6.662)
    assert row["rh"] < 99


def test_openmeteo_altitude_correction_is_off_without_region_target():
    rows = {"2026-12-27T12:00Z": {"temp_c": 10.0, "dewpoint_c": 5.0, "rh": 70.0}}
    _correct_altitude(rows, {}, 100)
    assert rows["2026-12-27T12:00Z"] == {"temp_c": 10.0, "dewpoint_c": 5.0, "rh": 70.0}


def test_ecmwf_altitude_correction_uses_grid_elevation():
    provider = EcmwfProvider(config.load_pipeline())
    values = {
        "2t": {0: 283.15, 3: 283.15}, "2d": {0: 278.15, 3: 278.15},
        "tp": {0: 0.0, 3: 0.0}, "10u": {0: 3.0, 3: 3.0}, "10v": {0: 4.0, 3: 4.0},
        "10fg": {0: 5.0, 3: 5.0}, "tcc": {0: 0.5, 3: 0.5}, "ssrd": {0: 0.0, 3: 0.0},
    }
    region = {"id": "fr-sainte-victoire", "lat": 43.53, "lon": 5.60,
              "forecast": {"target_altitude_m": 931, "temperature_lapse_c_per_km": 6.5,
                           "dewpoint_lapse_c_per_km": 2.0}}
    output = provider._to_series(region, NOW.replace(minute=0), {
        "values": values, "grid_elevation_m": {0: 100.0, 3: 100.0},
    }, 3, 1.0)
    row = output.hours["2026-11-12T15:00Z"]
    assert row["temp_c"] == pytest.approx(15.4015)
    assert row["dewpoint_c"] == pytest.approx(6.662)
    assert row["rh"] < 100


def test_ecmwf_fetch_retrieves_one_file_for_all_regions(monkeypatch):
    provider = EcmwfProvider(config.load_pipeline())
    regions = config.load_regions()
    calls = []

    class Client:
        def retrieve(self, **kwargs):
            calls.append(kwargs)
            with open(kwargs["target"], "wb") as target:
                target.write(b"grib")

    monkeypatch.setattr(provider, "_client", lambda: Client())
    monkeypatch.setattr(provider, "_decode", lambda path, rs: {r["id"]: {} for r in rs})
    from providers.base import HourlySeries
    monkeypatch.setattr(provider, "_to_series", lambda r, *args: HourlySeries(
        kind="forecast", provider="ecmwf", label="test", hours={}))
    output = provider.fetch(regions, NOW, 6, NOW)
    assert set(output) == {"be-namur", "fr-calanques", "fr-sainte-victoire"}
    assert len(calls) == 1
    assert calls[0]["step"] == [0, 3, 6]
    assert {"lsm", "z"} <= set(calls[0]["param"])
    assert all(series.meta["download_bytes"] == 4 for series in output.values())
