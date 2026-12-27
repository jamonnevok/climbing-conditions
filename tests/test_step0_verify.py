"""Offline tests with synthetic responses; live fixtures are workflow artifacts."""
import io
import json
import gzip
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from scripts import step0_verify as verify


NOW = datetime(2026, 12, 27, 12, 33, tzinfo=timezone.utc)


class Response:
    def __init__(self, value, status=200, headers=None):
        self.content = value if isinstance(value, bytes) else json.dumps(value).encode()
        self.status_code = status
        self.headers = headers or {}


class StepZeroTests(unittest.TestCase):
    def test_workflow_scopes_secret_and_uploads_reports_and_fixtures(self):
        root = Path(__file__).resolve().parent.parent
        workflow = (root / ".github/workflows/step0-verify.yml").read_text()
        self.assertIn("workflow_dispatch:", workflow)
        self.assertNotIn("schedule:", workflow)
        self.assertEqual(workflow.count("secrets.METEOFRANCE_API_KEY"), 1)
        step = workflow.split("- name: Verify data sources", 1)[1].split("- uses:", 1)[0]
        self.assertIn("secrets.METEOFRANCE_API_KEY", step)
        self.assertIn("python scripts/step0_verify.py", step)
        for path in ("step0_report.json", "step0_report.md", "step0_fixtures/"):
            self.assertIn(path, workflow)

    def test_selection_rejects_invalid_and_distant_ids_and_flags_altitude(self):
        rows = [
            {"Id_station": "13000001", "Nom_usuel": "A", "Latitude": 43.21,
             "Longitude": 5.45, "Altitude": 350},
            {"Id_station": "13000002", "Latitude": 43.21, "Longitude": 5.45, "active": False},
            {"Id_station": "123", "Latitude": 43.21, "Longitude": 5.45},
            {"Id_station": "13000003", "Latitude": 44.21, "Longitude": 5.45},
        ]
        stations = verify.station_records(rows, (43.21, 5.45), 100)
        self.assertEqual([s["id"] for s in stations], ["13000001"])
        self.assertEqual(stations[0]["name"], "A")
        self.assertTrue(stations[0]["altitude_flag_over_200m"])
        self.assertEqual(stations[0]["active"], "unverified")
        self.assertEqual(stations[0]["maritime"], "unverified")

    def test_nearest_record_deduplicated_and_outside_slot_excluded(self):
        hours = [NOW.replace(minute=0) - timedelta(hours=i) for i in range(1, 4)]
        row = {"validity_time": hours[0].isoformat(), "t": 290, "u": None}
        samples = [(h, "json", [row], {}) for h in hours]
        summary = verify.measurement_summary(samples, hours, timedelta(hours=1), NOW)
        self.assertEqual(summary["unique_matching_timestamps"], 1)
        self.assertEqual(summary["completeness"]["temperature"]["non_null"], 1)
        self.assertEqual(summary["completeness"]["temperature"]["expected"], 3)
        self.assertEqual(summary["completeness"]["rh"]["non_null"], 0)
        self.assertEqual(summary["null_counts"]["u"], 3)
        self.assertEqual(summary["latency_seconds"], 5580)

    def test_geojson_and_csv_preserve_actual_field_names(self):
        geo = Response({"type": "FeatureCollection", "features": [
            {"type": "Feature", "geometry": {"type": "Point", "coordinates": [5.45, 43.21]},
             "properties": {"Id_station": "13000001"}}
        ]})
        fmt, rows, _ = verify.parse_response(geo)
        self.assertEqual(fmt, "geojson")
        self.assertEqual(rows[0]["_geojson_lon"], 5.45)
        fmt, rows, _ = verify.parse_response(Response(b"Id_station;Nom_usuel\n13000001;A\n"))
        self.assertEqual(fmt, "csv")
        self.assertEqual(rows[0]["Id_station"], "13000001")

    def test_fixture_refuses_secrets_and_headers(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(verify, "FIXTURES", Path(tmp)):
            with self.assertRaises(verify.VerificationError):
                verify.write_fixture("x", Response(b'{"token":"secret-value"}'), "secret-value")
            with self.assertRaises(verify.VerificationError):
                verify.write_fixture("x", Response(b'{"apikey":"another"}'), "secret-value")
            verify.write_fixture("x", Response(b'{"temperature":290}'), "secret-value")
            self.assertEqual((Path(tmp) / "x.json").read_bytes(), b'{"temperature":290}')
            self.assertNotIn("secret-value", json.dumps(verify.clean({
                "secret-value": "secret-value", "Authorization": "credential"
            }, "secret-value")))

    def test_rate_limit_retry_and_safe_error(self):
        class FakeSession:
            def __init__(self):
                self.times = []

            def get(self, url, **kwargs):
                self.times.append(clock[0])
                self.assert_header = kwargs["headers"]
                if len(self.times) == 1:
                    return Response(b"", 429, {"Retry-After": "2"})
                return Response({}, 200)

        clock = [0.0]
        session = FakeSession()
        def sleep(seconds):
            clock[0] += seconds
        client = verify.ObservationClient("secret-value", session=session,
                                          clock=lambda: clock[0], sleep=sleep)
        client.get("/liste-stations")
        client.get("/liste-stations")
        self.assertEqual(session.assert_header, {"apikey": "secret-value"})
        self.assertGreaterEqual(session.times[1] - session.times[0], 2)
        self.assertGreaterEqual(session.times[2] - session.times[1], 1.05 - 1e-9)
        self.assertNotIn("secret-value", verify.safe_error(Exception("https://x/?key=secret-value")))

    def test_24_hour_and_six_minute_queries_cache_overlapping_stations(self):
        calls = []

        class FakeClient:
            def __init__(self, secret):
                pass

            def get(self, endpoint, params=None):
                calls.append((endpoint, params))
                if endpoint == "/liste-stations":
                    return Response([{"id_station": "13000001", "nom_usuel": "Synthetic",
                                      "latitude": 43.38, "longitude": 5.50, "altitude": 200}])
                return Response({"type": "FeatureCollection", "features": [{
                    "properties": {"validity_time": params["date"], "t": 290, "u": None}
                }]})

        elevations = {name: {"elevation_m": 100} for name in verify.REGIONS}
        with tempfile.TemporaryDirectory() as tmp, patch.object(verify, "FIXTURES", Path(tmp)), \
                patch.object(verify, "ObservationClient", FakeClient):
            report = verify.france_observations("secret-value", elevations, NOW, lambda: NOW)
            self.assertEqual(len([c for c in calls if c[0] == "/station/horaire"]), 24)
            self.assertEqual(len([c for c in calls if c[0] == "/station/infrahoraire-6m"]), 240)
            self.assertEqual(len(list(Path(tmp).iterdir())), 3)
            self.assertNotIn("secret-value", json.dumps(report))
        for region in report["regions"].values():
            self.assertEqual(region["recommendations"][0]["id"], "13000001")
            self.assertEqual(region["stations_within_40km"][0]["hourly"]
                             ["completeness"]["temperature"]["fraction"], 1)
        self.assertEqual(report["six_minute"]["unique_matching_timestamps"], 240)
        hourly = [c[1]["date"] for c in calls if c[0] == "/station/horaire"]
        self.assertEqual(hourly[0], "2026-12-26T13:00:00Z")
        self.assertEqual(hourly[-1], "2026-12-27T12:00:00Z")
        self.assertEqual(verify.report_status(report), "unverified")

    def test_missing_secret_is_unverified_and_does_not_make_requests(self):
        with patch.object(verify.requests, "Session", side_effect=AssertionError):
            result = verify.france_observations("", {}, NOW)
        self.assertEqual(result["status"], "unverified")

    def test_archive_resources_include_previous_year_when_window_crosses_year(self):
        resources = [{"title": f"H_13_{years}.csv.gz", "url": "https://example.test/data"}
                     for years in ("2023-2024", "2025-2026", "2027-2028")]
        selected = verify.climate_resources(resources, datetime(2027, 1, 10, tzinfo=timezone.utc))
        self.assertEqual([r["title"] for r in selected],
                         ["H_13_2025-2026.csv.gz", "H_13_2027-2028.csv.gz"])

    def test_climate_stream_counts_station_rows_and_marks_missing_columns(self):
        compressed = gzip.compress(b"NUM_POSTE;AAAAMMJJHH;T;U\n"
                                   b"13000001;2026122710;9.2;\n"
                                   b"13000001;2026122711;;55\n"
                                   b"13000001;2020010100;3;20\n")
        resource = {"title": "H_13_2025-2026.csv.gz",
                    "url": "https://example.test/data.csv.gz", "filesize": len(compressed)}

        class FakeResponse:
            def __init__(self, dataset=False):
                self.raw = io.BytesIO(compressed)
                self.headers = {}
                self.dataset = dataset

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def raise_for_status(self):
                pass

            def json(self):
                return {"resources": [resource]}

        def fake_get(url, **kwargs):
            return FakeResponse(dataset=url == verify.CLIMATE_DATASET)

        observations = {"regions": {"r": {"recommendations": [{"id": "13000001"}]}}}
        with patch.object(verify.requests, "get", side_effect=fake_get):
            report = verify.climate_archive(observations, NOW)
        station = report["stations"]["13000001"]
        self.assertTrue(station["appears_in_file"])
        self.assertEqual(station["rows"], 2)
        self.assertAlmostEqual(station["completeness"]["temperature"], round(1 / 720, 3))
        self.assertIsNone(station["completeness"]["precipitation"])
        self.assertEqual(report["files"][0]["columns"], ["NUM_POSTE", "AAAAMMJJHH", "T", "U"])

    def test_ecmwf_grid_is_reported_even_if_gust_lookup_fails(self):
        class FakeClient:
            def __init__(self, **kwargs):
                pass

            def latest(self, **kwargs):
                if kwargs["param"] == "10fg":
                    raise ValueError("unavailable")
                return NOW

            def retrieve(self, **kwargs):
                Path(kwargs["target"]).write_bytes(b"lsm\nz\n")

        def new_message(stream):
            return stream.readline().decode().strip() or None

        def nearest(handle, lat, lon, npoints):
            return [types.SimpleNamespace(lat=lat + i * 0.1, lon=lon, distance=i,
                                          value=0.5 if handle == "lsm" else 980.665)
                    for i in range(npoints)]

        eccodes = types.ModuleType("eccodes")
        eccodes.codes_grib_new_from_file = new_message
        eccodes.codes_get = lambda handle, key: handle
        eccodes.codes_grib_find_nearest = nearest
        eccodes.codes_release = lambda handle: None
        parent = types.ModuleType("ecmwf")
        module = types.ModuleType("ecmwf.opendata")
        module.Client = FakeClient
        with patch.dict("sys.modules", {"eccodes": eccodes, "ecmwf": parent, "ecmwf.opendata": module}):
            result = verify.provence_ecmwf()
        for resolution in ("0p25", "0p1"):
            self.assertEqual(result[resolution]["status"], "verified")
            self.assertEqual(result[resolution]["gust"]["status"], "unverified")
            cell = result[resolution]["cells"]["fr-calanques"][0]
            self.assertEqual(cell["land_fraction"], 0.5)
            self.assertAlmostEqual(cell["elevation_m"], 100)

    def test_markdown_exposes_failures_and_unverified(self):
        report = {"generated_utc": NOW.isoformat(), "checks": {
            "provence_elevation": {"x": {"status": "failed"}},
            "meteofrance_observations": {"status": "unverified", "reason": "missing key"},
        }}
        md = verify.markdown_report(report)
        self.assertIn("| provence_elevation | failed |", md)
        self.assertIn("| meteofrance_observations | unverified |", md)
        self.assertIn("missing key", md)


if __name__ == "__main__":
    unittest.main()
