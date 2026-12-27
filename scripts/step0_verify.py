#!/usr/bin/env python3
"""Step 0 data-source verification.

Run via the manual `step0-verify` workflow. Reports and sanitized observation
fixtures are artifacts; they are not application fixtures or committed files.
Exit code 1 if a check fails. Missing credentials are reported as unverified.
"""
import json
import math
import os
import re
import sys
import tempfile
import time
import csv
import gzip
import io
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit
from datetime import datetime, timedelta, timezone

import requests

NAMUR = (50.47, 4.87)
WANTED = ["2t", "2d", "tp", "10u", "10v", "tcc", "ssrd"]
REPORT = {"generated_utc": datetime.now(timezone.utc).isoformat(), "checks": {}}
UA = {"User-Agent": "climbing-conditions-advisor-step0/1.0"}
WFS = "https://opendata.meteo.be/service/ows"


def check(name):
    def deco(fn):
        def run():
            t0 = time.time()
            try:
                REPORT["checks"][name] = {"ok": True, **(fn() or {})}
            except Exception as e:
                # Exceptions may contain a request URL or headers; never record them.
                REPORT["checks"][name] = {"ok": False, "error_type": type(e).__name__}
            REPORT["checks"][name]["seconds"] = round(time.time() - t0, 1)
        return run
    return deco


@check("ecmwf_client_0p25")
def ecmwf_client():
    from ecmwf.opendata import Client
    out = {}
    c = Client(source="ecmwf", model="ifs", resol="0p25")
    req = dict(type="fc", stream="oper", param=WANTED)
    latest_any = c.latest(**req, step=0)
    latest_long = c.latest(**req, step=120)
    out["latest_run_any"] = latest_any.isoformat()
    out["latest_run_reaching_120h"] = latest_long.isoformat()
    with tempfile.TemporaryDirectory() as d:
        target = os.path.join(d, "t.grib2")
        c.retrieve(**req, step=[0, 3, 6, 120], date=latest_long, target=target)
        out["bytes_for_7_params_x_4_steps"] = os.path.getsize(target)
        import eccodes
        found, meta = set(), {}
        with open(target, "rb") as f:
            while (h := eccodes.codes_grib_new_from_file(f)) is not None:
                sn = eccodes.codes_get(h, "shortName")
                found.add(sn)
                meta.setdefault(sn, {k: eccodes.codes_get(h, k) for k in ("units", "stepType", "Ni", "Nj")})
                eccodes.codes_release(h)
        out["shortNames_found"] = sorted(found)
        out["missing"] = sorted(set(WANTED) - found)
        out["field_meta"] = meta
    return out


@check("ecmwf_direct_index_fallback")
def ecmwf_direct():
    now = datetime.now(timezone.utc)
    for back in range(0, 48, 6):
        run = (now - timedelta(hours=back)).replace(minute=0, second=0, microsecond=0)
        run = run.replace(hour=run.hour - run.hour % 6)
        url = (f"https://data.ecmwf.int/forecasts/{run:%Y%m%d}/{run:%H}z/ifs/0p25/oper/"
               f"{run:%Y%m%d%H%M%S}-0h-oper-fc.index")
        if requests.head(url, headers=UA, timeout=30).status_code == 200:
            idx = requests.get(url, headers=UA, timeout=60).text.splitlines()
            params = sorted({json.loads(l).get("param") for l in idx if l.strip()})
            return {"run": run.isoformat(), "index_url": url, "wanted_present": [p for p in WANTED if p in params]}
    raise RuntimeError("no index file found in last 48 h")


@check("ecmwf_0p1_available")
def ecmwf_0p1():
    from ecmwf.opendata import Client
    d = Client(source="ecmwf", model="ifs", resol="0p1").latest(type="fc", stream="oper", param="2t", step=0, levtype="sfc")
    return {"latest_0p1_run": d.isoformat()}


@check("irm_wfs_capabilities")
def irm_caps():
    r = requests.get(WFS, params=dict(service="WFS", version="2.0.0", request="GetCapabilities"), headers=UA, timeout=60)
    r.raise_for_status()
    layers = ["aws:aws_10min", "aws:aws_1hour", "aws:aws_station", "synop:synop_data"]
    return {"http": r.status_code, "layers_present": {l: (l in r.text) for l in layers}}


@check("irm_aws_10min_schema")
def irm_schema():
    r = requests.get(WFS, params=dict(service="WFS", version="2.0.0", request="DescribeFeatureType",
                                      typeNames="aws:aws_10min"), headers=UA, timeout=60)
    r.raise_for_status()
    names = re.findall(r'name="([A-Za-z0-9_]+)"', r.text)
    used = ["temp_dry_shelter_avg", "humidity_rel_shelter_avg", "precip_quantity", "wind_speed_10m",
            "short_wave_from_sky_avg", "code", "timestamp"]
    return {"all_fields": names, "used_fields_present": {f: f in names for f in used}}


