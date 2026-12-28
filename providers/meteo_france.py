"""Météo-France DPObs observations and department-13 hourly archive."""
from __future__ import annotations

import csv
import gzip
import io
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

import requests

from pipeline.errors import ObservationDownloadError, ParseError
from pipeline.physics import rh_from_dewpoint
from pipeline.timeutil import H, floor_hour, iso, parse
from .base import HourlySeries, ObservationProvider

log = logging.getLogger(__name__)
DPOBS = "https://public-api.meteofrance.fr/public/DPObs/v2"
DATASET = "https://www.data.gouv.fr/api/1/datasets/6569b4473bedf2e7abad3b72/"
LIVE_HOURS = 24
VARS = {
    "t": ("temp_c", lambda value: value - 273.15),
    "td": ("dewpoint_c", lambda value: value - 273.15),
    "u": ("rh", float),
    "rr1": ("precip_mm", float),
    "ff": ("wind_ms", float),
    "dd": ("wind_dir_deg", float),
    "raf": ("gust_ms", float),
}
OBSERVATION_VARS = tuple(normal for normal, _ in VARS.values())
_last_dpobs_request = None


def _features(payload):
    if isinstance(payload, list):
        features = payload
    elif isinstance(payload, dict) and payload.get("type") == "Feature":
        features = [payload]
    else:
        features = payload.get("features", []) if isinstance(payload, dict) else []
    return [dict(feature.get("properties") or {}) for feature in features
            if isinstance(feature, dict) and isinstance(feature.get("properties"), dict)]


def _float(value):
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (ValueError, TypeError):
        return None


def _observation_time(properties):
    for key in ("validity_time", "validite", "date", "timestamp"):
        value = properties.get(key)
        if value:
            try:
                return parse(value)
            except (TypeError, ValueError):
                continue
    return None


def _normalise_feature(properties):
    row = {}
    for raw, (normal, convert) in VARS.items():
        value = _float(properties.get(raw))
        row[normal] = convert(value) if value is not None else None
    if row["temp_c"] is not None and row["dewpoint_c"] is not None:
        row["dewpoint_c"] = min(row["temp_c"], row["dewpoint_c"])
    if row["temp_c"] is not None and row["dewpoint_c"] is not None:
        row["rh"] = rh_from_dewpoint(row["temp_c"], row["dewpoint_c"]) if row["rh"] is None else row["rh"]
    return row


class MeteoFranceObs(ObservationProvider):
    name = "meteofrance_obs"
    label = "Météo-France DPObs v2"

    def __init__(self, cfg):
        super().__init__(cfg)
        self.api_key = os.environ.get("METEOFRANCE_API_KEY")
        self.request_interval = 60.0 / 90.0

    def _get(self, params):
        global _last_dpobs_request
        if not self.api_key:
            raise ObservationDownloadError("METEOFRANCE_API_KEY is missing")
        for attempt in range(5):
            if _last_dpobs_request is not None:
                wait = self.request_interval - (time.monotonic() - _last_dpobs_request)
                if wait > 0:
                    time.sleep(wait)
            _last_dpobs_request = time.monotonic()
            try:
                response = requests.get(f"{DPOBS}/station/horaire", params=params,
                                        headers={"apikey": self.api_key}, timeout=60)
            except requests.RequestException as exc:
                raise ObservationDownloadError(f"Météo-France request failed: {exc}") from exc
            if response.status_code == 429:
                if attempt == 4:
                    raise ObservationDownloadError("Météo-France rate limit persisted after retries")
                try:
                    retry_after = float(response.headers.get("Retry-After", 2 ** attempt))
                except (TypeError, ValueError):
                    retry_after = 2 ** attempt
                time.sleep(min(120, max(self.request_interval, retry_after)))
                continue
            if response.status_code != 200:
                raise ObservationDownloadError(f"Météo-France HTTP {response.status_code}")
            try:
                return _features(response.json())
            except (ValueError, TypeError) as exc:
                raise ParseError(f"Météo-France GeoJSON: {exc}") from exc
        raise ObservationDownloadError("Météo-France request failed")

    def fetch(self, region, start, end, needed=None):
        if not self.api_key:
            raise ObservationDownloadError("METEOFRANCE_API_KEY is missing")
        live_start = max(start, end - timedelta(hours=LIVE_HOURS))
        station_ids = region["stations"]["fixed"]
        rows = {}
        used = {}
        counts = {station: 0 for station in station_ids}
        t = live_start
        while t < end:
            # Like IRM AWS, validity timestamps label the end of the hour; a value
            # at 10:00 UTC belongs to [09:00, 10:00) in the published timeline.
            key = iso(t)
            missing = set(OBSERVATION_VARS if needed is None else needed.get(key, ()))
            missing &= set(OBSERVATION_VARS)
            if not missing:
                t += H
                continue
            request_time = (t + H).astimezone(timezone.utc)
            for station in station_ids:
                if not missing:
                    break
                try:
                    features = self._get({"id_station": station,
                                          "date": request_time.strftime("%Y-%m-%dT%H:%M:%SZ"),
                                          "format": "geojson"})
                except ObservationDownloadError as exc:
                    log.warning("[Météo-France] station %s failed: %s", station, exc)
                    continue
                counts[station] += len(features)
                matched = [f for f in features if _observation_time(f) == request_time]
                if not matched:
                    continue
                normalized = _normalise_feature(matched[0])
                target = rows.setdefault(key, {})
                for var in tuple(missing):
                    value = normalized.get(var)
                    if value is not None:
                        target[var] = value
                        missing.discard(var)
                        used.setdefault(var, set()).add(station)
            t += H
        for station, count in counts.items():
            log.info("[Météo-France] station %s returned %d records", station, count)
        if not rows:
            raise ObservationDownloadError("Météo-France returned no usable hourly observations")
        for row in rows.values():
            row.setdefault("cloud_pct", None)
            row.setdefault("sw_wm2", None)
        sources = {var: f"{self.label}: " + ", ".join(sorted(stations)) if stations else self.label
                   for var, stations in used.items()}
        for var in ("temp_c", "dewpoint_c", "rh", "precip_mm", "wind_ms", "wind_dir_deg", "gust_ms"):
            sources.setdefault(var, self.label)
        last = max((key for key, row in rows.items() if row.get("temp_c") is not None), default=None)
        return HourlySeries(kind="observation", provider=self.name, label=self.label, hours=rows,
                            sources=sources,
                            meta={"station": None, "last_complete_hour": last, "provisional": True})


