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


def test_dpobs_geojson_array_from_step0_is_unwrapped():
    assert mf._features([{"type": "Feature", "properties": {
        "geo_id_insee": "13022003", "validity_time": "2026-12-26T14:00:00Z", "t": 288.85
    }}]) == [{"geo_id_insee": "13022003", "validity_time": "2026-12-26T14:00:00Z", "t": 288.85}]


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
    assert 60 / mf.MeteoFranceObs({}).request_interval == pytest.approx(90)


def test_dpobs_throttle_is_shared_across_provider_instances(monkeypatch):
    monkeypatch.setenv("METEOFRANCE_API_KEY", "fixture-key")
    monkeypatch.setattr(mf, "_last_dpobs_request", None)
    clock = [0.0]
    request_times = []

    class Response:
        status_code = 200
        headers = {}

        def json(self):
            return {"features": []}

    def fake_get(*_args, **_kwargs):
        request_times.append(clock[0])
        return Response()

    monkeypatch.setattr(mf.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(mf.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    monkeypatch.setattr(mf.requests, "get", fake_get)

    mf.MeteoFranceObs({})._get({})
    mf.MeteoFranceObs({})._get({})

    assert request_times[1] - request_times[0] >= 60 / 90


def test_dpobs_fetches_only_missing_hours_and_uses_station_fallback_for_missing_fields(monkeypatch):
    monkeypatch.setenv("METEOFRANCE_API_KEY", "fixture-key")
    start = datetime(2026, 12, 27, 10, tzinfo=UTC)
    end = start + timedelta(hours=1)
    calls = []

    def fake_get(self, params):
        station = params["id_station"]
        request_time = datetime.strptime(params["date"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        calls.append((station, request_time))
        properties = {"validity_time": request_time.isoformat()}
        if station == "13022003":
            properties["t"] = 283.15
        elif station == "13055029":
            properties["td"] = 278.15
        return [properties]

    monkeypatch.setattr(mf.MeteoFranceObs, "_get", fake_get)
    needed = {mf.iso(start): {"temp_c", "dewpoint_c"}}
    result = mf.MeteoFranceObs({}).fetch(REGION, start, end, needed=needed)
    assert [station for station, _ in calls] == ["13022003", "13055029"]
    assert result.hours[mf.iso(start)]["temp_c"] == pytest.approx(10)
    assert result.hours[mf.iso(start)]["dewpoint_c"] == pytest.approx(5)


def test_dpobs_skips_unlisted_hours_and_logs_station_counts(monkeypatch, caplog):
    import logging
    monkeypatch.setenv("METEOFRANCE_API_KEY", "fixture-key")
    start = datetime(2026, 12, 27, 10, tzinfo=UTC)
    calls = []

    def fake_get(self, params):
        calls.append(params)
        return mf._features([{"type": "Feature", "properties": {
            "validity_time": params["date"], "t": 283.15}}])

    monkeypatch.setattr(mf.MeteoFranceObs, "_get", fake_get)
    with caplog.at_level(logging.INFO):
        result = mf.MeteoFranceObs({}).fetch(REGION, start, start + timedelta(hours=3),
                                             needed={mf.iso(start + timedelta(hours=1)): {"temp_c"}})
    assert len(calls) == 1
    assert calls[0] == {"id_station": "13022003", "date": "2026-12-27T12:00:00Z", "format": "geojson"}
    assert list(result.hours) == ["2026-12-27T11:00Z"]
    assert "station 13022003 returned 1 records" in caplog.text
    assert "fixture-key" not in caplog.text


def test_archive_download_is_cached_once_per_utc_day(monkeypatch, tmp_path):
    end = datetime(2026, 12, 27, 12, tzinfo=UTC)
    key = mf.iso(end - timedelta(hours=26))
    raw = ("NUM_POSTE;AAAAMMJJHH;T;TD;U;RR1;FF;DD;FXI\n"
           "13022003;2026122611;9.0;4.0;70;0.2;3;300;8\n").encode()
    compressed = gzip.compress(raw)
    calls = []

    class Response:
        content = compressed
        def raise_for_status(self):
            pass

    monkeypatch.setenv("CCA_ARCHIVE_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(mf, "archive_url", lambda _: "https://data.test/archive.csv.gz")
    monkeypatch.setattr(mf.requests, "get", lambda *args, **kwargs: (calls.append(args[0]) or Response()))
    mf._parse_archive.cache_clear()
    provider = mf.MeteoFranceArchive({})
    needed = {key: {"temp_c"}}
    first = provider.fetch(REGION, end - timedelta(hours=30), end, needed=needed)
    second = provider.fetch(REGION, end - timedelta(hours=30), end, needed=needed)
    assert first.hours[key]["temp_c"] == second.hours[key]["temp_c"] == 9
    assert calls == ["https://data.test/archive.csv.gz"]


def test_archive_is_skipped_when_only_recent_hours_are_missing(monkeypatch):
    end = datetime(2026, 12, 27, 12, tzinfo=UTC)
    recent = mf.iso(end - timedelta(hours=1))
    monkeypatch.setattr(mf, "archive_url", lambda _: pytest.fail("archive should not be requested"))

    with pytest.raises(ObservationDownloadError, match="No missing archive hours"):
        mf.MeteoFranceArchive({}).fetch(
            REGION, end - timedelta(hours=2), end, needed={recent: {"temp_c"}})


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