@check("irm_stations_dynamic")
def irm_stations():
    r = requests.get(WFS, params=dict(service="WFS", version="2.0.0", request="GetFeature", typeNames="aws:aws_station",
                                      outputFormat="application/json", srsName="EPSG:4326"), headers=UA, timeout=60)
    r.raise_for_status()
    rows = []
    for f in r.json()["features"]:
        c = f["geometry"]["coordinates"]
        lon, lat = (c[0], c[1]) if abs(c[0]) < abs(c[1]) else (c[1], c[0])
        p1, p2 = math.radians(lat), math.radians(NAMUR[0])
        a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(NAMUR[1] - lon) / 2) ** 2
        rows.append({**{k: f["properties"].get(k) for k in ("code", "name", "altitude", "date_end")},
                     "km_from_namur": round(6371 * 2 * math.asin(math.sqrt(a)), 1)})
    rows.sort(key=lambda x: x["km_from_namur"])
    return {"n_stations": len(rows), "nearest_5": rows[:5]}


@check("irm_aws_10min_latest")
def irm_latest():
    near = REPORT["checks"].get("irm_stations_dynamic", {}).get("nearest_5", [{}])[0].get("code")
    since = (datetime.now(timezone.utc) - timedelta(hours=6)).strftime("%Y-%m-%dT%H:%M:%SZ")
    r = requests.get(WFS, headers=UA, timeout=60, params=dict(
        service="WFS", version="2.0.0", request="GetFeature", typeNames="aws:aws_10min",
        outputFormat="application/json", CQL_FILTER=f"code={near} AND timestamp>='{since}'"))
    props = [f["properties"] for f in r.json().get("features", [])]
    ts = sorted(str(x.get("timestamp")) for x in props)
    return {"station": near, "n_records_6h": len(props), "latest_timestamp": ts[-1] if ts else None}


@check("irm_alaro_forecast_listing")
def irm_alaro():
    r = requests.get("https://opendata.meteo.be/ftp/forecasts/alaro_40l/", headers=UA, timeout=60)
    r.raise_for_status()
    return {"entries": re.findall(r'href="([^"?/][^"]*)"', r.text)[:15]}


@check("open_meteo_ecmwf_hourly")
def open_meteo():
    hourly = "temperature_2m,dew_point_2m,relative_humidity_2m,precipitation,wind_speed_10m,cloud_cover,shortwave_radiation"
    r = requests.get("https://api.open-meteo.com/v1/forecast", headers=UA, timeout=60, params=dict(
        latitude=NAMUR[0], longitude=NAMUR[1], hourly=hourly, models="ecmwf_ifs025", forecast_days=6,
        past_days=3, wind_speed_unit="ms", timezone="UTC"))
    h = r.json().get("hourly", {})
    return {"http": r.status_code, "vars_returned": sorted(k for k in h if k != "time"),
            "n_hours": len(h.get("time", [])), "first_time": (h.get("time") or [None])[0]}


REGIONS = {
    "fr-calanques": (43.21, 5.45),
    "fr-sainte-victoire": (43.53, 5.60),
}
# UNVERIFIED live in this change: endpoint availability, query parameters,
# response schemas, and archive resource naming. Workflow results must confirm them.
DP = "https://public-api.meteofrance.fr/public/DPObs/v2"
ELEVATION_URL = "https://api.open-meteo.com/v1/elevation"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
CLIMATE_DATASET = "https://www.data.gouv.fr/api/1/datasets/6569b4473bedf2e7abad3b72/"
CLIMATE_DATASETS = {
    "primary": CLIMATE_DATASET,
    "complementary": "https://www.data.gouv.fr/api/1/datasets/donnees-climatologiques-de-base-horaires-stations-complementaires/",
}
FIXTURES = Path("step0_fixtures")
VARIABLES = {
    "temperature": ("t",),
    "rh": ("u",),
    "dewpoint": ("td",),
    "precipitation": ("rr1", "rr_per"),
    "wind_speed": ("ff",),
    "wind_direction": ("dd",),
    "gusts": ("raf", "fxi10"),
    "radiation": ("ray_glo01",),
    "sunshine": ("insolh",),
}
# Field mappings and units below are candidates, not verified until confirmed
# from a live schema and documentation; they are not used to convert values.
CLIMATE_VARIABLES = {
    "temperature": ("T",), "rh": ("U",), "dewpoint": ("TD",),
    "precipitation": ("RR1",), "wind_speed": ("FF",),
    "wind_direction": ("DD",), "gusts": ("FXI", "FXI10"),
    "radiation": ("GLOT",), "sunshine": ("INS",),
}


class VerificationError(Exception):
    pass


def safe_error(exc):
    """Only publish controlled error categories, never exception contents."""
    if isinstance(exc, VerificationError) and exc.args and re.fullmatch(
        r"[A-Za-z0-9 _/.-]{1,120}", str(exc.args[0])
    ):
        return str(exc.args[0])
    return type(exc).__name__


