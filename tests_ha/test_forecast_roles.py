"""Which Energy-dashboard statistics feed the learned house load."""

from custom_components.ha_ems.forecast import _excluded_stats, _meter_roles

PREFS = {
    "energy_sources": [
        {"type": "grid", "stat_energy_from": "imp", "stat_energy_to": "exp"},
    ],
    "device_consumption": [
        {"stat_consumption": "subpanel"},
        {"stat_consumption": "charger", "included_in_stat": "subpanel"},
        {"stat_consumption": "fridge"},
    ],
}


def test_selected_devices_become_the_excluded_role() -> None:
    roles = _meter_roles(PREFS, ["charger"])
    assert roles["imports"] == ["imp"]
    assert roles["excluded"] == ["charger"]


def test_nothing_excluded_by_default() -> None:
    assert _meter_roles(PREFS)["excluded"] == []


def test_nested_device_is_not_subtracted_twice() -> None:
    assert _excluded_stats(PREFS, ["charger", "subpanel"]) == ["subpanel"]
    assert _excluded_stats(PREFS, ["charger", "fridge"]) == ["charger", "fridge"]
