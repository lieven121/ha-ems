"""Tests for the shared battery SoC step."""

import pytest

from ha_ems.const import (
    ACTION_CAR_CHARGE,
    ACTION_CHARGE,
    ACTION_DISCHARGE,
    ACTION_IDLE,
    ACTION_USE_NET,
)
from ha_ems.simulation import (
    car_battery_budget_w,
    one_way_efficiency,
    simulate_slot,
    step_soc,
)

# 10 kWh battery, 1 h slots: 100 W over a slot is 1 % of SoC.
KWH = 10.0
H = 1.0


@pytest.mark.parametrize(
    ("soc", "action", "cfg", "load_w", "expected"),
    [
        # idle: the house load comes from the battery
        (50, ACTION_IDLE, {}, 500, 45),
        # charge: wattage from the grid; the battery gets what the house leaves
        (50, ACTION_CHARGE, {"wattage": 3000}, 500, 75),
        # discharge: wattage out, the house's share included
        (50, ACTION_DISCHARGE, {"wattage": 1000}, 500, 40),
        # ...or the whole house load, if that is more
        (50, ACTION_DISCHARGE, {"wattage": 300}, 500, 45),
        # use_net: battery untouched...
        (50, ACTION_USE_NET, {}, 500, 50),
        # ...unless the grid draw is capped below the load
        (50, ACTION_USE_NET, {"max_wattage": 200}, 500, 47),
        # car charge: only the battery budget moves the SoC
        (50, ACTION_CAR_CHARGE, {}, 500, 50),
        (50, ACTION_CAR_CHARGE, {"use_battery_wattage": 1000}, 500, 40),
        (50, ACTION_CAR_CHARGE, {"use_battery_wattage": -1000}, 500, 60),
    ],
)
def test_actions(soc, action, cfg, load_w, expected):
    assert step_soc(soc, action, cfg, load_w, H, KWH) == pytest.approx(expected)


def test_default_wattage_used_when_config_has_none():
    assert step_soc(50, ACTION_CHARGE, {}, 500, H, KWH, 2000) == pytest.approx(65)


@pytest.mark.parametrize(
    ("soc", "action", "expected"),
    [
        (50, ACTION_CHARGE, 60),  # stops at the target
        (70, ACTION_CHARGE, 65),  # already past it: behaves as idle
        (45, ACTION_DISCHARGE, 40),  # stops at the floor
        (30, ACTION_DISCHARGE, 25),  # already below it: behaves as idle
    ],
)
def test_until_pct(soc, action, expected):
    until = 60 if action == ACTION_CHARGE else 40
    cfg = {"wattage": 3000, "until_pct": until}
    assert step_soc(soc, action, cfg, 500, H, KWH) == pytest.approx(expected)


def test_clamped_to_0_100():
    assert step_soc(95, ACTION_CHARGE, {"wattage": 5000}, 0, H, KWH) == 100
    assert step_soc(5, ACTION_IDLE, {}, 5000, H, KWH) == 0


def test_no_battery_leaves_soc_unchanged():
    assert step_soc(50, ACTION_IDLE, {}, 500, H, 0) == 50


def test_slot_length_scales_the_change():
    # A 15-minute slot moves a quarter as much as an hour.
    assert step_soc(50, ACTION_IDLE, {}, 400, 0.25, KWH) == pytest.approx(49)


@pytest.mark.parametrize(
    ("cfg", "expected"),
    [({}, 0.0), ({"use_battery_wattage": "1500"}, 1500.0), ({"use_battery_wattage": "x"}, 0.0)],
)
def test_car_battery_budget(cfg, expected):
    assert car_battery_budget_w(cfg) == expected


# ---- solar, losses and grid flows -------------------------------------------


def sim(soc, action, cfg=None, load=500, solar=0, **kw):
    return simulate_slot(soc, action, cfg or {}, load, H, KWH, solar_w=solar, **kw)


def test_idle_solar_surplus_charges_the_battery():
    r = sim(50, ACTION_IDLE, load=500, solar=2500)
    assert r.soc == pytest.approx(70)  # 2000 W surplus = 20 %
    assert r.import_kwh == 0 and r.export_kwh == 0


def test_idle_surplus_beyond_charge_cap_is_exported():
    r = sim(50, ACTION_IDLE, load=500, solar=2500, max_charge_w=1500)
    assert r.soc == pytest.approx(65)
    assert r.export_kwh == pytest.approx(0.5)