def clean(value, secret):
    if isinstance(value, dict):
        return {clean(k, secret): clean(v, secret) for k, v in value.items()
                if str(k).lower() not in ("apikey", "authorization", "cookie", "set-cookie")}
    if isinstance(value, list):
        return [clean(v, secret) for v in value]
    if isinstance(value, str):
        for token in (secret, quote(secret, safe="") if secret else ""):
            if token:
                value = value.replace(token, "[redacted]")
        return value
    return value


def write_fixture(name, response, secret):
    """Store only bodies, never headers/URLs; refuse suspicious content."""
    body = response.content
    tokens = [secret.encode(), quote(secret, safe="").encode()] if secret else []
    if any(token and token in body for token in tokens):
        raise VerificationError("Fixture contains credential and was not saved")
    if re.search(rb"(?i)(authorization|apikey|cookie|access_token|client_secret|password)", body):
        raise VerificationError("Fixture contains sensitive metadata and was not saved")
    FIXTURES.mkdir(exist_ok=True)
    suffix = ".json" if body.lstrip().startswith((b"{", b"[")) else ".csv"
    (FIXTURES / (name + suffix)).write_bytes(body)


def parse_response(response):
    """Return observed records for GeoJSON, JSON arrays, or delimited text."""
    text = response.content.decode("utf-8-sig")
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        try:
            dialect = csv.Sniffer().sniff(text[:4096], delimiters=";,\t")
        except csv.Error:
            raise VerificationError("Unsupported response format") from None
        rows = list(csv.DictReader(io.StringIO(text), dialect=dialect))
        return "csv", rows, {}
    units = payload.get("units", {}) if isinstance(payload, dict) else {}
    is_geojson = (isinstance(payload, dict) and
                  (payload.get("type") == "Feature" or isinstance(payload.get("features"), list)))
    if isinstance(payload, list):
        records = payload
        is_geojson = bool(records) and all(isinstance(item, dict) and item.get("type") == "Feature"
                                           for item in records)
    elif isinstance(payload, dict) and isinstance(payload.get("features"), list):
        records = payload["features"]
    elif isinstance(payload, dict) and payload.get("type") == "Feature":
        records = [payload]
    elif isinstance(payload, dict):
        records = [payload]
    else:
        raise VerificationError("Unsupported response format")
    if is_geojson:
        rows = []
        for feature in records:
            if not isinstance(feature, dict) or not isinstance(feature.get("properties"), dict):
                raise VerificationError("Unsupported response records")
            row = dict(feature.get("properties") or {})
            geometry = feature.get("geometry") or {}
            coords = geometry.get("coordinates")
            if geometry.get("type") == "Point" and isinstance(coords, list) and len(coords) >= 2:
                row["_geojson_lon"], row["_geojson_lat"] = coords[:2]
            rows.append(row)
    else:
        rows = records
    if not all(isinstance(row, dict) for row in rows):
        raise VerificationError("Unsupported response records")
    return "geojson" if is_geojson else "json", rows, units


def field(row, *names):
    by_name = {str(k).lower(): v for k, v in row.items()}
    for name in names:
        if name.lower() in by_name:
            return by_name[name.lower()]
    return None


def number(value):
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (ValueError, TypeError):
        return None


def distance(lat1, lon1, lat2, lon2):
    a = (math.sin(math.radians(lat2 - lat1) / 2) ** 2
         + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2))
         * math.sin(math.radians(lon2 - lon1) / 2) ** 2)
    return 12742 * math.asin(min(1, math.sqrt(a)))


class ObservationClient:
    def __init__(self, secret, session=None, clock=time.monotonic, sleep=time.sleep):
        self.secret = secret
        self.session = session or requests.Session()
        self.clock, self.sleep = clock, sleep
        self.last_request = None

    def get(self, endpoint, params=None):
        for attempt in range(5):
            if self.last_request is not None:
                self.sleep(max(0, 1.05 - (self.clock() - self.last_request)))
            self.last_request = self.clock()
            try:
                response = self.session.get(DP + endpoint, params=params,
                                            headers={"apikey": self.secret},
                                            timeout=60, allow_redirects=False)
            except requests.RequestException:
                raise VerificationError("Observation request failed") from None
            if response.status_code == 429:
                if attempt == 4:
                    raise VerificationError("Observation rate limit exceeded")
                retry = number(response.headers.get("Retry-After"))
                self.sleep(min(120, max(1.05, retry if retry is not None else 2 ** attempt)))
                continue
            if response.status_code != 200:
                raise VerificationError(f"Observation HTTP {response.status_code}")
            return response
        raise VerificationError("Observation request failed")


