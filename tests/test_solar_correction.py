"""Tests for correcting the solar forecast with metered production."""

from datetime import datetime, timedelta

import pytest

from ha_ems.solar_correction import correct, learn_scale, today_ratio, update_log

TODAY = datetime(2026, 12, 17)
SUN = range(9, 16)  # 7 sunny hours a day


def days_of(wh_per_hour, days, start=TODAY):
    return {
        start - timedelta(days=d) + timedelta(hours=h): wh_per_hour
        for d in range(1, days + 1)
        for h in SUN
    }


def test_scale_is_actual_over_forecast():
    log = days_of(200.0, 10)
    actual = days_of(340.0, 10)
    assert learn_scale(log, actual, TODAY) == pytest.approx(1.7)


def test_scale_needs_a_few_days():
    assert learn_scale(days_of(500.0, 2), days_of(1000.0, 2), TODAY) == 1.0


def test_scale_is_clamped():
    assert learn_scale(days_of(200.0, 10), days_of(5000.0, 10), TODAY) == 3.0


def test_scale_ignores_hours_without_a_meter_reading():
    log = days_of(200.0, 10)
    actual = days_of(340.0, 5)  # the meter only has the last five days
    assert learn_scale(log, actual, TODAY) == pytest.approx(1.7)


def test_today_ratio_from_finished_hours():
    log = {TODAY + timedelta(hours=h): 200.0 for h in SUN}
    actual = {TODAY + timedelta(hours=h): 600.0 for h in (9, 10)}
    now = TODAY + timedelta(hours=11, minutes=20)
    # Forecast so far, scaled: 2 h x 200 Wh x 1.5 = 600 Wh; produced 1200 Wh.
    assert today_ratio(log, actual, TODAY, now, 1.5) == pytest.approx(2.0)


def test_today_ratio_waits_for_enough_forecast():
    log = {TODAY + timedelta(hours=9): 50.0}
    actual = {TODAY + timedelta(hours=9): 200.0}
    assert today_ratio(log, actual, TODAY, TODAY + timedelta(hours=12), 1.0) == 1.0


def test_correct_applies_scale_everywhere_and_the_ratio_to_today_only():
    now = TODAY + timedelta(hours=12)
    forecast = {
        now: 100.0,  # now: full ratio
        now + timedelta(hours=3): 100.0,  # half faded
        TODAY + timedelta(days=1, hours=12): 100.0,  # tomorrow: scale only
    }
    out = correct(forecast, now, TODAY + timedelta(days=1), scale=1.5, ratio=2.0)
    assert out[now] == pytest.approx(300.0)
    assert out[now + timedelta(hours=3)] == pytest.approx(225.0)
    assert out[TODAY + timedelta(days=1, hours=12)] == pytest.approx(150.0)


def test_log_keeps_the_forecast_from_before_each_hour():
    log = {}
    at_10 = TODAY + timedelta(hours=9, minutes=50)
    update_log(log, {TODAY + timedelta(hours=h): 100.0 for h in SUN}, at_10)
    later = TODAY + timedelta(hours=11, minutes=30)
    update_log(log, {TODAY + timedelta(hours=h): 400.0 for h in SUN}, later)
    # 10:00 and 11:00 had begun by the second update: they keep 100.
    assert log[TODAY + timedelta(hours=10)] == pytest.approx(100.0)
    assert log[TODAY + timedelta(hours=11)] == pytest.approx(100.0)
    assert log[TODAY + timedelta(hours=12)] == pytest.approx(400.0)


def test_log_handles_odd_period_starts():
    # Forecast.Solar adds sunrise/sunset keys like 08:42.
    log = {}
    forecast = {
        TODAY + timedelta(hours=8, minutes=42): 30.0,
        TODAY + timedelta(hours=9): 200.0,
        TODAY + timedelta(hours=10): 300.0,
    }
    update_log(log, forecast, TODAY)
    assert log[TODAY + timedelta(hours=9)] == pytest.approx(200.0)
    assert log[TODAY + timedelta(hours=8)] == pytest.approx(30.0)


def test_log_drops_old_hours():
    old = TODAY - timedelta(days=20)
    log = {old: 100.0}
    update_log(log, {}, TODAY)
    assert old not in log
