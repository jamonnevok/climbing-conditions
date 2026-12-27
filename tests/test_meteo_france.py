import gzip
from datetime import datetime, timedelta, timezone

import pytest

from pipeline.errors import ObservationDownloadError
from providers import meteo_france as mf

UTC = timezone.utc
REGION = {"id": "fr-calanques", "lat": 43.21, "lon": 5.45,
          "stations": {"fixed": ["13022003", "13055029", "13005003"]}}


def test_dpobs_units_and_nulls():
    row = mf._normalise_feature({"t": 283.15, "td": 278.15, "u": 72, "rr1": None,
                                 "ff": 4.5, "dd": 300, "raf": 12})
    assert row == {"temp_c": 10, "dewpoint_c": 5, "rh": 72, "precip_mm": None,
                   "wind_ms": 4.5, "wind_dir_deg": 300, "gust_ms": 12}


def test_dpobs_null_temperature_is_missing():
    row = mf._normalise_feature({"t": None, "td": 275.15, "u": None, "rr1": None,
                                 "ff": None, "dd": None, "raf": None})
    assert row["temp_c"] is None and row["rh"] is None and row["precip_mm"] is None


def test_geojson_features_are_unwrapped():
    assert mf._features({"type": "FeatureCollection", "features": [
        {"type": "Feature", "properties": {"t": 273.15}, "geometry": None}
    ]}) == [{"t": 273.15}]


def test_missing_api_key_is_an_observation_fallback(monkeypatch):
    monkeypatch.delenv("METEOFRANCE_API_KEY", raising=False)
    provider = mf.MeteoFranceObs({})
    with pytest.raises(ObservationDownloadError, match="METEOFRANCE_API_KEY"):
        provider.fetch(REGION, datetime(2026, 12, 27, tzinfo=UTC),
                       datetime(2026, 12, 27, 1, tzinfo=UTC))


def test_dpobs_429_is_retried_and_header_is_apikey(monkeypatch):
    monkeypatch.setenv("METEOFRANCE_API_KEY", "fixture-key")
    statuses = [429, 200]
    headers = []

    class Response:
        def __init__(self, status):
            self.status_code = status
            self.headers = {"Retry-After": "1"}

        def json(self):
            return {"type": "FeatureCollection", "features": []}

    def fake_get(url, **kwargs):
        headers.append(kwargs["headers"])
        return Response(statuses.pop(0))

    monkeypatch.setattr(mf.requests, "get", fake_get)
    monkeypatch.setattr(mf.time, "sleep", lambda _: None)
    assert mf.MeteoFranceObs({})._get({"format": "geojson"}) == []
    assert headers == [{"apikey": "fixture-key"}, {"apikey": "fixture-key"}]


def test_archive_maps_utc_hour_end_to_hour_start(monkeypatch):
    end = datetime(2026, 12, 27, 12, tzinfo=UTC)
    start = end - timedelta(hours=26)
    raw = ("NUM_POSTE;AAAAMMJJHH;T;TD;U;RR1;FF;DD;FXI\n"
           "13022003;2026122611;9.0;4.0;70;0.2;3;300;8\n").encode()
    compressed = gzip.compress(raw)

    class Response:
        content = compressed

        def raise_for_status(self):
            pass

    monkeypatch.setattr(mf, "archive_url", lambda _: "https://data.test/H_13_latest.csv.gz")
    monkeypatch.setattr(mf.requests, "get", lambda *args, **kwargs: Response())
    mf._archive_rows.cache_clear()
    result = mf.MeteoFranceArchive({}).fetch(
        REGION, datetime(2026, 12, 26, 9, tzinfo=UTC), end)
    assert result.hours["2026-12-26T10:00Z"]["temp_c"] == 9
    assert result.hours["2026-12-26T10:00Z"]["wind_dir_deg"] == 300


def test_archive_lookup_selects_department_latest_resource(monkeypatch):
    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {"resources": [
                {"url": "https://data.test/H_130_latest-2026-2027.csv.gz"},
                {"url": "https://data.test/H_13_latest-2026-2027.csv.gz"},
            ]}

    monkeypatch.setattr(mf.requests, "get", lambda *args, **kwargs: Response())
    assert mf.archive_url(datetime.now(UTC)) == "https://data.test/H_13_latest-2026-2027.csv.gz"