def station_records(rows, point, elevation):
    stations = []
    for row in rows:
        # UNVERIFIED aliases: preserve the original list schema in the report.
        lat = number(field(row, "latitude", "lat", "_geojson_lat"))
        lon = number(field(row, "longitude", "lon", "_geojson_lon"))
        ident = field(row, "id_station", "id-station", "id", "numero")
        if lat is None or lon is None or ident is None or not re.fullmatch(r"\d{8}", str(ident)):
            continue
        km = distance(point[0], point[1], lat, lon)
        if km > 40:
            continue
        active = field(row, "active", "actif")
        if active is False or str(active).lower() in ("false", "0", "non"):
            continue
        altitude = number(field(row, "altitude", "alti"))
        delta = altitude - elevation if altitude is not None and elevation is not None else None
        stations.append({
            "id": str(ident), "name": field(row, "nom_usuel", "nom", "name", "nom_station"),
            "lat": lat, "lon": lon, "altitude_m": altitude,
            "distance_km": round(km, 2), "altitude_difference_m": round(delta, 1) if delta is not None else None,
            "altitude_flag_over_200m": abs(delta) > 200 if delta is not None else "unverified",
            "active": True if active is True or str(active).lower() in ("true", "1", "oui") else "unverified",
            "maritime": "unverified", "urban": "unverified",
        })
    return sorted(stations, key=lambda x: x["distance_km"])


def timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        t = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return t.astimezone(timezone.utc) if t.tzinfo else None
    except ValueError:
        return None


def measurement_summary(samples, expected_times, interval, now):
    """Count only unique returned validity times close to requested slots."""
    fields, types, nulls, units, formats = set(), {}, {}, {}, set()
    matched, latest, response_count, sample_record = {}, None, 0, None
    for requested, response_format, rows, observed_units in samples:
        formats.add(response_format)
        if isinstance(observed_units, dict):
            units.update(observed_units)
        for row in rows:
            row = {k: v for k, v in row.items() if not k.startswith("_geojson_")}
            if sample_record is None:
                sample_record = row
            response_count += 1
            fields.update(row)
            for name, value in row.items():
                types.setdefault(name, set()).add(type(value).__name__)
                if value is None or value == "":
                    nulls[name] = nulls.get(name, 0) + 1
            valid = timestamp(field(row, "validity_time"))
            if valid is None:
                continue
            latest = max(latest, valid) if latest else valid
            if abs((valid - requested).total_seconds()) <= interval.total_seconds() / 2:
                matched[valid] = row
    completeness = {}
    for variable, aliases in VARIABLES.items():
        present = next((name for alias in aliases for name in sorted(fields)
                        if name.lower() == alias), None)
        count = sum(1 for row in matched.values() if present is not None
                    and field(row, present) not in (None, ""))
        completeness[variable] = {
            "field": present, "non_null": count, "expected": len(expected_times),
            "fraction": round(count / len(expected_times), 3) if expected_times else None,
            "mapping": "unverified",
        }
    return {
        "format": sorted(formats), "fields": sorted(fields),
        "sample_record": sample_record,
        "types": {k: sorted(v) for k, v in sorted(types.items())},
        "null_counts": nulls, "response_records": response_count,
        "unique_matching_timestamps": len(matched), "completeness": completeness,
        "units": units if units else "unverified; response contains no units metadata",
        "timestamp": "validity_time; timezone requires explicit offset; period start/end unverified",
        "latest_validity_time": latest.isoformat() if latest else None,
        "latency_seconds": round((now - latest).total_seconds()) if latest else None,
    }


def region_elevations():
    results = {}
    for name, (lat, lon) in REGIONS.items():
        try:
            r = requests.get(ELEVATION_URL, params={"latitude": lat, "longitude": lon}, timeout=60)
            r.raise_for_status()
            values = r.json()["elevation"]
            elevation = number(values[0])
            if elevation is None:
                raise VerificationError("Elevation missing")
            results[name] = {"status": "verified", "elevation_m": elevation}
        except (requests.RequestException, ValueError, KeyError, IndexError, VerificationError) as exc:
            results[name] = {"status": "failed", "error": safe_error(exc)}
    return results