@lru_cache(maxsize=2)
def _parse_archive(content):
    try:
        body = gzip.decompress(content)
        reader = csv.DictReader(io.TextIOWrapper(io.BytesIO(body), encoding="utf-8-sig"), delimiter=";")
        rows = {}
        for row in reader:
            station = row.get("NUM_POSTE") or row.get("ID")
            try:
                timestamp = datetime.strptime(row["AAAAMMJJHH"], "%Y%m%d%H").replace(tzinfo=timezone.utc)
            except (KeyError, TypeError, ValueError):
                continue
            rows.setdefault((str(station), iso(timestamp - H)), row)
        return rows
    except (OSError, EOFError, csv.Error) as exc:
        raise ParseError(f"Météo-France archive CSV: {exc}") from exc


@lru_cache(maxsize=2)
def _archive_rows(url):
    response = requests.get(url, timeout=120)
    response.raise_for_status()
    return _parse_archive(response.content)


def archive_url(now):
    response = requests.get(DATASET, timeout=60)
    response.raise_for_status()
    resources = response.json().get("resources", [])
    for resource in resources:
        url = resource.get("url", "")
        filename = urlsplit(url).path.rsplit("/", 1)[-1]
        if re.fullmatch(r"H_13_latest-\d{4}-\d{4}\.csv\.gz", filename):
            return url
    raise ObservationDownloadError("Department 13 hourly archive file not found in data.gouv.fr catalog")


class MeteoFranceArchive(ObservationProvider):
    name = "meteofrance_archive"
    label = "Météo-France département 13 hourly archive"

    def fetch(self, region, start, end, needed=None):
        cutoff = end - timedelta(hours=LIVE_HOURS)
        if needed is None:
            needed = {iso(t): set(OBSERVATION_VARS) for t in
                      (start + H * i for i in range(max(0, int((end - start) / H))))}
        needed = {key: set(values) & set(OBSERVATION_VARS) for key, values in needed.items()
                  if parse(key) < cutoff}
        needed = {key: values for key, values in needed.items() if values}
        if not needed:
            raise ObservationDownloadError("No missing archive hours older than 24 hours")
        try:
            day = end.astimezone(timezone.utc).date().isoformat()
            cache_dir = Path(os.environ.get("CCA_ARCHIVE_CACHE_DIR", "work/meteofrance-archive"))
            cache_dir.mkdir(parents=True, exist_ok=True)
            cache_file = cache_dir / f"department-13-{day}.csv.gz"
            if cache_file.exists():
                rows = _parse_archive(cache_file.read_bytes())
            else:
                url = archive_url(end)
                response = requests.get(url, timeout=120)
                response.raise_for_status()
                cache_file.write_bytes(response.content)
                rows = _parse_archive(response.content)
        except (requests.RequestException, ValueError) as exc:
            raise ObservationDownloadError(f"Météo-France archive unavailable: {exc}") from exc
        stations = region["stations"]["fixed"]
        output = {}
        for key, missing in needed.items():
            for station in stations:
                source = rows.get((station, key))
                if source is None:
                    continue
                values = {
                    "temp_c": _float(source.get("T")),
                    "dewpoint_c": _float(source.get("TD")),
                    "rh": _float(source.get("U")),
                    "precip_mm": _float(source.get("RR1")),
                    "wind_ms": _float(source.get("FF")),
                    "wind_dir_deg": _float(source.get("DD")),
                    "gust_ms": _float(source.get("FXI")),
                }
                values = {var: value for var, value in values.items() if var in missing and value is not None}
                if not values:
                    continue
                output[key] = values
                break
        if not output:
            raise ObservationDownloadError("No matching department 13 station rows in archive")
        for row in output.values():
            row["cloud_pct"] = row["sw_wm2"] = None
        last = max((key for key, row in output.items() if row.get("temp_c") is not None), default=None)
        sources = {var: self.label for var in ("temp_c", "dewpoint_c", "rh", "precip_mm", "wind_ms",
                                                "wind_dir_deg", "gust_ms")}
        return HourlySeries(kind="observation", provider=self.name, label=self.label, hours=output,
                            sources=sources, meta={"station": None, "last_complete_hour": last,
                                                   "provisional": False})
