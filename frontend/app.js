/* Climbing Conditions Advisor - static frontend.
 * Reads only small precomputed JSON files (paths are RELATIVE so the site works
 * under https://<user>.github.io/<repository>/). No server, no runtime LLM.
 * Preferences (region, language, optional GitHub token) stay in localStorage.
 */
(() => {
  "use strict";
  const LS = {
    get: (k, d) => { try { return localStorage.getItem("cca." + k) ?? d; } catch { return d; } },
    set: (k, v) => { try { v == null || v === "" ? localStorage.removeItem("cca." + k) : localStorage.setItem("cca." + k, v); } catch {} },
  };
  const $ = (s) => document.querySelector(s);
  const state = {
    site: null, i18n: {}, data: null, index: null, selectedDay: 0,
    lang: LS.get("lang", (navigator.language || "en").toLowerCase().startsWith("fr") ? "fr" : "en"),
    region: LS.get("region", null), updating: false, setupOpen: false, updateStatus: "",
    selectedHour: null,
  };
  const MODE = "climbing";
  const COOLDOWN_MS = 10 * 60 * 1000;
  let cooldownTimer = null;
  const STALE_HOURS = 6;
  // ---------- helpers ----------
  const t = (path, params) => {
    let s = path.split(".").reduce((o, k) => (o || {})[k], state.i18n[state.lang]);
    if (s == null) s = path.split(".").reduce((o, k) => (o || {})[k], state.i18n.en) ?? path;
    return params ? s.replace(/\{(\w+)\}/g, (_, k) => params[k] ?? "") : s;
  };
  const tz = () => state.data?.region?.timezone || "UTC";
  const fmt = (iso, opts) => new Intl.DateTimeFormat(state.lang === "fr" ? "fr-BE" : "en-GB",
    { timeZone: tz(), ...opts }).format(new Date(iso));
  const fmtTime = (iso) => fmt(iso, { hour: "2-digit", minute: "2-digit" });
  const fmtDay = (iso) => fmt(iso, { weekday: "short", day: "numeric", month: "short" });
  const fmtFull = (iso) => iso ? fmt(iso, { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" }) : "–";
  const localDate = (iso) => {
    const parts = new Intl.DateTimeFormat("en-CA", { timeZone: tz(), year: "numeric", month: "2-digit", day: "2-digit" }).formatToParts(new Date(iso));
    const get = (type) => parts.find((p) => p.type === type).value;
    return `${get("year")}-${get("month")}-${get("day")}`;
  };
  const sourceText = (source) => source === "fc" || source === "forecast" ? t("app.forecast")
    : source === "obs" || source === "observed" ? t("app.observed")
    : source === "obs_model" || source === "modelled" ? t("app.modelled")
    : source === "mixed" ? t("app.mixed") : source || "–";
  const setUpdateStatus = (key) => { state.updateStatus = key; $("#updateStatus").textContent = key ? t(key) : ""; };
  const dateOnly = (d) => new Date(d + "T12:00:00Z").toISOString();
  const color = (s) => s == null ? "#9aa49f" : `hsl(${Math.round(s * 12)}, 62%, ${s >= 5 && s < 7.5 ? 42 : 40}%)`;
  const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  const getJSON = async (path) => {
    const r = await fetch(`${path}?v=${Date.now()}`, { cache: "no-store" });
    if (!r.ok) throw new Error(`${path}: HTTP ${r.status}`);
    return r.json();
  };
  const driversText = (list) => {
    const items = (list || []).filter((d) => d !== "missing").map((d) => t("drivers." + d));
    if (!items.length) return (list || []).includes("missing") ? t("app.score_unavailable") : t("drivers.good");
    const joined = items.length > 1 ? items.slice(0, -1).join(", ") + " " + t("drivers.and") + " " + items.at(-1) : items[0];
    return t("drivers.limited_by", { list: joined });
  };
  const ageText = (ms) => {
    const h = ms / 3.6e6;
    return h < 48 ? `${Math.max(1, Math.round(h))} ${t("app.hours_short")}` : `${Math.round(h / 24)} ${t("app.days_short")}`;
  };

  // ---------- rendering ----------
  function applyStatic() {
    document.documentElement.lang = state.lang;
    document.title = t("app.title");
    document.querySelectorAll("[data-i18n]").forEach((el) => { el.textContent = t(el.dataset.i18n); });
    document.querySelectorAll("[data-lang]").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.lang === state.lang)));
    const sel = $("#region");
    sel.innerHTML = (state.site?.regions || []).map((r) =>
      `<option value="${esc(r.id)}"${r.id === state.region ? " selected" : ""}>${esc(r.name[state.lang] || r.name.en)}</option>`).join("");
    const hasToken = Boolean(LS.get("token", ""));
    $("#updateSetup").hidden = hasToken || !state.setupOpen;
    $("#forgetToken").hidden = !hasToken;
    $("#updateStatus").textContent = state.updateStatus ? t(state.updateStatus) : "";
    const cooldown = +(LS.get("cooldownUntil", "0")) - Date.now();
    $("#refresh").disabled = state.updating || cooldown > 0;
    $("#refresh").title = cooldown > 0 ? t("app.refresh_cooldown") : "";
    if (cooldownTimer) clearTimeout(cooldownTimer);
    if (cooldown > 0) {
      cooldownTimer = setTimeout(() => {
        cooldownTimer = null;
        $("#refresh").disabled = state.updating;
        $("#refresh").title = "";
      }, cooldown + 10);
    }
    $("#attribution").textContent = (state.site?.attributions || []).join(" · ");
  }

  function render() {
    applyStatic();
    const d = state.data;
    const banner = $("#banner");
    if (!d) {
      banner.hidden = false; banner.textContent = t("app.no_data");
      return;
    }
    const m = d.meta;
    $("#lastUpdate").textContent = `${t("app.last_update")}: ${fmtFull(m.processed_utc)}`;
    // freshness banner: always the real timestamp of the data
    const msgs = [];
    const age = Date.now() - new Date(m.processed_utc).getTime();
    msgs.push(age > STALE_HOURS * 3.6e6 ? t("app.age_old", { time: fmtFull(m.processed_utc), age: ageText(age) })
                                        : t("app.age_fresh", { time: fmtFull(m.processed_utc) }));
    const failures = Array.isArray(m.provider_failures) ? m.provider_failures.filter((f) => f && f.failed && f.used) : [];
    failures.forEach((f) => msgs.push(t("app.provider_failure", {
      kind: f.kind === "forecast" ? t("app.forecast_provider") : f.kind === "observation" ? t("app.observation_provider") : f.kind,
      failed: f.failed, used: f.used,
    })));
    if (!failures.length && (m.forecast_fallback || m.observation_fallback || m.forecast_stale)) msgs.push(t("app.fallback_used") + ".");
    banner.hidden = false;
    banner.classList.toggle("ok", age <= STALE_HOURS * 3.6e6 && !failures.length && !m.forecast_fallback && !m.observation_fallback && !m.forecast_stale);
    banner.textContent = msgs.join(" ");

    const mode = MODE;
    const now = d.now[mode];
    $("#nowScore").textContent = now?.score ?? "–";
    $("#nowRing").style.setProperty("--c", color(now?.score));
    $("#nowKind").textContent = now?.kind ? (now.kind === "fc" ? t("app.forecast") : now.kind === "obs" ? t("app.observed") : t("app.modelled")) : "";
    $("#nowDrivers").textContent = now ? driversText(now.drivers) : "";

    const days = d.days[mode] || [];
    const day = days[state.selectedDay] || days[0];
    const today = days[0];
    const pill = $("#todayScore");
    pill.textContent = `${t("app.today")}: ${today?.score ?? t("app.score_unavailable")}`;
    pill.style.background = color(today?.score);
    $("#todayWindow").textContent = today?.best_window
      ? `${t("app.best_window")}: ${fmtTime(today.best_window.start)}–${fmtTime(today.best_window.end)} (${today.best_window.score})`
      : t("app.no_window");
    if (today?.sunrise && today?.sunset) {
      $("#todayWindow").textContent += ` · ${t("app.sunrise")} ${fmtTime(today.sunrise)} · ${t("app.sunset")} ${fmtTime(today.sunset)}`;
    }

    // tips for the selected day
    const tipsEl = $("#tips");
    const tips = day?.tips || [];
    const heading = state.selectedDay === 0 ? t("app.today") : fmtDay(dateOnly(day.date));
    tipsEl.innerHTML = `<li class="tip-day">${esc(heading)}</li>` + (day?.remaining === false
      ? `<li class="muted">${esc(t("app.day_over"))}</li>`
      : tips.length ? tips.map((tip) => `<li>${esc(tipText(tip))}</li>`).join("")
                    : `<li class="muted">${esc(t("app.no_tips"))}</li>`);

    // outlook
    $("#outlook").innerHTML = days.map((x, i) => `
      <button class="day" data-day="${i}" aria-pressed="${i === state.selectedDay}">
        <div class="dname">${esc(i === 0 ? t("app.today") : fmtDay(dateOnly(x.date)))}</div>
        <div class="dscore" style="color:${color(x.score)}">${x.score ?? "–"}</div>
        <div class="dwin">${x.best_window ? esc(fmtTime(x.best_window.start) + "–" + fmtTime(x.best_window.end) + " · " + x.best_window.score) : esc(t("app.no_window"))}</div>
        ${(d.hourly.mistral || []).some((v, j) => v && localDate(d.hourly.t[j]) === x.date) ? `<div class="ddrv mistral-day">${esc(t("app.mistral"))}</div>` : ""}
        <div class="ddrv">${esc(`${t("app.sunrise")} ${x.sunrise ? fmtTime(x.sunrise) : "–"} · ${t("app.sunset")} ${x.sunset ? fmtTime(x.sunset) : "–"}`)}</div>
        <div class="ddrv">${esc((x.drivers || []).map((k) => t("drivers." + k)).join(", "))}</div>
      </button>`).join("");
    document.querySelectorAll(".day").forEach((b) => b.addEventListener("click", () => { state.selectedDay = +b.dataset.day; render(); }));

    renderChart(d, mode);
    renderMeta(d);
  }

  function tipText(tip) {
    const p = { ...(tip.params || {}) };
    if (p.dry_at) p.dry_at = fmt(p.dry_at, { weekday: "short", hour: "2-digit", minute: "2-digit" });
    if (p.window_day) p.window_day = fmtDay(p.window_day);
    if (p.window_start) p.window_start = fmtTime(p.window_start);
    if (p.window_end) p.window_end = fmtTime(p.window_end);
    return t("tips." + tip.key, p);
  }

  function renderChart(d, mode) {
    const h = d.hourly, svg = $("#chart");
    const days = d.days[mode] || [];
    const dayAt = (time) => days.find((day) => day.date === localDate(time));
    const isDaylight = (i) => {
      const day = dayAt(h.t[i]);
      return day?.sunrise && day?.sunset
        ? new Date(h.t[i]) >= new Date(day.sunrise) && new Date(h.t[i]) < new Date(day.sunset)
        : Boolean(h.climbing[i]);
    };
    const isBest = (i) => {
      const window = dayAt(h.t[i])?.best_window;
      const time = new Date(h.t[i]).getTime();
      return window && time >= new Date(window.start).getTime() && time < new Date(window.end).getTime();
    };
    const nowIso = d.now[mode]?.t;
    const startIdx = Math.max(0, h.t.findIndex((x) => x >= nowIso) - 24);
    const idx = [...h.t.keys()].slice(startIdx);
    const bw = 7, gap = 1, H = 150, top = 14, W = idx.length * (bw + gap) + 4;
    svg.setAttribute("viewBox", `0 0 ${W} ${H + 20}`);
    svg.style.width = `${Math.max(W, 300)}px`;
    let out = "";
    for (const v of [5, 10]) out += `<line x1="0" x2="${W}" y1="${top + H - (v / 10) * H}" y2="${top + H - (v / 10) * H}" stroke="currentColor" opacity=".12"/>`;
    idx.forEach((i, k) => {
      const x = 2 + k * (bw + gap), s = h.score[mode][i];
      const local = new Date(h.t[i]);
      const hourLocal = +fmt(h.t[i], { hour: "2-digit", hourCycle: "h23" });
      if (hourLocal === 0) {
        out += `<line x1="${x - 1}" x2="${x - 1}" y1="0" y2="${top + H}" stroke="currentColor" opacity=".25"/>`;
        out += `<text x="${x + 2}" y="10" font-size="9" fill="currentColor" opacity=".7">${esc(fmtDay(local.toISOString()))}</text>`;
      }
      const daylight = isDaylight(i);
      const bh = daylight && s != null ? (s / 10) * H : 3;
      const op = daylight && s != null ? (h.kind[i] === "fc" ? 0.55 : 1) : 0.5;
      const title = `${fmtFull(h.t[i])}: ${daylight ? (s ?? "–") : t("app.night")}`;
      out += `<rect data-i="${i}" x="${x}" y="${top + H - bh}" width="${bw}" height="${bh}" rx="1.5" fill="${daylight && s != null ? color(s) : "#9aa49f"}" fill-opacity="${op}"${isBest(i) ? ' stroke="currentColor" stroke-width="1.5"' : ""}><title>${esc(title)}</title></rect>`;
      if (h.mistral?.[i]) out += `<circle cx="${x + bw / 2}" cy="${top + H - bh - 4}" r="2" fill="currentColor" pointer-events="none"/>`;
      if ((h.precip_mm[i] || 0) >= 0.1) out += `<circle cx="${x + bw / 2}" cy="${top + H + 8}" r="${Math.min(3.5, 1.2 + h.precip_mm[i])}" fill="#3b82c4"/>`;
      if (h.t[i] === nowIso) out += `<line x1="${x}" x2="${x}" y1="0" y2="${top + H}" stroke="currentColor" stroke-dasharray="3 3" opacity=".8"/>`;
    });
    svg.innerHTML = out;
    const showDetail = (i) => {
      if (i == null) return;
      const v = (k, u, n = 1) => h[k][i] == null ? "–" : `${(+h[k][i]).toFixed(n)}${u}`;
      const score = isDaylight(i) ? `${h.score[mode][i] ?? "–"}/10` : t("app.night");
      const mistral = h.mistral?.[i] ? ` · ${t("app.mistral")} (${t("app.mistral_source")}: ${sourceText(h.mistral_source?.[i])})` : "";
      $("#hourDetail").textContent = `${fmtFull(h.t[i])} (${sourceText(h.kind[i])}) · `
        + `${score}${mistral} · ${v("temp_c", "°C")} · ${v("rh", "%", 0)} · ${v("wind_ms", " m/s")} · `
        + `${v("wind_dir_deg", "°")} · ${v("gust_ms", " m/s")} · `
        + `${v("precip_mm", " mm", 1)} · ${t("drivers.wetness")}: ${v("wet_mm", " mm", 2)} · ${driversText(h.drivers[mode][i])}`;
    };
    svg.onclick = svg.onmousemove = (e) => {
      const i = e.target?.dataset?.i;
      if (i == null) return;
      state.selectedHour = +i;
      showDetail(state.selectedHour);
    };
    if (state.selectedHour != null && state.selectedHour < h.t.length) showDetail(state.selectedHour);
    else $("#hourDetail").textContent = "";
  }

  function renderMeta(d) {
    const m = d.meta, st = m.station;
    const rows = [
      [t("app.model_run"), m.model_run_utc ? `${fmtFull(m.model_run_utc)} · ${m.forecast_label}` : `${m.forecast_label || "–"}`],
      [t("app.observation_time"), m.observation_last_utc ? `${fmtFull(m.observation_last_utc)} · ${m.observation_label}` : "–"],
      [t("app.station"), st ? `${st.name} (${st.code}), ${st.altitude} m, ${st.km} km` : "–"],
      [t("app.last_updated"), fmtFull(m.processed_utc)],
    ];
    const notes = [];
    if (m.observation_provisional) notes.push(t("app.provisional"));
    if (m.forecast_provider === "ecmwf") notes.push(t("app.interpolated_note"));
    (m.warnings || []).forEach((w) => notes.push(w));
    $("#meta").innerHTML = rows.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("")
      + (notes.length ? `<dt></dt><dd class="muted small">${notes.map(esc).join("<br>")}</dd>` : "");
    const names = { temp_c: "temperature", dewpoint_c: "dewpoint", rh: "humidity", precip_mm: "precipitation",
                    wind_ms: "wind", wind_dir_deg: "wind_direction", gust_ms: "gust", cloud_pct: "cloud",
                    sw_wm2: "radiation" };
    $("#sources").innerHTML = `<tr><th></th><th>${esc(t("app.observed"))}</th><th>${esc(t("app.forecast"))}</th></tr>`
      + Object.entries(m.sources).map(([k, s]) => `<tr><td>${esc(t("vars." + names[k]))}</td><td>${esc(s.observed || "–")}</td><td>${esc(s.forecast || "–")}</td></tr>`).join("");
  }

  // ---------- data loading ----------
  async function loadRegion() {
    const entry = (state.index?.regions || []).find((r) => r.id === state.region);
    state.data = null;
    state.selectedHour = null;
    if (entry?.available) {
      try { state.data = await getJSON(`data/${state.region}/latest.json`); } catch (e) { console.error(e); }
    }
    const days = state.data?.days?.[MODE] || [];
    state.selectedDay = Math.max(0, days.findIndex((x) => x.remaining !== false));
    render();
  }

  async function init() {
    const [site, en, fr] = await Promise.all([getJSON("site-config.json"), getJSON("i18n/en.json"), getJSON("i18n/fr.json")]);
    state.site = site; state.i18n = { en, fr };
    if (!site.regions.some((r) => r.id === state.region)) state.region = site.regions[0]?.id;
    try { state.index = await getJSON("data/index.json"); } catch { state.index = { regions: [] }; }
    bind();
    await loadRegion();
    const runId = LS.get("updateRunId", "");
    if (runId) monitorUpdate(runId, LS.get("updateBefore", ""), true);
  }

  // ---------- Update data with the user's own fine-grained token ----------
  function repoName() {
    if (state.site?.repo) return state.site.repo;
    const host = location.hostname;
    if (host.endsWith(".github.io")) {
      const owner = host.split(".")[0], seg = location.pathname.split("/").filter(Boolean)[0];
      return seg ? `${owner}/${seg}` : `${owner}/${host}`;
    }
    return "";
  }

  async function githubRequest(path, options = {}) {
    const token = LS.get("token", "");
    const response = await fetch(`https://api.github.com/repos/${repoName()}${path}`, {
      ...options,
      headers: { Accept: "application/vnd.github+json", Authorization: `Bearer ${token}`,
        "X-GitHub-Api-Version": "2022-11-28", ...(options.headers || {}) },
    });
    if (response.status === 401) throw new Error("invalid_token");
    if (response.status === 403 || response.status === 429) {
      if (response.status === 429 || response.headers.get("X-RateLimit-Remaining") === "0") throw new Error("rate_limit");
      throw new Error("invalid_token");
    }
    if (!response.ok) throw new Error("github_request");
    return response.status === 204 ? null : response.json();
  }

  const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  async function monitorUpdate(runId, before, resumed = false) {
    state.updating = true;
    applyStatic();
    const started = Date.now();
    try {
      while (Date.now() - started < 30 * 60 * 1000) {
        await wait(15000);
        let run;
        if (runId) {
          run = await githubRequest(`/actions/runs/${runId}`);
        } else {
          const query = new URLSearchParams({ event: "workflow_dispatch", branch: state.site.branch || "main", per_page: "5" });
          const runs = await githubRequest(`/actions/workflows/${encodeURIComponent(state.site.workflow)}/runs?${query}`);
          run = (runs.workflow_runs || []).find((item) => new Date(item.created_at).getTime() >= started - 60000);
          if (run) {
            runId = String(run.id);
            LS.set("updateRunId", runId);
          }
        }
        if (!run) {
          setUpdateStatus("app.refresh_queued");
          continue;
        }
        if (run.status !== "completed") {
          setUpdateStatus(run.status === "queued" || run.status === "waiting"
            ? "app.refresh_queued" : "app.refresh_running");
          continue;
        }
        if (run.conclusion !== "success") {
          setUpdateStatus("app.refresh_failed");
          break;
        }
        const index = await getJSON("data/index.json");
        if (index.processed_utc !== before) {
          state.index = index;
          await loadRegion();
          setUpdateStatus("app.refresh_done");
          break;
        }
        setUpdateStatus("app.refresh_running");
      }
    } catch (error) {
      const key = error.message === "invalid_token" ? "app.refresh_invalid_token"
        : error.message === "rate_limit" ? "app.refresh_rate_limit" : "app.refresh_failed";
      setUpdateStatus(key);
    } finally {
      state.updating = false;
      LS.set("updateRunId", "");
      LS.set("updateBefore", "");
      applyStatic();
    }
  }

  async function refresh() {
    const token = LS.get("token", ""), repo = repoName();
    if (!token) {
      state.setupOpen = true;
      applyStatic();
      setUpdateStatus("app.refresh_missing_token");
      return;
    }
    if (!repo) {
      setUpdateStatus("app.refresh_dispatch_failed");
      return;
    }
    const cooldown = +LS.get("cooldownUntil", "0");
    if (Date.now() < cooldown) {
      setUpdateStatus("app.refresh_cooldown");
      return;
    }
    const before = state.index?.processed_utc || "";
    state.updating = true;
    applyStatic();
    try {
      await githubRequest(`/actions/workflows/${encodeURIComponent(state.site.workflow)}/dispatches`, {
        method: "POST", body: JSON.stringify({ ref: state.site.branch || "main" }),
      });
      LS.set("cooldownUntil", String(Date.now() + COOLDOWN_MS));
      LS.set("updateBefore", before);
      LS.set("updateRunId", "");
      setUpdateStatus("app.refresh_queued");
      await monitorUpdate("", before);
    } catch (error) {
      state.updating = false;
      applyStatic();
      const key = error.message === "invalid_token" ? "app.refresh_invalid_token"
        : error.message === "rate_limit" ? "app.refresh_rate_limit" : "app.refresh_dispatch_failed";
      setUpdateStatus(key);
    }
  }

  function bind() {
    $("#region").addEventListener("change", (e) => { state.region = e.target.value; LS.set("region", state.region); loadRegion(); });
    document.querySelectorAll("[data-lang]").forEach((b) => b.addEventListener("click", () => { state.lang = b.dataset.lang; LS.set("lang", state.lang); render(); }));
    $("#refresh").addEventListener("click", refresh);
    $("#saveSettings").addEventListener("click", () => {
      const value = $("#tokenInput").value.trim();
      if (value) {
        LS.set("token", value);
        $("#tokenInput").value = "";
        state.setupOpen = false;
        setUpdateStatus("");
      }
      render();
    });
    $("#forgetToken").addEventListener("click", () => { LS.set("token", ""); state.setupOpen = false; setUpdateStatus(""); render(); });
  }

  init().catch((e) => {
    console.error(e);
    const b = $("#banner"); b.hidden = false; b.textContent = "Could not load the app configuration: " + e.message;
  });
})();