def france_observations(secret, elevations, now, clock_utc=None):
    if not secret:
        return {"status": "unverified", "reason": "METEOFRANCE_API_KEY is missing", "regions": {}}
    if clock_utc is None:
        clock_utc = lambda: datetime.now(timezone.utc)
    client = ObservationClient(secret)
    result = {"status": "verified", "regions": {}, "notes": [
        "Station field aliases and variable mappings are unverified.",
        "The station date query parameter is unverified until confirmed against Swagger.",
        "Maritime and urban classifications require independent geographic verification.",
        "Period start/end and field units are unverified unless independently documented.",
    ]}
    try:
        response = client.get("/liste-stations")
        fmt, rows, _ = parse_response(response)
        write_fixture("liste-stations", response, secret)
        result["station_list"] = {
            "format": fmt, "columns": sorted({k for row in rows for k in row if not k.startswith("_geojson_")}),
            "sample_rows": rows[:3], "count": len(rows),
            "selection_note": "unverified aliases; rows without recognizable 8-digit IDs and coordinates are omitted",
        }
    except Exception as exc:
        return {"status": "failed", "error": safe_error(exc), "regions": {}}
    if not rows:
        result.update(status="failed", error="Station list is empty")
        return result
    hours = sorted(now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=i)
                   for i in range(24))
    cache = {}
    saved = set()

    def collect(station, endpoint, times, interval, fixture):
        samples, errors = [], {}
        for when in times:
            key = (station, endpoint, when)
            if key not in cache:
                try:
                    response = client.get(endpoint, {
                        "id_station": station, "date": when.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "format": "geojson",
                    })
                    parsed = parse_response(response)
                    if fixture not in saved:
                        write_fixture(fixture, response, secret)
                        saved.add(fixture)
                    cache[key] = parsed
                except Exception as exc:
                    cache[key] = safe_error(exc)
            record = cache[key]
            if isinstance(record, str):
                errors[record] = errors.get(record, 0) + 1
            else:
                samples.append((when, *record))
        summary = measurement_summary(samples, times, interval, clock_utc())
        summary["sample_record"] = clean(summary["sample_record"], secret)
        summary["request_errors"] = errors
        summary["status"] = ("failed" if len(samples) != len(times) else
                             "verified" if summary["unique_matching_timestamps"] else "unverified")
        return summary

    for name, point in REGIONS.items():
        elevation = elevations.get(name, {}).get("elevation_m")
        stations = station_records(rows, point, elevation)
        result["regions"][name] = {
            "point": list(point), "point_elevation_m": elevation,
            "stations_within_40km": stations,
            "status": "verified" if stations else "unverified",
        }
        for station in stations[:5]:
            station["hourly"] = collect(station["id"], "/station/horaire", hours,
                                        timedelta(hours=1), "station-horaire")
        measured = [s for s in stations[:5] if s["hourly"]["unique_matching_timestamps"]]
        def rank_score(station):
            fractions = [x["fraction"] or 0 for x in station["hourly"]["completeness"].values()]
            delta = station["altitude_difference_m"]
            return sum(fractions) / len(fractions) - (min(abs(delta) / 1000, 1) * 0.1 if delta is not None else 0)
        measured.sort(key=lambda s: (-rank_score(s), s["distance_km"]))
        result["regions"][name]["ranking_method"] = (
            "Mean availability across candidate variables minus an altitude penalty of up to 0.1 "
            "per 1000 m; ties use distance. Mappings and activity require verification."
        )
        result["regions"][name]["recommendations"] = [
            {"id": s["id"], "name": s["name"], "role": "primary" if i == 0 else "fallback",
             "score": round(rank_score(s), 3),
             "status": "provisional; station activity, geography and field mappings unverified"}
            for i, s in enumerate(measured)
        ]
    candidates = [s for region in result["regions"].values()
                  for s in region["stations_within_40km"][:5]
                  if s["hourly"]["unique_matching_timestamps"]]
    if candidates:
        end = clock_utc().replace(second=0, microsecond=0)
        end -= timedelta(minutes=end.minute % 6)
        times = sorted(end - timedelta(minutes=6 * i) for i in range(240))
        result["six_minute"] = {
            "station_id": candidates[0]["id"],
            **collect(candidates[0]["id"], "/station/infrahoraire-6m", times,
                      timedelta(minutes=6), "station-infrahoraire-6m"),
        }
    else:
        result["six_minute"] = {"status": "unverified", "reason": "No hourly station data"}
    if any(s["hourly"]["status"] == "failed" for region in result["regions"].values()
           for s in region["stations_within_40km"][:5]) or result["six_minute"]["status"] == "failed":
        result["status"] = "failed"
    return result


def provence_openmeteo():
    result = {}
    names = ["temperature_2m", "relative_humidity_2m", "dew_point_2m", "precipitation",
             "wind_speed_10m", "wind_direction_10m", "wind_gusts_10m", "shortwave_radiation"]
    for region, (lat, lon) in REGIONS.items():
        try:
            r = requests.get(FORECAST_URL, params={
                "latitude": lat, "longitude": lon, "hourly": ",".join(names),
                "models": "ecmwf_ifs025", "forecast_days": 1, "timezone": "UTC",
                "wind_speed_unit": "ms",
            }, timeout=60)
            r.raise_for_status()
            data = r.json()
            if not isinstance(data, dict) or not isinstance(data.get("hourly"), dict):
                raise VerificationError("Unexpected Open-Meteo response")
            hourly = data.get("hourly", {})
            missing = sorted(set(names) - set(hourly))
            samples = {name: sum(value is not None for value in hourly.get(name, []))
                       if isinstance(hourly.get(name), list) else 0 for name in names}
            valid = all(data.get(k) is not None for k in ("latitude", "longitude", "elevation"))
            valid = valid and bool(hourly.get("time")) and not missing
            result[region] = {
                "status": ("failed" if not valid else
                           "unverified" if any(count == 0 for count in samples.values()) else "verified"),
                "returned_latitude": data.get("latitude"), "returned_longitude": data.get("longitude"),
                "returned_elevation_m": data.get("elevation"), "hourly_units": data.get("hourly_units"),
                "missing_fields": missing, "non_null_samples": samples,
                "note": "Response coordinates are reported by Open-Meteo; grid-selection method unverified.",
            }
        except (requests.RequestException, ValueError, KeyError, VerificationError) as exc:
            result[region] = {"status": "failed", "error": safe_error(exc)}
    return result


