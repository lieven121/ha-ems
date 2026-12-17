"""Correct the solar forecast with what the panels actually produced.

Pure helpers, no Home Assistant imports. Two corrections, both learned from
the Energy dashboard's solar meter:

- a **scale**: actual / forecast over the last two weeks. Forecast services
  get a system's size, tilt or shading wrong in a steady way; this takes that
  out.
- a **same-day ratio**: actual / (scaled) forecast over today's finished
  hours. A sunny or overcast morning says a lot about the afternoon, so the
  ratio applies to the rest of today, fading out over a few hours like the
  house-load bias does.

The forecast the scale is learned from is the one the EMS planned with: a
log of the last forecast seen for each hour before that hour began.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta

from .energy_series import resample_energy_to_slots

LOG_DAYS = 15
SCALE_DAYS = 14
SCALE_MIN_DAYS = 3
SCALE_MIN_WH = 3000.0  # forecast energy needed before the scale is trusted
SCALE_MIN, SCALE_MAX = 0.3, 3.0
RATIO_MIN_WH = 300.0  # forecast energy so far today before the ratio counts
RATIO_MIN, RATIO_MAX = 0.2, 4.0
RATIO_FADE_H = 6.0


def hourly_wh(periods: Mapping[datetime, float], hours: list[datetime]) -> dict[datetime, float]:
    """Forecast energy per hour, from periods of any length (Wh per period)."""
    return dict(zip(hours, resample_energy_to_slots(periods, hours, 1.0), strict=True))


def update_log(
    log: dict[datetime, float],
    forecast: Mapping[datetime, float],
    now: datetime,
) -> None:
    """Record the forecast for every hour that hasn't started yet; prune old hours.

    Hours already under way keep the value they had before they began, so the
    log holds what the plan was made with, not a forecast that caught up with
    the weather.
    """
    if forecast:
        first = min(forecast).replace(minute=0, second=0, microsecond=0)
        last = max(forecast)
        hours = []
        ts = first
        while ts <= last:
            hours.append(ts)
            ts += timedelta(hours=1)
        for hour, wh in hourly_wh(forecast, hours).items():
            if hour > now:
                log[hour] = round(wh, 1)
    cutoff = now - timedelta(days=LOG_DAYS)
    for hour in [h for h in log if h < cutoff]:
        del log[hour]


def _pairs(
    log: Mapping[datetime, float],
    actual: Mapping[datetime, float],
    since: datetime,
    until: datetime,
) -> list[tuple[datetime, float, float]]:
    """(hour, forecast Wh, actual Wh) for finished hours with both values."""
    return [
        (hour, wh, actual[hour])
        for hour, wh in log.items()
        if since <= hour and hour + timedelta(hours=1) <= until and hour in actual
    ]


def learn_scale(
    log: Mapping[datetime, float], actual: Mapping[datetime, float], day_start: datetime
) -> float:
    """Actual / forecast over the days before *day_start* (local midnight today)."""
    pairs = _pairs(log, actual, day_start - timedelta(days=SCALE_DAYS), day_start)
    forecast = sum(f for _, f, _ in pairs)
    days = {hour.date() for hour, f, _ in pairs if f > 0}
    if forecast < SCALE_MIN_WH or len(days) < SCALE_MIN_DAYS:
        return 1.0
    produced = sum(a for _, _, a in pairs)
    return min(max(produced / forecast, SCALE_MIN), SCALE_MAX)


def today_ratio(
    log: Mapping[datetime, float],
    actual: Mapping[datetime, float],
    day_start: datetime,
    now: datetime,
    scale: float,
) -> float:
    """Actual / scaled forecast over today's finished hours."""
    pairs = _pairs(log, actual, day_start, now)
    forecast = sum(f for _, f, _ in pairs) * scale
    if forecast < RATIO_MIN_WH:
        return 1.0
    produced = sum(a for _, _, a in pairs)
    return min(max(produced / forecast, RATIO_MIN), RATIO_MAX)


def correct(
    forecast: Mapping[datetime, float],
    now: datetime,
    day_end: datetime,
    scale: float = 1.0,
    ratio: float = 1.0,
) -> dict[datetime, float]:
    """The forecast with the scale applied, and today's ratio on the rest of today."""
    out = {}
    for ts, wh in forecast.items():
        factor = scale
        if ts < day_end:
            hours_ahead = max((ts - now).total_seconds() / 3600.0, 0.0)
            fade = max(0.0, 1.0 - hours_ahead / RATIO_FADE_H)
            factor *= 1.0 + (ratio - 1.0) * fade
        out[ts] = wh * factor
    return out


def log_as_dict(log: Mapping[datetime, float]) -> dict[str, float]:
    return {hour.isoformat(): wh for hour, wh in log.items()}


def log_from_dict(raw: Mapping | None, parse) -> dict[datetime, float]:
    """Inverse of :func:`log_as_dict`; *parse* turns an ISO string into a datetime."""
    out: dict[datetime, float] = {}
    for key, value in (raw or {}).items():
        try:
            hour = parse(str(key))
            if hour is not None:
                out[hour] = float(value)
        except (TypeError, ValueError):
            continue
    return out
