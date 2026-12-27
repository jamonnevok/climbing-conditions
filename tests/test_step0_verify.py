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

    def test_feature_arrays_expose_measurements_and_latest_time(self):
        features = [
            {"type": "Feature", "geometry": {"type": "Point", "coordinates": [5.45, 43.21]},
             "properties": {"validity_time": t.isoformat(), "t": 290, "rr1": 0, "raf": 4,
                            "Authorization": "secret-value"}}
            for t in (NOW - timedelta(hours=2), NOW - timedelta(hours=1))
        ]
        fmt, rows, units = verify.parse_response(Response(features))
        self.assertEqual(fmt, "geojson")
        summary = verify.measurement_summary([(NOW - timedelta(hours=1), fmt, rows, units)],
                                             [NOW - timedelta(hours=1)], timedelta(hours=1), NOW)
        self.assertEqual(summary["latest_validity_time"], (NOW - timedelta(hours=1)).isoformat())
        self.assertEqual(summary["latency_seconds"], 3600)
        self.assertIn("rr1", summary["fields"])
        self.assertNotIn("properties", summary["fields"])
        self.assertNotIn("_geojson_lon", summary["fields"])
        self.assertEqual(summary["sample_record"]["t"], 290)
        self.assertEqual(summary["completeness"]["precipitation"]["field"], "rr1")
        self.assertEqual(summary["completeness"]["gusts"]["field"], "raf")
        self.assertIsNone(summary["completeness"]["rh"]["field"])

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
                return Response([{"type": "Feature", "geometry": {"type": "Point", "coordinates": [5.5, 43.38]},
                                  "properties": {"validity_time": params["date"], "t": 290, "u": None}}])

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
        self.assertNotIn("apikey", report["six_minute"]["sample_record"])
        hourly = [c[1]["date"] for c in calls if c[0] == "/station/horaire"]
        self.assertEqual(hourly[0], "2026-12-26T13:00:00Z")
        self.assertEqual(hourly[-1], "2026-12-27T12:00:00Z")
        self.assertEqual(verify.report_status(report), "verified")

    def test_missing_secret_is_unverified_and_does_not_make_requests(self):
        with patch.object(verify.requests, "Session", side_effect=AssertionError):
            result = verify.france_observations("", {}, NOW)
        self.assertEqual(result["status"], "unverified")

    def test_archive_resources_include_previous_year_when_window_crosses_year(self):
        resources = [{"title": f"HOR_departement_13_periode_{years}", "url": "https://example.test/data"}
                     for years in ("2023-2024", "2025-2026", "2027-2028")]
        resources.append({"title": "HOR_departement_130_periode_2027-2028", "url": "https://example.test/data"})
        selected = verify.climate_resources(resources, datetime(2027, 1, 10, tzinfo=timezone.utc))
        self.assertEqual([r["title"] for r in selected],
                         ["HOR_departement_13_periode_2025-2026", "HOR_departement_13_periode_2027-2028"])
        self.assertIsNotNone(verify.climate_period({"title": "other", "url": "https://example.test/H_13_2025-2026.csv.gz"}))

    def test_climate_stream_counts_station_rows_and_marks_missing_columns(self):
        compressed = gzip.compress(b"NUM_POSTE;AAAAMMJJHH;T;U\n"
                                   b"13000001;2026122710;9.2;\n"
                                   b"13000001;2026122711;;55\n"
                                   b"13000001;2020010100;3;20\n")
        resource = {"title": "HOR_departement_13_periode_2025-2026",
                    "url": "https://example.test/data.csv.gz", "filesize": len(compressed)}
        complement = {"title": "HOR-COMP_departement_13_periode_2025-2026",
                      "url": "https://example.test/comp.csv.gz"}

        class FakeResponse:
            def __init__(self, resource_list=None):
                self.raw = io.BytesIO(compressed)
                self.headers = {}
                self.resource_list = resource_list

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def raise_for_status(self):
                pass

            def json(self):
                return {"resources": self.resource_list}

        def fake_get(url, **kwargs):
            if url == verify.CLIMATE_DATASETS["primary"]:
                return FakeResponse([resource])
            if url == verify.CLIMATE_DATASETS["complementary"]:
                return FakeResponse([complement])
            return FakeResponse()

        observations = {"regions": {"r": {"recommendations": [{"id": "13000001"}]}}}
        with patch.object(verify.requests, "get", side_effect=fake_get):
            report = verify.climate_archive(observations, NOW)
        station = report["stations"]["13000001"]
        self.assertTrue(station["appears_in_file"])
        self.assertEqual(station["rows"], 2)
        self.assertAlmostEqual(station["completeness"]["temperature"], round(1 / 720, 3))
        self.assertIsNone(station["completeness"]["precipitation"])
        self.assertEqual(report["files"][0]["columns"], ["NUM_POSTE", "AAAAMMJJHH", "T", "U"])
        self.assertEqual(report["datasets"]["primary"]["current_files"][0]["title"], resource["title"])
        self.assertEqual(report["datasets"]["complementary"]["current_files"][0]["title"], complement["title"])
        self.assertEqual(report["files"][0]["name"], "data.csv.gz")
        self.assertEqual({f["dataset"] for f in report["files"]}, {"primary", "complementary"})

    def test_ecmwf_grid_is_reported_even_if_gust_lookup_fails(self):
        class FakeClient:
            messages = b"lsm\nz\n"

            def __init__(self, **kwargs):
                pass

            def latest(self, **kwargs):
                if kwargs["param"] == "10fg":
                    raise ValueError("unavailable")
                return NOW

            def retrieve(self, **kwargs):
                if kwargs["levtype"] != "sfc":
                    raise ValueError("surface fields required")
                Path(kwargs["target"]).write_bytes(self.messages)

        def new_message(stream):
            return stream.readline().decode().strip() or None

        def nearest(handle, lat, lon, npoints):
            return [types.SimpleNamespace(lat=lat + i * 0.1, lon=lon, distance=i,
                                          value=(0 if i == 0 else
                                                 0.5 if handle == "lsm" else 980.665))
                    for i in range(npoints)]

        eccodes = types.ModuleType("eccodes")
        eccodes.codes_grib_new_from_file = new_message
        eccodes.codes_get = lambda handle, key: {
            "shortName": handle, "typeOfLevel": "surface", "level": 0, "step": 0,
            "units": "m**2 s**-2" if handle == "z" else "(0 - 1)",
        }[key]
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
            sea, cell = result[resolution]["cells"]["fr-calanques"][:2]
            self.assertEqual(sea["land_fraction"], 0)
            self.assertEqual(sea["elevation_m"], 0)
            self.assertEqual(cell["land_fraction"], 0.5)
            self.assertAlmostEqual(cell["elevation_m"], 100)
            self.assertEqual(result[resolution]["field_metadata"]["z"]["typeOfLevel"], "surface")

        old_get = eccodes.codes_get
        eccodes.codes_get = lambda handle, key: ("isobaricInhPa" if handle == "z" and key == "typeOfLevel"
                                                 else old_get(handle, key))
        with patch.dict("sys.modules", {"eccodes": eccodes, "ecmwf": parent, "ecmwf.opendata": module}):
            result = verify.provence_ecmwf()
        self.assertEqual(result["0p25"]["status"], "failed")
        eccodes.codes_get = old_get
        FakeClient.messages = b"lsm\nz\nz\n"
        with patch.dict("sys.modules", {"eccodes": eccodes, "ecmwf": parent, "ecmwf.opendata": module}):
            result = verify.provence_ecmwf()
        self.assertEqual(result["0p25"]["status"], "failed")

    def test_markdown_exposes_failures_and_unverified(self):
        report = {"generated_utc": NOW.isoformat(), "checks": {
            "provence_elevation": {"x": {"status": "failed"}},
            "meteofrance_observations": {"status": "unverified", "reason": "missing key"},
        }}
        md = verify.markdown_report(report)
        self.assertIn("| provence_elevation | failed |", md)
        self.assertIn("| meteofrance_observations | unverified |", md)
        self.assertIn("missing key", md)

    def test_summary_uses_status_not_qualifying_notes(self):
        report = {"generated_utc": NOW.isoformat(), "checks": {
            "provence_openmeteo": {name: {"status": "verified",
                                         "note": "grid selection unverified"} for name in verify.REGIONS},
        }}
        self.assertIn("| provence_openmeteo | verified |", verify.markdown_report(report))
        report["checks"]["provence_openmeteo"]["fr-calanques"]["status"] = "unverified"
        self.assertIn("| provence_openmeteo | unverified |", verify.markdown_report(report))


if __name__ == "__main__":
    unittest.main()
