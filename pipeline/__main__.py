"""Command-line entry point:  python -m pipeline <command>

Stages (each one is a separate GitHub Actions step, so failures are easy to locate):
  fetch-previous      load the inputs of the currently published site (for reuse)
  fetch-forecast      newest ECMWF run (reused if already processed) -> fallback chain
  fetch-observations  latest IRM/KMI observations -> fallback chain
  site                assemble the static frontend into dist/
  score               timeline, wetness, scores, tips -> dist/data/*.json
  validate            sanity-check the generated JSON
  history             append compact calibration history (CSV)
  daily-history       quiet daily run: observations only, history only, no deploy
  update              everything above, in order (local convenience)
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import sys
import time
import csv
from datetime import timedelta
from pathlib import Path

from providers.base import HourlySeries
from providers.registry import FORECAST, OBSERVATION

from . import config, history
from .errors import (FallbackError, ForecastDownloadError, NoDataError, ObservationDownloadError,
                     ParseError, PipelineError, ValidationError)
from .process import process_region
from .timeutil import floor_hour, iso, parse, utcnow

ROOT = config.ROOT
WORK = Path(os.environ.get("CCA_WORK", ROOT / "work"))
DIST = Path(os.environ.get("CCA_DIST", ROOT / "dist"))
HISTORY = ROOT / "history"
log = logging.getLogger("pipeline")


def _cfg() -> dict:
    return {"regions": config.load_regions(), "scoring": config.load_scoring(),
            "pipeline": config.load_pipeline(), "tips": config.load_tips()}


def _read(p: Path):
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def _write(p: Path, obj, compact=True):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, ensure_ascii=False, separators=(",", ":") if compact else None,
                            indent=None if compact else 2), encoding="utf-8")


def _state() -> dict:
    return _read(WORK / "state.json") or {"warnings": {}, "new_run": False}


def _save_state(s):
    _write(WORK / "state.json", s, compact=False)


def _warn(state, region_id, msg):
    log.warning(msg)
    state.setdefault("warnings", {}).setdefault(region_id, []).append(msg)


def _failure(state, region_id, kind, failed, used):
    state.setdefault("provider_failures", {}).setdefault(region_id, []).append(
        {"kind": kind, "failed": failed, "used": used or "none"})


def _summary(command, elapsed):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as summary:
        summary.write(f"\n### {command} — {elapsed:.1f} s\n")
        if command in ("fetch-forecast", "fetch-observations"):
            filename = "forecast.json" if command == "fetch-forecast" else "observation.json"
            for region in config.load_regions():
                data = _read(WORK / "inputs" / region["id"] / filename)
                if not data:
                    summary.write(f"- {region['id']}: unavailable\n")
                    continue
                meta = data.get("meta", {})
                action = ""
                if command == "fetch-forecast":
                    action = "reused" if meta.get("reused") else "downloaded"
                    if meta.get("reused"):
                        action += ", 0 ECMWF bytes"
                    if not meta.get("reused") and meta.get("download_bytes") is not None:
                        action += f", {meta['download_bytes']} ECMWF bytes (shared download)"
                    action = f" ({action})"
                summary.write(f"- {region['id']}: {data.get('provider') or 'previous observations'}{action}\n")


# ---------------------------------------------------------------- stages --
def cmd_fetch_previous(args):
    """Previous published inputs, from the live site (CI) or local dist/ (local)."""
    import requests
    cfg = _cfg()
    # a fresh pipeline run starts here: reset working state and inputs
    shutil.rmtree(WORK / "inputs", ignore_errors=True)
    shutil.rmtree(WORK / "previous", ignore_errors=True)
    _save_state({"warnings": {}, "new_run": False})
    for r in cfg["regions"]:
        dest = WORK / "previous" / r["id"]
        dest.mkdir(parents=True, exist_ok=True)
        for name in ("inputs.json", "latest.json"):
            if args.base_url:
                url = f"{args.base_url.rstrip('/')}/data/{r['id']}/{name}"
                try:
                    resp = requests.get(url, timeout=30)
                    if resp.status_code == 200:
                        (dest / name).write_bytes(resp.content)
                        log.info("previous %s: downloaded %s", r["id"], name)
                    else:
                        log.info("previous %s: %s not available (HTTP %s)", r["id"], name, resp.status_code)
                except Exception as e:
                    log.info("previous %s: %s not available (%r)", r["id"], name, e)
            elif (DIST / "data" / r["id"] / name).exists():
                shutil.copy(DIST / "data" / r["id"] / name, dest / name)
                log.info("previous %s: copied local %s", r["id"], name)


def cmd_fetch_forecast(args):
    cfg = _cfg()
    state = _state()
    now = utcnow()
    horizon_end = floor_hour(now) + timedelta(hours=cfg["pipeline"]["forecast"]["horizon_hours"])
    by_chain: dict[tuple, list] = {}
    for r in cfg["regions"]:
        resolution = r.get("forecast", {}).get("ecmwf", {}).get(
            "resolution", cfg["pipeline"]["forecast"]["ecmwf"]["resolution"])
        by_chain.setdefault((tuple(r["providers"]["forecast"]), resolution), []).append(r)
    any_new = False
    for (chain, resolution), regions in by_chain.items():
        result, errors, failed = None, [], []
        for i, name in enumerate(chain):
            pcfg = cfg["pipeline"]
            if name == "ecmwf":
                pcfg = {**pcfg, "forecast": {**pcfg["forecast"],
                                             "ecmwf": {**pcfg["forecast"]["ecmwf"],
                                                       "resolution": resolution}}}
            prov = FORECAST[name](pcfg)
            try:
                provider_started = time.monotonic()
                run, lead = prov.latest_run(horizon_end)
                reused = _reuse_previous(regions, name, run, lead, cfg) if run else None
                if reused:
                    log.info("[%s] run %s already processed: reusing inputs, no download", name.upper(), iso(run))
                    result, new_run = reused, False
                else:
                    result, new_run = prov.fetch(regions, run, lead, horizon_end), True
                elapsed = time.monotonic() - provider_started
                log.info("[%s] provider fetch for %d region(s) took %.2fs", name.upper(), len(regions), elapsed)
                for r in regions:
                    log.info("[%s] region %s forecast ready", name.upper(), r["id"])
                for s in result.values():
                    s.meta["fallback"] = i > 0
                    s.meta["reused"] = not new_run
                    s.meta.pop("stale", None)
                any_new = any_new or new_run
                break
            except NotImplementedError as e:
                errors.append(f"{name}: {e}")
                failed.append(name)
            except PipelineError as e:
                tag = e.tag if i == 0 else "FALLBACK"
                print(f"::warning::[{tag}] forecast provider {name} failed: {e}")
                errors.append(f"{name}: {e}")
                failed.append(name)
            except Exception as e:
                print(f"::warning::[{'ECMWF' if i == 0 else 'FALLBACK'}] forecast provider {name} failed: {e!r}")
                errors.append(f"{name}: {e!r}")
                failed.append(name)
        for r in regions:
            if errors:
                for e in errors:
                    _warn(state, r["id"], f"forecast: {e}")
            if result is None:
                prev = _read(WORK / "previous" / r["id"] / "inputs.json")
                if prev and prev.get("forecast"):
                    s = HourlySeries.from_dict(prev["forecast"])
                    s.meta["stale"] = True
                    s.meta["reused"] = True
                    _warn(state, r["id"], f"all forecast providers failed; reusing previous forecast (run {s.run})")
                    for name in failed:
                        _failure(state, r["id"], "forecast", name, f"previous {s.provider}")
                    _write(WORK / "inputs" / r["id"] / "forecast.json", s.to_dict())
                    continue
                _save_state(state)
                raise NoDataError(f"{r['id']}: no forecast from {list(chain)} and no previous forecast")
            for name in failed:
                _failure(state, r["id"], "forecast", name, result[r["id"]].provider)
            _write(WORK / "inputs" / r["id"] / "forecast.json", result[r["id"]].to_dict())
    state["new_run"] = any_new
    _save_state(state)


def _reuse_previous(regions, provider, run, lead, cfg):
    out = {}
    for r in regions:
        prev = _read(WORK / "previous" / r["id"] / "inputs.json")
        f = (prev or {}).get("forecast")
        if not f or f.get("provider") != provider or f.get("run") != iso(run):
            return None
        m = f.get("meta", {})
        resolution = r.get("forecast", {}).get("ecmwf", {}).get(
            "resolution", cfg["pipeline"]["forecast"]["ecmwf"]["resolution"])
        if m.get("resolution") != resolution:
            return None
        out[r["id"]] = HourlySeries.from_dict(f)
    return out


def _fetch_obs(region, cfg, state, lookback_h, chain=None):
    now = utcnow()
    end = floor_hour(now)
    start = end - timedelta(hours=lookback_h)
    providers = chain or region["providers"]["observation"]
    if region["country"] == "FR":
        from providers.meteo_france import OBSERVATION_VARS

        merged, sources, provider_meta, failed = _historic_fr_observations(region, start, end), {}, [], []
        merge_vars = (*OBSERVATION_VARS, "cloud_pct", "sw_wm2")
        for key, values in merged.items():
            for var, value in values.items():
                if value is not None:
                    sources.setdefault(var, "Météo-France observation history")
        for name in providers:
            missing = {
                key: {var for var in OBSERVATION_VARS
                      if values.get(var) is None or var in values.get("modelled_vars", ())}
                for key, values in merged.items()
            }
            t = start
            while t < end:
                missing.setdefault(iso(t), set(OBSERVATION_VARS))
                t += timedelta(hours=1)
            if name == "openmeteo_past":
                for key in missing:
                    for var in ("cloud_pct", "sw_wm2"):
                        if merged.get(key, {}).get(var) is None:
                            missing[key].add(var)
            missing = {key: values for key, values in missing.items() if values}
            if name == "meteofrance_archive":
                cutoff = end - timedelta(hours=24)
                missing = {key: values for key, values in missing.items() if parse(key) < cutoff}
            elif name == "meteofrance_obs":
                live_start = max(start, end - timedelta(hours=24))
                missing = {key: values for key, values in missing.items() if parse(key) >= live_start}
            if not missing:
                continue
            try:
                provider_started = time.monotonic()
                provider = OBSERVATION[name](cfg["pipeline"])
                if name.startswith("meteofrance_"):
                    s = provider.fetch(region, start, end, needed=missing)
                else:
                    s = provider.fetch(region, start, end)
                log.info("[%s] region %s observation fetch took %.2fs",
                         name.upper(), region["id"], time.monotonic() - provider_started)
                provider_meta.append({"name": name, "meta": s.meta})
                for key, values in s.hours.items():
                    target = merged.setdefault(key, {})
                    for var in merge_vars:
                        modelled = values.get("modelled", s.modelled)
                        if (target.get(var) is None or
                                (not modelled and var in target.get("modelled_vars", ()))) and values.get(var) is not None:
                            target[var] = values[var]
                            modelled_vars = set(target.get("modelled_vars", ()))
                            if modelled:
                                modelled_vars.add(var)
                            else:
                                modelled_vars.discard(var)
                            target["modelled_vars"] = sorted(modelled_vars)
                            sources.setdefault(var, s.sources.get(var, s.label))
                if name == "openmeteo_past":
                    break
            except Exception as e:
                print(f"::warning::[FALLBACK] observation provider {name} failed for {region['id']}: {e}")
                _warn(state, region["id"], f"observations: {name}: {e}")
                failed.append(name)
        used = "+".join(item["name"] for item in provider_meta) or ("previous observations" if merged else None)
        for name in failed:
            _failure(state, region["id"], "observation", name, used)
        last = max((key for key, row in merged.items() if row.get("temp_c") is not None), default=None)
        if last is None:
            return None
        return HourlySeries(kind="observation", provider="+".join(
            item["name"] for item in provider_meta), label="; ".join(
                item["meta"].get("label", item["name"]) for item in provider_meta),
            hours=merged, sources=sources,
            modelled=False,
            meta={"station": None, "last_complete_hour": last,
                  "provisional": any(item["meta"].get("provisional") for item in provider_meta),
                  "providers": provider_meta})
    failed = []
    for i, name in enumerate(providers):
        provider_started = time.monotonic()
        try:
            s = OBSERVATION[name](cfg["pipeline"]).fetch(region, start, end)
            log.info("[%s] region %s observation fetch took %.2fs",
                     name.upper(), region["id"], time.monotonic() - provider_started)
            s.meta["fallback"] = i > 0
            if not s.meta.get("last_complete_hour"):
                raise ObservationDownloadError("no usable hours returned")
            for failed_name in failed:
                _failure(state, region["id"], "observation", failed_name, s.provider)
            return s
        except Exception as e:
            log.info("[%s] region %s observation attempt failed after %.2fs",
                     name.upper(), region["id"], time.monotonic() - provider_started)
            tag = "IRM" if i == 0 else "FALLBACK"
            print(f"::warning::[{tag}] observation provider {name} failed for {region['id']}: {e}")
            _warn(state, region["id"], f"observations: {name}: {e}")
            failed.append(name)
    for failed_name in failed:
        _failure(state, region["id"], "observation", failed_name, None)
    return None


def _historic_fr_observations(region, start, end):
    """Load prior published observations and committed history without refetching them."""
    from providers.meteo_france import OBSERVATION_VARS

    merged = {}
    merge_vars = (*OBSERVATION_VARS, "cloud_pct", "sw_wm2")
    previous = _read(WORK / "previous" / region["id"] / "inputs.json") or {}
    observation = previous.get("observation") or {}
    for key, row in observation.get("hours", {}).items():
        if iso(start) <= key < iso(end):
            merged[key] = {var: row.get(var) for var in merge_vars}
            merged[key]["modelled_vars"] = row.get("modelled_vars", [
                var for var in merge_vars if row.get(var) is not None
            ] if row.get("modelled", observation.get("modelled", False)) or
                 "openmeteo_past" in observation.get("provider", "") else [])
    month = start.strftime("%Y-%m")
    while month <= end.strftime("%Y-%m"):
        path = HISTORY / "observed" / region["id"] / f"{month}.csv"
        if path.exists():
            with path.open(newline="", encoding="utf-8") as handle:
                for item in csv.DictReader(handle):
                    key = item.get("t", "")
                    if not (iso(start) <= key < iso(end)):
                        continue
                    target = merged.setdefault(key, {})
                    for var in merge_vars:
                        if target.get(var) is None and item.get(var) not in (None, ""):
                            try:
                                target[var] = float(item[var])
                            except ValueError:
                                continue
        year, mon = (int(part) for part in month.split("-"))
        month = (f"{year + 1:04d}-01" if mon == 12 else f"{year:04d}-{mon + 1:02d}")
    return merged


def cmd_fetch_observations(args):
    cfg = _cfg()
    state = _state()
    for r in cfg["regions"]:
        region_started = time.monotonic()
        s = _fetch_obs(r, cfg, state, cfg["pipeline"]["observations"]["lookback_hours"])
        p = WORK / "inputs" / r["id"] / "observation.json"
        if s is None:
            if p.exists():
                p.unlink()
            _warn(state, r["id"], "no observations available: wetness spin-up uses forecast hours only")
        else:
            _write(p, s.to_dict())
        log.info("region %s observation processing took %.2fs", r["id"], time.monotonic() - region_started)
    _save_state(state)


def cmd_site(args):
    """Copy the static frontend + translations into dist/ (keeps dist/data)."""
    cfg = _cfg()
    DIST.mkdir(parents=True, exist_ok=True)
    for item in DIST.iterdir():
        if item.name != "data":
            shutil.rmtree(item) if item.is_dir() else item.unlink()
    shutil.copytree(ROOT / "frontend", DIST, dirs_exist_ok=True)
    shutil.copytree(ROOT / "config" / "i18n", DIST / "i18n", dirs_exist_ok=True)
    site_cfg = {
        "repo": os.environ.get("GITHUB_REPOSITORY", ""),
        "branch": cfg["pipeline"]["site"]["repo_branch"],
        "workflow": cfg["pipeline"]["site"]["update_workflow_file"],
        "regions": [{"id": r["id"], "name": r["name"], "timezone": r["timezone"]} for r in cfg["regions"]],
        "modes": list(cfg["scoring"]["modes"]),
        "temp_bands": {m: v["temp_ideal_c"] for m, v in cfg["scoring"]["modes"].items()},
        "attributions": [
            "ECMWF open data, © ECMWF, CC BY 4.0",
            *(
                ["IRM/KMI open data, CC BY 4.0"]
                if any("irm_aws" in r["providers"]["observation"] for r in cfg["regions"]) else []
            ),
            *(
                ["Météo-France open data, Licence Ouverte 2.0"]
                if any(r["country"] == "FR" for r in cfg["regions"]) else []
            ),
            *(
                ["Open-Meteo, CC BY 4.0"]
                if any("openmeteo" in r["providers"]["forecast"]
                       or "openmeteo_past" in r["providers"]["observation"] for r in cfg["regions"]) else []
            ),
        ],
    }
    _write(DIST / "site-config.json", site_cfg, compact=False)
    log.info("site assembled in %s", DIST)


def cmd_score(args):
    cfg = _cfg()
    state = _state()
    now = utcnow()
    index = {"processed_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "regions": []}
    produced = 0
    for r in cfg["regions"]:
        src = WORK / ("previous" if args.from_previous else "inputs") / r["id"]
        if args.from_previous:
            prev = _read(src / "inputs.json") or {}
            fcd, obd = prev.get("forecast"), prev.get("observation")
            prev_latest = _read(src / "latest.json")
            if prev_latest:  # keep the data's own time reference: re-score, do not pretend it is fresh
                now_ref = parse(prev_latest["meta"]["processed_utc"])
            else:
                now_ref = now
        else:
            fcd, obd = _read(src / "forecast.json"), _read(src / "observation.json")
            now_ref = now
        if not fcd and not obd:
            log.warning("%s: no inputs, region published without data", r["id"])
            index["regions"].append({"id": r["id"], "available": False})
            continue
        fc = HourlySeries.from_dict(fcd) if fcd else None
        obs = HourlySeries.from_dict(obd) if obd else None
        extra = {"warnings": state["warnings"].get(r["id"], []) if not args.from_previous else
                 ((_read(src / "latest.json") or {}).get("meta", {}).get("warnings", [])),
                 "forecast_fallback": bool(fc and fc.meta.get("fallback")),
                 "forecast_reused": bool(fc and fc.meta.get("reused")),
                 "forecast_stale": bool(fc and fc.meta.get("stale")),
                 "observation_fallback": bool(obs and obs.meta.get("fallback")),
                 "rescored_from_previous": bool(args.from_previous)}
        failures = state.get("provider_failures", {}).get(r["id"], [])
        if args.from_previous:
            failures = ((_read(src / "latest.json") or {}).get("meta", {}).get("provider_failures", []))
        if failures:
            extra["provider_failures"] = failures
        out = process_region(r, fc, obs, cfg, now_ref, extra)
        if args.from_previous:
            out["meta"]["rescored_utc"] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        _write(DIST / "data" / r["id"] / "latest.json", out)
        _write(DIST / "data" / r["id"] / "inputs.json",
               {"forecast": fcd, "observation": obd, "saved_utc": out["meta"]["processed_utc"]})
        index["regions"].append({"id": r["id"], "available": True, "processed_utc": out["meta"]["processed_utc"]})
        produced += 1
    _write(DIST / "data" / "index.json", index, compact=False)
    log.info("scored %d region(s)", produced)


def cmd_validate(args):
    cfg = _cfg()
    from .tips import validate as validate_tips
    problems = list(validate_tips(cfg["tips"], config.load_i18n()))
    idx = _read(DIST / "data" / "index.json")
    if not (DIST / "index.html").exists():
        problems.append("dist/index.html missing (run `site`)")
    for entry in (idx or {}).get("regions", []):
        if not entry.get("available"):
            continue
        d = _read(DIST / "data" / entry["id"] / "latest.json")
        if d is None:
            problems.append(f"{entry['id']}: latest.json missing")
            continue
        h = d["hourly"]
        n = len(h["t"])
        if set(d.get("days", {})) != {"climbing"} or set(d.get("now", {})) != {"climbing"}:
            problems.append(f"{entry['id']}: output must contain only the climbing mode")
        if set(h.get("score", {})) != {"climbing"} or set(h.get("drivers", {})) != {"climbing"}:
            problems.append(f"{entry['id']}: hourly score and drivers must contain only climbing")
        if n == 0:
            problems.append(f"{entry['id']}: empty timeline")
        if len(h.get("climbing", [])) != n:
            problems.append(f"{entry['id']}: hourly.climbing length {len(h.get('climbing', []))} != {n}")
        for k in ("temp_c", "rh", "precip_mm", "wind_ms", "wet_mm"):
            if len(h[k]) != n:
                problems.append(f"{entry['id']}: hourly.{k} length {len(h[k])} != {n}")
        if h["t"] != sorted(h["t"]):
            problems.append(f"{entry['id']}: timeline not sorted")
        for mode, arr in h["score"].items():
            bad = [s for s in arr if s is not None and not (0 <= s <= 10)]
            if bad:
                problems.append(f"{entry['id']}: {mode} scores out of range {bad[:3]}")
            if all(s is None for s in arr):
                problems.append(f"{entry['id']}: {mode} has no score at all")
        for key in ("processed_utc", "sources"):
            if not d["meta"].get(key):
                problems.append(f"{entry['id']}: meta.{key} missing")
        if not d["meta"].get("model_run_utc") and d["meta"].get("forecast_provider") == "ecmwf":
            problems.append(f"{entry['id']}: ECMWF forecast without model run time")
        size = (DIST / "data" / entry["id"] / "latest.json").stat().st_size
        if size > 2_000_000:
            problems.append(f"{entry['id']}: latest.json unexpectedly large ({size} bytes)")
    if problems:
        raise ValidationError("; ".join(problems))
    log.info("validation OK")


def cmd_history(args):
    cfg = _cfg()
    state = _state()
    if not cfg["pipeline"]["history"]["enabled"]:
        log.info("history disabled in config")
        return
    for r in cfg["regions"]:
        d = _read(DIST / "data" / r["id"] / "latest.json")
        if not d:
            continue
        n_obs = history.append_observed(HISTORY, r["id"], history.observed_rows(d)) \
            if d["meta"].get("observation_provider") else 0
        n_fc = 0
        if state.get("new_run") and d["meta"].get("forecast_provider") == "ecmwf" and not d["meta"].get("forecast_reused"):
            n_fc = history.append_forecast(HISTORY, r["id"], history.forecast_rows(d))
        log.info("history %s: +%d observed rows, +%d forecast rows", r["id"], n_obs, n_fc)


def cmd_daily_history(args):
    """Quiet daily run: observations only, history only, no forecast download or deploy."""
    cfg = _cfg()
    if not cfg["pipeline"]["history"]["enabled"]:
        log.info("history disabled in config; nothing to do")
        return
    state = {"warnings": {}}
    lookback = cfg["pipeline"]["history"]["daily_lookback_hours"]
    now = utcnow()
    since = iso(floor_hour(now) - timedelta(hours=24))
    failed = 0
    for r in cfg["regions"]:
        s = _fetch_obs(r, cfg, state, lookback)
        if s is None:
            failed += 1
            continue
        pcfg = {**cfg, "pipeline": {**cfg["pipeline"],
                                    "observations": {**cfg["pipeline"]["observations"], "lookback_hours": lookback},
                                    "forecast": {**cfg["pipeline"]["forecast"], "horizon_hours": 0}}}
        out = process_region(r, None, s, pcfg, now)
        n = history.append_observed(HISTORY, r["id"], history.observed_rows(out, since=since))
        log.info("daily history %s: +%d observed rows", r["id"], n)
    if failed:
        raise ObservationDownloadError(f"{failed} region(s) without observations today (nothing written for them)")


def cmd_update(args):
    a = argparse.Namespace(base_url=None, from_previous=False)
    for f in (cmd_fetch_previous, cmd_fetch_forecast, cmd_fetch_observations, cmd_site, cmd_score,
              cmd_validate, cmd_history):
        log.info("== %s", f.__name__.replace("cmd_", ""))
        f(a)


def main(argv=None):
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    p = argparse.ArgumentParser(prog="python -m pipeline", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    fp = sub.add_parser("fetch-previous")
    fp.add_argument("--base-url", default=None, help="published site URL (CI); default: local dist/")
    sub.add_parser("fetch-forecast")
    sub.add_parser("fetch-observations")
    sub.add_parser("site")
    sc = sub.add_parser("score")
    sc.add_argument("--from-previous", action="store_true", help="re-score the previously published inputs")
    sub.add_parser("validate")
    sub.add_parser("history")
    sub.add_parser("daily-history")
    sub.add_parser("update")
    args = p.parse_args(argv)
    fn = globals()["cmd_" + args.cmd.replace("-", "_")]
    started = time.monotonic()
    try:
        fn(args)
    except PipelineError as e:
        print(f"::error::[{e.tag}] {e}")
        log.error("[%s] %s", e.tag, e)
        return e.exit_code
    finally:
        _summary(args.cmd, time.monotonic() - started)
    return 0


if __name__ == "__main__":
    sys.exit(main())
