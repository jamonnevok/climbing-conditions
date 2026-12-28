from pipeline import config


def test_regions_valid():
    regions = config.load_regions()
    r = regions[0]
    assert r["id"] == "be-namur" and abs(r["lat"] - 50.47) < 1e-9 and abs(r["lon"] - 4.87) < 1e-9
    assert r["timezone"] == "Europe/Brussels"
    provence = {x["id"]: x for x in regions if x["country"] == "FR"}
    assert provence["fr-calanques"]["stations"]["fixed"] == ["13022003", "13055029", "13005003"]
    assert provence["fr-sainte-victoire"]["stations"]["fixed"] == ["13111002", "13110003", "13001009"]
    assert all(x["timezone"] == "Europe/Paris" for x in provence.values())
    assert all(x["providers"]["forecast"] == ["ecmwf", "openmeteo"] for x in provence.values())
    assert all(x["providers"]["observation"] ==
               ["meteofrance_obs", "meteofrance_archive", "openmeteo_past"] for x in provence.values())
    assert provence["fr-sainte-victoire"]["forecast"]["target_altitude_m"] == 931
    assert "land_aware_interpolation" not in provence["fr-sainte-victoire"]["forecast"]
    assert "target_altitude_m" not in provence["fr-calanques"]["forecast"]
    assert all(x["forecast"]["ecmwf"]["resolution"] == "0p25" for x in provence.values())


def test_weights_match_spec():
    m = config.load_scoring()["modes"]
    assert set(m) == {"climbing"}
    assert m["climbing"]["weights"] == {"temperature": 27.5, "moisture": 20, "wetness": 27.5,
                                         "rain": 10, "wind": 7.5, "sun": 7.5}
    assert m["climbing"]["temp_ideal_c"] == [5, 15]
    assert m["climbing"]["moisture"] == {"rh_good": 60, "rh_bad": 92,
                                          "spread_good_c": 9, "spread_bad_c": 1.5, "rh_share": 0.5}


def _flat(d, p=""):
    out = set()
    for k, v in d.items():
        out |= _flat(v, p + k + ".") if isinstance(v, dict) else {p + k}
    return out


def test_languages_have_same_keys():
    i = config.load_i18n()
    assert _flat(i["en"]) == _flat(i["fr"])


def test_all_driver_keys_translated():
    names = {"temperature_cold", "temperature_warm", "moisture", "wetness", "rain", "wind_calm", "wind_strong", "sun",
             "cap_active_rain", "cap_very_wet"}
    for lang in config.load_i18n().values():
        assert names <= set(lang["drivers"])