def provence_ecmwf():
    import eccodes
    from ecmwf.opendata import Client

    result = {}
    for resolution in ("0p25", "0p1"):
        try:
            c = Client(source="ecmwf", model="ifs", resol=resolution)
            request = {"type": "fc", "stream": "oper", "levtype": "sfc"}
            run = c.latest(**request, param="2t", step=0)
            try:
                gust_run = c.latest(**request, param="10fg", step=3)
                gust = {"status": "verified", "latest_run": gust_run.isoformat(),
                        "in_latest_run": gust_run == run}
            except Exception as exc:
                gust = {"status": "unverified", "error": safe_error(exc)}
            cells = {name: {} for name in REGIONS}
            metadata = {}
            with tempfile.TemporaryDirectory() as tmp:
                path = os.path.join(tmp, "mask.grib2")
                c.retrieve(**request, param=["lsm", "z"], step=0, date=run, target=path)
                with open(path, "rb") as f:
                    while (handle := eccodes.codes_grib_new_from_file(f)) is not None:
                        try:
                            short = eccodes.codes_get(handle, "shortName")
                            if short not in ("lsm", "z"):
                                continue
                            meta = {key: eccodes.codes_get(handle, key)
                                    for key in ("typeOfLevel", "level", "step", "units")}
                            if (short in metadata or meta["typeOfLevel"] != "surface"
                                    or meta["level"] != 0 or meta["step"] != 0
                                    or (short == "z" and meta["units"] != "m**2 s**-2")):
                                raise VerificationError("Unexpected mask or geopotential field")
                            metadata[short] = meta
                            for name, (lat, lon) in REGIONS.items():
                                near = eccodes.codes_grib_find_nearest(handle, lat, lon, npoints=4)
                                cells[name][short] = [{
                                    "latitude": p.lat, "longitude": p.lon,
                                    "value": p.value, "distance_km": p.distance,
                                } for p in near]
                        finally:
                            eccodes.codes_release(handle)
            for name in REGIONS:
                masks, heights = cells[name].get("lsm", []), cells[name].get("z", [])
                if len(masks) != 4 or len(heights) != 4:
                    raise VerificationError("Missing mask or geopotential grid")
                lookup = {(round(p["latitude"], 6), round(p["longitude"], 6)): p for p in heights}
                points = []
                for p in masks:
                    z = lookup.get((round(p["latitude"], 6), round(p["longitude"], 6)))
                    if z is None:
                        raise VerificationError("Mask and geopotential grids differ")
                    points.append({"latitude": p["latitude"], "longitude": p["longitude"],
                                   "distance_km": p["distance_km"], "land_fraction": p["value"],
                                   "elevation_m": z["value"] / 9.80665})
                cells[name] = points
            result[resolution] = {
                "status": "verified", "run": run.isoformat(),
                "gust": gust,
                "cells": cells, "field_metadata": metadata,
                "elevation_note": "surface step 0 geopotential divided by standard gravity 9.80665 m/s²",
            }
        except Exception as exc:
            result[resolution] = {"status": "failed", "error": safe_error(exc)}
    return result


def public_url(url):
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
        raise VerificationError("Invalid public resource URL")
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def climate_resources(resources, now):
    selected = []
    for resource in resources:
        match = climate_period(resource)
        if match and int(match.group(1)) <= now.year and int(match.group(2)) >= (now - timedelta(days=30)).year:
            selected.append(resource)
    return selected


def climate_period(resource):
    for text in (str(resource.get("title", "")), urlsplit(str(resource.get("url", ""))).path):
        match = re.search(r"(?i)(?:HOR(?:-COMP)?_departement_13_periode_|H_13_)(\d{4})-(\d{4})(?!\d)", text)
        if match:
            return match
    return None