def test_idle_surplus_exported_once_full():
    r = sim(95, ACTION_IDLE, load=500, solar=2500)
    assert r.soc == 100
    assert r.export_kwh == pytest.approx(1.5)


def test_idle_partial_solar_reduces_battery_drain():
    r = sim(50, ACTION_IDLE, load=1000, solar=400)
    assert r.soc == pytest.approx(44)
    assert r.import_kwh == 0


def test_idle_empty_battery_imports_the_rest():
    r = sim(2, ACTION_IDLE, load=1000)
    assert r.soc == 0
    assert r.import_kwh == pytest.approx(0.8)


def test_use_net_charges_from_solar_surplus():
    # 2000 W solar - 500 W house = 1500 W into the battery, nothing exported.
    r = sim(50, ACTION_USE_NET, load=500, solar=2000)
    assert r.soc == pytest.approx(65)
    assert r.export_kwh == pytest.approx(0)
    assert r.import_kwh == pytest.approx(0)


def test_use_net_without_solar_flag_holds_battery_and_exports_surplus():
    r = sim(50, ACTION_USE_NET, {"use_solar": False}, load=500, solar=2000)
    assert r.soc == 50
    assert r.export_kwh == pytest.approx(1.5)
    r = sim(50, ACTION_USE_NET, load=1500, solar=500)
    assert r.import_kwh == pytest.approx(1.0)


def test_charge_wattage_is_the_grid_draw():
    r = sim(50, ACTION_CHARGE, {"wattage": 2000}, load=500)
    assert r.soc == pytest.approx(65)
    assert r.import_kwh == pytest.approx(2.0)


def test_charge_adds_solar_surplus_to_the_grid_draw():
    r = sim(50, ACTION_CHARGE, {"wattage": 1000}, load=500, solar=3500)
    assert r.soc == pytest.approx(90)
    assert r.import_kwh == pytest.approx(1.0) and r.export_kwh == 0


def test_charge_with_load_above_the_grid_draw_drains_the_battery():
    r = sim(50, ACTION_CHARGE, {"wattage": 1000}, load=1500)
    assert r.soc == pytest.approx(45)
    assert r.import_kwh == pytest.approx(1.0)


def test_charge_stops_exactly_at_target():
    r = sim(50, ACTION_CHARGE, {"wattage": 3000, "until_pct": 60}, load=500)
    assert r.soc == pytest.approx(60)
    assert r.import_kwh == pytest.approx(1.5)  # 1000 W charge + 500 W load
    r = sim(50, ACTION_CHARGE, {"wattage": 3000, "until_pct": 90}, load=500)
    assert r.soc == pytest.approx(75)
    assert r.import_kwh == pytest.approx(3.0)


def test_discharge_exports():
    r = sim(80, ACTION_DISCHARGE, {"wattage": 2000}, load=500)
    assert r.soc == pytest.approx(60)
    assert r.export_kwh == pytest.approx(1.5)


def test_efficiency_applies_both_ways():
    eta = one_way_efficiency(19)  # sqrt(0.81) = 0.9
    assert eta == pytest.approx(0.9)
    charged = sim(50, ACTION_CHARGE, {"wattage": 1000}, load=0, efficiency=eta)
    assert charged.soc == pytest.approx(59)
    assert sim(50, ACTION_IDLE, load=900, efficiency=eta).soc == pytest.approx(40)


# --- Conditions --------------------------------------------------------------

IDLE_DOWN_TO_40 = {
    "when": [{"on": "soc", "op": "above", "value": 40}],
    "otherwise": {"action": ACTION_USE_NET, "config": {}},
}


def test_soc_condition_switches_within_the_slot():
    # Idle would drain 50 -> 40 in half the slot; the other half uses the grid.
    res = simulate_slot(50, ACTION_IDLE, IDLE_DOWN_TO_40, 2000, H, KWH)
    assert res.soc == pytest.approx(40)
    assert res.import_kwh == pytest.approx(1.0)


def test_soc_condition_already_past_runs_the_fallback():
    assert step_soc(35, ACTION_IDLE, IDLE_DOWN_TO_40, 2000, H, KWH) == pytest.approx(35)


