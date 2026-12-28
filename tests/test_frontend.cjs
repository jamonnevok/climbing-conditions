const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

function app() {
  const nodes = new Map();
  function node(id) {
    if (!nodes.has(id)) nodes.set(id, {
      id, hidden: false, value: "", dataset: {}, textContent: "", innerHTML: "",
      style: { setProperty() {} }, classList: { toggle() {} },
      setAttribute(name, value) { this[name] = value; },
      addEventListener(name, fn) { this[name] = fn; },
    });
    return nodes.get(id);
  }
  const langs = ["en", "fr"].map((lang) => ({ ...node(`lang-${lang}`), dataset: { lang } }));
  const labels = ["app.subtitle", "app.legend"].map((key) => ({ ...node(key), dataset: { i18n: key } }));
  const storage = new Map();
  const times = ["2026-06-30T23:00:00Z", "2026-07-01T04:00:00Z", "2026-07-01T06:00:00Z", "2026-07-01T07:00:00Z"];
  const hourly = {
    t: times, kind: ["obs", "obs", "obs", "fc"], climbing: [false, false, true, true],
    mistral: [true, false, true, true], mistral_source: ["observed", null, "forecast", "mixed"],
    score: { climbing: [9, 8, 7, 6] }, drivers: { climbing: [[], [], [], []] },
  };
  for (const key of ["temp_c", "rh", "wind_ms", "wind_dir_deg", "gust_ms", "precip_mm", "wet_mm"]) hourly[key] = [1, 1, 1, 1];
  const data = {
    region: { timezone: "Europe/Paris" },
    meta: { processed_utc: "2026-07-01T06:00:00Z", sources: {},
      provider_failures: [{ kind: "forecast", failed: "Provider A", used: "Provider B" }] },
    now: { climbing: { t: times[2], score: 7, kind: "obs", drivers: [] } },
    days: { climbing: [{ date: "2026-07-01", score: 7, sunrise: "2026-07-01T03:30:00Z",
      sunset: "2026-07-01T20:00:00Z", best_window: { start: times[2], end: "2026-07-01T08:00:00Z", score: 6.5 } },
      { date: "2026-07-02", score: 4 }] }, hourly,
  };
  const responses = {
    "site-config.json": { regions: [{ id: "test", name: { en: "Test", fr: "Test" } }] },
    "i18n/en.json": JSON.parse(fs.readFileSync("config/i18n/en.json")),
    "i18n/fr.json": JSON.parse(fs.readFileSync("config/i18n/fr.json")),
    "data/index.json": { regions: [{ id: "test", available: true }] },
    "data/test/latest.json": data,
  };
  const context = {
    document: {
      documentElement: {}, querySelector: (s) => node(s.slice(1)),
      querySelectorAll: (s) => s === "[data-lang]" ? langs : s === "[data-i18n]" ? labels : [],
    },
    localStorage: { getItem: (key) => storage.get(key) ?? null, setItem: (key, value) => storage.set(key, value), removeItem: (key) => storage.delete(key) },
    navigator: { language: "en" }, location: { hostname: "localhost", pathname: "/" },
    fetch: async (url) => ({ ok: true, json: async () => responses[url.split("?")[0]] }),
    console, setTimeout, clearTimeout, Intl, Date,
  };
  vm.runInNewContext(fs.readFileSync("frontend/app.js", "utf8"), context);
  return { node, langs, labels, storage, data };
}

test("setup remains hidden until requested and survives language changes and save", async () => {
  const ui = app();
  await new Promise(setImmediate);
  assert.equal(ui.node("updateSetup").hidden, true);
  ui.node("refresh").click();
  assert.equal(ui.node("updateSetup").hidden, false);
  ui.langs[1].click();
  assert.equal(ui.node("updateSetup").hidden, false);
  assert.match(ui.node("updateStatus").textContent, /jeton/);
  ui.node("tokenInput").value = "test-token";
  ui.node("saveSettings").click();
  assert.equal(ui.node("updateSetup").hidden, true);
  assert.equal(ui.node("tokenInput").value, "");
  assert.equal(ui.node("updateStatus").textContent, "");
  ui.node("forgetToken").click();
  assert.equal(ui.node("updateSetup").hidden, true);
});

test("fallback, local daily Mistral and hourly chart sources are localized", async () => {
  const ui = app();
  await new Promise(setImmediate);
  assert.match(ui.node("banner").textContent, /Provider A failed; using Provider B/);
  assert.equal((ui.node("outlook").innerHTML.match(/mistral-day/g) || []).length, 1);
  const chart = ui.node("chart");
  assert.match(chart.innerHTML, /data-i="0"[^>]*height="3"/);
  assert.match(chart.innerHTML, /data-i="1"[^>]*height="120"/);
  assert.match(chart.innerHTML, /data-i="2"[^>]*stroke="currentColor"/);
  assert.doesNotMatch(chart.innerHTML, /data-i="1"[^>]*stroke="currentColor"/);
  chart.onmousemove({ target: { dataset: { i: "2" } } });
  assert.match(ui.node("hourDetail").textContent, /observed.*Mistral source: forecast/);
  chart.onmousemove({ target: { dataset: { i: "0" } } });
  assert.match(ui.node("hourDetail").textContent, /night/);
  assert.doesNotMatch(ui.node("hourDetail").textContent, /9\/10/);
  chart.onmousemove({ target: { dataset: { i: "3" } } });
  ui.langs[1].click();
  assert.match(ui.node("banner").textContent, /Provider A a échoué ; Provider B/);
  assert.match(ui.node("hourDetail").textContent, /prévision.*Source du mistral: mixte/);
  assert.match(ui.labels[1].textContent, /nuit.*meilleur créneau.*mistral/);
});