def climate_archive(observations, now):
    recommendations = {
        r["id"] for region in observations.get("regions", {}).values()
        for r in region.get("recommendations", [])
    }
    try:
        resources = []
        datasets = {}
        for dataset, dataset_url in CLIMATE_DATASETS.items():
            response = requests.get(dataset_url, timeout=60)
            response.raise_for_status()
            catalog = response.json().get("resources")
            if not isinstance(catalog, list):
                raise VerificationError("Unknown climate dataset schema")
            selected = climate_resources(catalog, now)
            current = [r for r in selected if int(climate_period(r).group(1)) <= now.year
                       <= int(climate_period(r).group(2))]
            datasets[dataset] = {
                "status": "verified" if current else "unverified",
                "resource_count": len(catalog),
                "current_files": [{"title": r.get("title"),
                                   "name": urlsplit(r.get("url", "")).path.rsplit("/", 1)[-1]}
                                  for r in current],
            }
            resources.extend((dataset, resource) for resource in selected)
        if not any(d["current_files"] for d in datasets.values()):
            raise VerificationError("Current department 13 file not found")
        files = []
        counts = {s: {} for s in recommendations}
        seen = {s: set() for s in recommendations}
        present = set()
        available = set()
        start = now - timedelta(days=30)
        for dataset, resource in resources:
            url = resource["url"]
            with requests.get(url, timeout=120, stream=True) as r:
                r.raise_for_status()
                with gzip.GzipFile(fileobj=r.raw) as gz:
                    with io.TextIOWrapper(gz, encoding="utf-8-sig", newline="") as stream:
                        reader = csv.DictReader(stream, delimiter=";")
                        columns = reader.fieldnames or []
                        if "NUM_POSTE" not in columns or "AAAAMMJJHH" not in columns:
                            raise VerificationError("Unknown climate file schema")
                        aliases = {k: next((c for c in v if c in columns), None)
                                   for k, v in CLIMATE_VARIABLES.items()}
                        available.update(k for k, col in aliases.items() if col)
                        for row in reader:
                            sid = row.get("NUM_POSTE")
                            if sid not in recommendations:
                                continue
                            present.add(sid)
                            try:
                                t = datetime.strptime(row["AAAAMMJJHH"], "%Y%m%d%H").replace(tzinfo=timezone.utc)
                            except (ValueError, TypeError):
                                continue
                            if not start <= t < now or t in seen[sid]:
                                continue
                            seen[sid].add(t)
                            for variable, col in aliases.items():
                                if col and row.get(col) not in (None, ""):
                                    counts[sid][variable] = counts[sid].get(variable, 0) + 1
                files.append({"dataset": dataset, "title": resource.get("title"),
                              "name": urlsplit(url).path.rsplit("/", 1)[-1],
                              "url": public_url(url), "size_bytes": resource.get("filesize") or
                              number(r.headers.get("Content-Length")), "columns": columns, "mapping": aliases})
        years = set()
        for _, resource in resources:
            match = climate_period(resource)
            years.update(range(int(match.group(1)), int(match.group(2)) + 1))
        window_complete = all(year in years for year in range(start.year, now.year + 1))
        return {"status": "verified" if recommendations and window_complete else "unverified",
                "datasets": datasets, "files": files, "window_start_utc": start.isoformat(),
                "window_end_utc": now.isoformat(), "expected_hours": 720,
                "all_window_years_covered": window_complete,
                "stations": {s: {"appears_in_file": s in present, "appears_in_last_30_days": bool(seen[s]),
                                 "rows": len(seen[s]),
                                 "completeness": {v: round(counts[s].get(v, 0) / 720, 3)
                                                  if v in available and window_complete else None
                                                  for v in VARIABLES}}
                             for s in sorted(recommendations)},
                "note": "Column mappings are unverified; missing columns and incomplete windows "
                        "have unverified completeness."}
    except Exception as exc:
        return {"status": "failed", "error": safe_error(exc)}


def report_status(value):
    if isinstance(value, dict):
        if value.get("status") in ("failed", "unverified"):
            return value["status"]
        statuses = [report_status(v) for v in value.values()]
        if "failed" in statuses:
            return "failed"
        if "unverified" in statuses:
            return "unverified"
    elif isinstance(value, list):
        statuses = [report_status(v) for v in value]
        if "failed" in statuses:
            return "failed"
        if "unverified" in statuses:
            return "unverified"
    return "verified"