def test_soc_condition_not_reached_runs_the_action_all_slot():
    res = simulate_slot(80, ACTION_IDLE, IDLE_DOWN_TO_40, 1000, H, KWH)
    assert res.soc == pytest.approx(70)
    assert res.import_kwh == pytest.approx(0)


def test_soc_condition_can_also_switch_on_within_the_slot():
    # Idle charges from solar until 60, then the surplus is exported.
    cfg = {
        "when": [{"on": "soc", "op": "below", "value": 60}],
        "otherwise": {"action": ACTION_USE_NET, "config": {"use_solar": False}},
    }
    res = simulate_slot(50, ACTION_IDLE, cfg, 0, H, KWH, solar_w=2000)
    assert res.soc == pytest.approx(60)
    assert res.export_kwh == pytest.approx(1.0)


@pytest.mark.parametrize(("solar_w", "car_kwh"), [(3000, 2.5), (1000, 0.0)])
def test_surplus_condition_uses_the_forecast(solar_w, car_kwh):
    cfg = {
        "use_solar": True,
        "use_net_wattage": 0,
        "when": [{"on": "surplus", "op": "above", "value": 1500}],
        "otherwise": {"action": ACTION_USE_NET, "config": {"use_solar": False}},
    }
    res = simulate_slot(50, ACTION_CAR_CHARGE, cfg, 500, H, KWH, solar_w=solar_w)
    # The car takes the surplus; otherwise it is exported.
    assert res.export_kwh == pytest.approx((solar_w - 500) / 1000 - car_kwh)
    assert res.import_kwh == pytest.approx(0)


def test_car_on_solar_takes_the_surplus_beyond_its_grid_power():
    cfg = {"use_solar": True, "use_net_wattage": 1000}
    res = simulate_slot(50, ACTION_CAR_CHARGE, cfg, 500, H, KWH, solar_w=4000)
    assert res.export_kwh == pytest.approx(0)
    # Less surplus than the grid power: the car still gets its 1000 W.
    res = simulate_slot(50, ACTION_CAR_CHARGE, cfg, 500, H, KWH, solar_w=1000)
    assert res.import_kwh == pytest.approx(0.5)


def test_surplus_rule_wraps_a_slot_with_its_own_condition():
    from ha_ems.conditions import with_surplus_rule

    # Battery full and plenty of sun: the car takes the surplus.
    action, cfg = with_surplus_rule(ACTION_IDLE, IDLE_DOWN_TO_40, 98, 1500)
    res = simulate_slot(99, action, cfg, 500, H, KWH, solar_w=3000)
    assert (res.soc, res.export_kwh) == (pytest.approx(99), pytest.approx(0))
    # No sun: the slot's own condition runs, idle down to 40 then the grid.
    res = simulate_slot(50, action, cfg, 2000, H, KWH)
    assert (res.soc, res.import_kwh) == (pytest.approx(40), pytest.approx(1.0))


def test_standby_draw_comes_out_of_the_battery():
    # 200 W for an hour from a 10 kWh battery is 2 %, nothing from the grid.
    res = simulate_slot(50, ACTION_USE_NET, {}, 0, H, KWH, standby_w=200, standby_floor=10)
    assert (res.soc, res.import_kwh) == (pytest.approx(48), pytest.approx(0))


def test_standby_draw_stops_at_the_reserve():
    # Half of it fits above the 10 % reserve; the grid supplies the rest.
    res = simulate_slot(11, ACTION_USE_NET, {}, 0, H, KWH, standby_w=200, standby_floor=10)
    assert (res.soc, res.import_kwh) == (pytest.approx(10), pytest.approx(0.1))
    res = simulate_slot(5, ACTION_USE_NET, {}, 0, H, KWH, standby_w=200, standby_floor=10)
    assert (res.soc, res.import_kwh) == (pytest.approx(5), pytest.approx(0.2))


def test_standby_draw_is_taken_once_in_a_split_slot():
    from ha_ems.optimizer import idle_floor_config

    # Idle down to 40 % then the grid: the split doesn't double the draw.
    cfg = idle_floor_config(40)
    plain = simulate_slot(50, ACTION_IDLE, cfg, 2000, H, KWH)
    res = simulate_slot(50, ACTION_IDLE, cfg, 2000, H, KWH, standby_w=200, standby_floor=10)
    assert res.soc == pytest.approx(plain.soc - 2)
    assert res.import_kwh == pytest.approx(plain.import_kwh)