def markdown_report(report):
    lines = ["# Step 0 verification", "", f"Generated: {report['generated_utc']}", "",
             "## Summary", "", "| Check | Status |", "| --- | --- |"]
    for name, check_result in report["checks"].items():
        status = ("verified" if check_result["ok"] else "failed") if "ok" in check_result else report_status(check_result)
        lines.append(f"| {name} | {status} |")
    lines += ["", "## Provence details", "",
              "Unverified mappings, units and classifications must not be treated as confirmed.", ""]

    def table(headers, rows):
        def cell(value):
            if isinstance(value, (dict, list)):
                value = json.dumps(value, ensure_ascii=False, default=str)
            return str(value if value is not None else "unverified").replace("|", "\\|").replace("\n", " ")
        lines.extend(["| " + " | ".join(headers) + " |",
                      "| " + " | ".join("---" for _ in headers) + " |"])
        lines.extend("| " + " | ".join(cell(v) for v in row) + " |" for row in rows)
        lines.append("")

    checks = report["checks"]
    lines += ["### Open-Meteo and elevation", ""]
    table(["Region", "Elevation API", "Forecast response"], [
        (name, checks.get("provence_elevation", {}).get(name),
         checks.get("provence_openmeteo", {}).get(name)) for name in REGIONS])
    lines += ["### ECMWF nearest grid cells", ""]
    cell_rows = []
    for resolution, result in checks.get("provence_ecmwf", {}).items():
        for region, points in result.get("cells", {}).items():
            for point in points:
                cell_rows.append((resolution, region, point["latitude"], point["longitude"],
                                  point["distance_km"], point["land_fraction"], point["elevation_m"]))
    table(["Resolution", "Region", "Latitude", "Longitude", "Distance km", "Land fraction", "Elevation m"], cell_rows)
    table(["Resolution", "Status", "Run", "Field metadata", "Latest 10fg run", "10fg in latest run", "Error"], [
        (res, r.get("status"), r.get("run"), r.get("field_metadata"), r.get("gust", {}).get("latest_run"),
         r.get("gust", {}).get("in_latest_run"), r.get("error") or r.get("gust", {}).get("error"))
        for res, r in checks.get("provence_ecmwf", {}).items()])
    obs = checks.get("meteofrance_observations", {})
    lines += ["### Météo-France station list", ""]
    station_list = obs.get("station_list", {})
    table(["Item", "Result"], [(k, v) for k, v in station_list.items()] +
          [("status", obs.get("status")), ("reason", obs.get("reason") or obs.get("error")),
           ("notes", obs.get("notes"))])
    for name, region in obs.get("regions", {}).items():
        lines += [f"### {name} stations", ""]
        stations = region.get("stations_within_40km", [])
        table(["ID", "Name", "Lat", "Lon", "Altitude m", "Distance km", "Altitude Δ m",
               "Altitude >200m", "Active", "Maritime", "Urban"], [
            (s["id"], s["name"], s["lat"], s["lon"], s["altitude_m"], s["distance_km"],
             s["altitude_difference_m"], s["altitude_flag_over_200m"], s["active"],
             s["maritime"], s["urban"]) for s in stations])
        table(["Recommendation", "Station", "Score", "Status"], [
            (r["role"], r["id"], r["score"], r["status"]) for r in region.get("recommendations", [])])
        lines += [region.get("ranking_method", ""), ""]
        for station in stations[:5]:
            hourly = station.get("hourly", {})
            lines += [f"#### Hourly station {station['id']}", ""]
            table(["Item", "Result"], [(k, v) for k, v in hourly.items() if k != "completeness"])
            table(["Variable", "Observed field", "Non-null", "Expected", "Fraction", "Mapping"], [
                (v, d["field"], d["non_null"], d["expected"], d["fraction"], d["mapping"])
                for v, d in hourly.get("completeness", {}).items()])
    lines += ["### Six-minute station", ""]
    six = obs.get("six_minute", {})
    table(["Item", "Result"], [(k, v) for k, v in six.items() if k != "completeness"])
    table(["Variable", "Observed field", "Non-null", "Expected", "Fraction", "Mapping"], [
        (v, d["field"], d["non_null"], d["expected"], d["fraction"], d["mapping"])
        for v, d in six.get("completeness", {}).items()])
    lines += ["### Hourly climate archive", ""]
    climate = checks.get("climate_archive", {})
    table(["Item", "Result"], [(k, v) for k, v in climate.items() if k not in ("stations", "files")])
    table(["Dataset", "Resource title", "File", "URL", "Size bytes", "Columns", "Candidate mappings"], [
        (f["dataset"], f["title"], f["name"], f["url"], f["size_bytes"], f["columns"], f["mapping"])
        for f in climate.get("files", [])])
    table(["Station", "Present in file", "Present in window", "Hours", "Completeness (fraction of 720 hours)"], [
        (s, v["appears_in_file"], v["appears_in_last_30_days"], v["rows"], v["completeness"])
        for s, v in climate.get("stations", {}).items()])
    lines += ["### Existing source checks", ""]
    table(["Check", "Result"], [(name, value) for name, value in checks.items()
                               if "ok" in value])
    return "\n".join(lines)


if __name__ == "__main__":
    secret = os.environ.get("METEOFRANCE_API_KEY", "")
    checks = REPORT["checks"]
    try:
        for fn in (ecmwf_client, ecmwf_direct, ecmwf_0p1, irm_caps, irm_schema,
                   irm_stations, irm_latest, irm_alaro, open_meteo):
            fn()
        now = datetime.now(timezone.utc)
        checks["provence_elevation"] = region_elevations()
        checks["provence_openmeteo"] = provence_openmeteo()
        try:
            checks["provence_ecmwf"] = provence_ecmwf()
        except Exception as exc:
            checks["provence_ecmwf"] = {"status": "failed", "error": safe_error(exc)}
        checks["meteofrance_observations"] = france_observations(secret, checks["provence_elevation"], now)
        checks["climate_archive"] = climate_archive(checks["meteofrance_observations"], now)
    except Exception as exc:
        checks["verifier"] = {"status": "failed", "error": safe_error(exc)}
    safe_report = clean(REPORT, secret)
    Path("step0_report.json").write_text(json.dumps(safe_report, indent=2, ensure_ascii=False, default=str) + "\n")
    Path("step0_report.md").write_text(markdown_report(safe_report))
    sys.exit(1 if any((not c["ok"] if "ok" in c else report_status(c) == "failed")
                      for c in checks.values()) else 0)
