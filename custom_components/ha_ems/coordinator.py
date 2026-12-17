"""Coordinator for HA-EMS."""

from __future__ import annotations

import logging
import math
from dataclasses import replace
from datetime import datetime, timedelta
from functools import cached_property, partial
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.event import (
    async_call_later,
    async_track_point_in_time,
    async_track_state_change_event,
    async_track_time_change,
)
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util.dt import as_local, now, parse_datetime, start_of_local_day

from .conditions import (
    SURPLUS_CAR_CONFIG,
    Condition,
    describe_conditions,
    guard,
    is_met,
    strip_guard,
    summary,
    surplus_rule,
    surplus_rule_applies,
    with_surplus_rule,
)
from .const import (
    ACTION_CAR_CHARGE,
    ACTION_IDLE,
    COND_SOC,
    COND_SOLAR,
    COND_SURPLUS,
    CONF_BATTERY_ENTITY_ID,
    CONF_BATTERY_SIZE_KWH,
    CONF_CAR_CONNECTED_ENTITY_ID,
    CONF_DEVICE_CONTROL,
    CONF_DEVICE_DEFAULT_WATTAGE,
    CONF_DEVICE_MODES,
    CONF_DEVICE_NAME,
    CONF_DEVICE_SWITCH_ENTITY_ID,
    CONF_DEVICES,
    CONF_INJECTION_PRICE_KEY,
    CONF_LOAD_EXCLUDED_STATS,
    CONF_PRICE_ATTRIBUTE,
    CONF_PRICE_ENTITY_ID,
    CONF_PRICE_KEY,
    CONF_ROUNDTRIP_LOSS_PCT,
    CONF_SOLAR_POWER_ENTITY_ID,
    CONF_START_KEY,
    DEFAULT_DEVICE_WATTAGE,
    DEFAULT_ROUNDTRIP_LOSS_PCT,
    DEVICE_CONTROL_MODES,
    DEVICE_CONTROL_WATTAGE,
    DEVICE_CONTROLS,
    DOMAIN,
    ENTITY_SOLAR_FORECAST,
    EVENT_ACTION_CHANGED,
    MAX_DEFAULT_WATTAGE,
    STORAGE_VERSION,
)
from .energy_series import resample_energy_to_slots
from .forecast import EnergyDashboardSource
from .load_profile import LoadProfile, bias_factor, build_profile, predict_load_w
from .models import EMSSettings
from .optimizer import OptimizerSlot, optimize
from .simulation import one_way_efficiency, step_soc
from .solar_correction import (
    SCALE_DAYS,
    correct,
    learn_scale,
    log_as_dict,
    log_from_dict,
    today_ratio,
    update_log,
)

_LOGGER = logging.getLogger(__name__)

_UPDATE_INTERVAL = timedelta(minutes=5)
_SAVE_DELAY_S = 2
_PLANNING_RETENTION = timedelta(hours=48)
_PROFILE_HISTORY = timedelta(days=28)
_BIAS_REFRESH = timedelta(minutes=30)
# A condition must hold this long before its action takes over, so a short
# burst of sun doesn't start the car. The first check in a slot is immediate.
_GUARD_ON_DELAY = timedelta(minutes=2)


class EMSCoordinator(DataUpdateCoordinator[list[dict[str, Any]]]):
    """Coordinator that owns all EMS planning state."""

    def __init__(self, hass: HomeAssistant, config_entry: ConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=f"{DOMAIN}_{config_entry.entry_id}",
            update_interval=_UPDATE_INTERVAL,
        )
        self.config_entry = config_entry
        self._store: Store = Store(
            hass, STORAGE_VERSION, f"ha_ems_{config_entry.entry_id}"
        )
        # Planning dict: raw_start_str → {action, locked, action_config, devices}
        # where devices is {device_name: {"wattage": float}}
        self._planning: dict[str, dict[str, Any]] = {}
        # {"target_pct": float, "by": iso str}: the optimiser must have the
        # battery at target_pct by then. Dropped once the deadline has passed.
        self._battery_goal: dict[str, Any] | None = None

        # Live-editable values (backed by number/switch entities)
        self.settings = EMSSettings()

        # Solar forecast and learned house load, from the Energy dashboard.
        self._energy = EnergyDashboardSource(
            hass, config_entry.data.get(CONF_LOAD_EXCLUDED_STATS)
        )
        # Solar forecast as the forecast integrations give it, and corrected
        # with the learned scale and today's ratio (what the plan uses).
        self._solar_raw: dict[datetime, float] = {}
        self._solar_periods: dict[datetime, float] = {}
        # The forecast each hour had before it began, to learn the scale from.
        self._solar_log: dict[datetime, float] = {}
        self.solar_scale = 1.0
        self.solar_today_ratio = 1.0
        self.load_profile = LoadProfile()
        self._load_bias = 1.0
        self._bias_fetched: datetime | None = None

        self._last_action: str | None = None
        # Index into self.data of the slot containing "now", recomputed on
        # every refresh (and a refresh is scheduled at each slot boundary).
        self.current_slot_index: int | None = None
        self._unsub_slot_timer: Any | None = None  # cancels current slot-boundary timer

        # What the current slot runs right now, its conditions judged on live
        # values; see _resolve_live. Keys: action, action_config,
        # planned_action, condition, condition_met, rule.
        self.live: dict[str, Any] = {}
        # Per guard ("slot", "surplus"): whether it holds, and since when it
        # has been waiting to switch on. Reset at every slot boundary.
        self._guard_slot: str | None = None
        self._guard_on: dict[str, bool] = {}
        self._guard_since: dict[str, datetime] = {}
        self._unsub_guard_timer: Any | None = None

    # ------------------------------------------------------------------
    # Device info
    # ------------------------------------------------------------------

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self.config_entry.entry_id)},
            name=self.config_entry.title or "EMS",
            manufacturer="ha_ems",
            model="Energy Management System",
        )

    # ------------------------------------------------------------------
    # Schedulable devices
    # ------------------------------------------------------------------

    @cached_property
    def configured_devices(self) -> list[dict[str, Any]]:
        """Return the configured non-battery devices, normalised.

        Cached: any config change reloads the entry and builds a new coordinator.
        """
        raw = self._cfg().get(CONF_DEVICES) or []
        devices: list[dict[str, Any]] = []
        for entry in raw:
            name = str(entry.get(CONF_DEVICE_NAME, "")).strip()
            if not name:
                continue
            try:
                wattage = float(entry.get(CONF_DEVICE_DEFAULT_WATTAGE, DEFAULT_DEVICE_WATTAGE))
            except (TypeError, ValueError):
                wattage = DEFAULT_DEVICE_WATTAGE
            control = entry.get(CONF_DEVICE_CONTROL, DEVICE_CONTROL_WATTAGE)
            if control not in DEVICE_CONTROLS:
                control = DEVICE_CONTROL_WATTAGE
            modes = [
                {"name": str(m.get("name")), "wattage": m.get("wattage")}
                for m in (entry.get(CONF_DEVICE_MODES) or [])
                if str(m.get("name") or "").strip()
            ]
            devices.append(
                {
                    CONF_DEVICE_NAME: name,
                    CONF_DEVICE_CONTROL: control,
                    CONF_DEVICE_MODES: modes,
                    CONF_DEVICE_DEFAULT_WATTAGE: wattage,
                    CONF_DEVICE_SWITCH_ENTITY_ID: entry.get(CONF_DEVICE_SWITCH_ENTITY_ID),
                }
            )
        return devices

    @cached_property
    def _devices_by_name(self) -> dict[str, dict[str, Any]]:
        return {d[CONF_DEVICE_NAME]: d for d in self.configured_devices}

    def _device_config(self, name: str) -> dict[str, Any] | None:
        return self._devices_by_name.get(name)

    def _effective_device_wattage(
        self, name: str, scheduled: dict[str, Any]
    ) -> float:
        """Load estimate in watts for a device scheduled in one slot.

        Only 'wattage' devices carry a per-slot figure. On/off devices use their
        configured default, and mode devices use the mode's own wattage when one
        was given, otherwise the default -- so the battery forecast stays honest
        even where the user is never asked for a number.
        """
        device = self._device_config(name)
        if device is None:
            # Device removed from config but still present in stored planning.
            try:
                return float(scheduled.get("wattage") or 0)
            except (TypeError, ValueError):
                return 0.0

        control = device[CONF_DEVICE_CONTROL]
        default_w = float(device[CONF_DEVICE_DEFAULT_WATTAGE])

        if control == DEVICE_CONTROL_WATTAGE:
            raw = scheduled.get("wattage")
            if raw is None:
                return default_w
            try:
                return float(raw)
            except (TypeError, ValueError):
                return default_w

        if control == DEVICE_CONTROL_MODES:
            mode_name = scheduled.get("mode")
            for mode in device[CONF_DEVICE_MODES]:
                if mode["name"] == mode_name and mode.get("wattage") is not None:
                    return float(mode["wattage"])
            return default_w

        return default_w

    def device_schedule(self, start_str: str) -> dict[str, dict[str, Any]]:
        """Return the devices scheduled for the slot starting at *start_str*."""
        return self._planning.get(start_str, {}).get("devices", {}) or {}

    def _slot_load_w(self, slot: dict) -> float:
        """House load during *slot*: predicted baseline plus scheduled devices."""
        base = slot.get("base_load_w", self.settings.avg_consumption)
        return base + self._slot_device_wattage(slot)

    @property
    def max_charge_w(self) -> float:
        """Charge power cap (inverter limit), from the kWp setting."""
        return min(self.settings.kwp_w, MAX_DEFAULT_WATTAGE)

    @property
    def max_discharge_w(self) -> float:
        """Most power the battery may deliver in a planned discharge slot."""
        return min(self.settings.discharge_w, MAX_DEFAULT_WATTAGE)

    @property
    def efficiency(self) -> float:
        loss = self._cfg().get(CONF_ROUNDTRIP_LOSS_PCT, DEFAULT_ROUNDTRIP_LOSS_PCT)
        return one_way_efficiency(float(loss))

    @property
    def load_source(self) -> str:
        """Where the house-load forecast comes from: learned or average."""
        return "average" if self.load_profile.empty else "learned"

    def solar_energy_kwh(self, day_offset: int) -> float:
        """Forecast PV energy for today (0) or tomorrow (1), in kWh."""
        day = (now() + timedelta(days=day_offset)).date()
        total = sum(
            wh for ts, wh in self._solar_periods.items() if as_local(ts).date() == day
        )
        return round(total / 1000.0, 2)

    # ------------------------------------------------------------------
    # Forecasts: solar and learned house load
    # ------------------------------------------------------------------

    async def async_rebuild_load_profile(self, *_: Any) -> None:
        """Re-learn the weekly house-load profile and the solar forecast scale."""
        end = now().replace(minute=0, second=0, microsecond=0)
        scale_before = self.solar_scale
        await self._async_learn_solar_scale(end)
        history = await self._energy.async_house_load_history(end - _PROFILE_HISTORY, end)
        if not history:
            _LOGGER.debug("No energy history; house load stays at the average")
            if self.solar_scale != scale_before:
                self._bias_fetched = None
                await self.async_refresh()
            return
        self.load_profile = build_profile(history, end)
        self._bias_fetched = None
        _LOGGER.debug("Learned house-load profile from %d days", self.load_profile.days)
        self._async_save_planning()
        await self.async_refresh()

    @callback
    def async_start_load_learning(self) -> None:
        """Learn the profile now (in the background) and every night at 00:10."""
        self.config_entry.async_create_background_task(
            self.hass, self.async_rebuild_load_profile(), "ha_ems_load_profile"
        )
        self.config_entry.async_on_unload(
            async_track_time_change(
                self.hass, self.async_rebuild_load_profile, hour=0, minute=10, second=0
            )
        )

    async def _async_learn_solar_scale(self, end: datetime) -> None:
        """Learn actual / forecast solar energy over the last two weeks."""
        day_start = start_of_local_day(end)
        since = day_start - timedelta(days=SCALE_DAYS)
        await self._async_seed_solar_log(since)
        actual = await self._energy.async_solar_history(since, day_start)
        self.solar_scale = round(learn_scale(self._solar_log, actual, day_start), 3)
        _LOGGER.debug("Solar forecast scale: %.2f", self.solar_scale)

    async def _async_seed_solar_log(self, since: datetime) -> None:
        """Fill the log for hours before it began from the solar forecast sensor.

        Until this log existed, the sensor's hourly mean (W over an hour = Wh)
        was the uncorrected forecast, so its history is a valid start. Later
        hours are left alone: the sensor shows the corrected forecast now.
        """
        first = min(self._solar_log) if self._solar_log else now()
        if first <= since:
            return
        entity_id = er.async_get(self.hass).async_get_entity_id(
            "sensor", DOMAIN, f"{self.config_entry.entry_id}_{ENTITY_SOLAR_FORECAST}"
        )
        if not entity_id:
            return
        for hour, wh in (await self._energy.async_hourly_means(entity_id, since, first)).items():
            if hour < first:
                self._solar_log.setdefault(hour, round(wh, 1))

    async def _async_update_forecasts(self) -> None:
        """Fetch the solar forecast (cached) and refresh the short-term corrections."""
        current = now()
        raw = await self._energy.async_solar_forecast()
        if raw is not self._solar_raw:
            # A new fetch (the source caches for half an hour): log it.
            self._solar_raw = raw
            update_log(self._solar_log, raw, current)
            self._async_save_planning()
        if not (self._bias_fetched and current - self._bias_fetched < _BIAS_REFRESH):
            self._bias_fetched = current
            await self._async_update_biases(current)
        day_start = start_of_local_day(current)
        self._solar_periods = correct(
            raw,
            current,
            day_start + timedelta(days=1),
            self.solar_scale,
            self.solar_today_ratio,
        )

    async def _async_update_biases(self, current: datetime) -> None:
        """Today's solar ratio and the house-load bias over the last hours."""
        hour = current.replace(minute=0, second=0, microsecond=0)
        day_start = start_of_local_day(current)
        actual = await self._energy.async_solar_history(day_start, hour)
        self.solar_today_ratio = round(
            today_ratio(self._solar_log, actual, day_start, current, self.solar_scale), 3
        )
        if self.load_profile.empty:
            return
        recent = await self._energy.async_house_load_history(hour - timedelta(hours=4), hour)
        self._load_bias = bias_factor(
            self.load_profile, recent, current, self.settings.avg_consumption
        )

    def _slot_device_wattage(self, slot: dict) -> float:
        """Total draw in watts of every device scheduled in *slot*."""
        total = 0.0
        for dev in slot.get("devices") or []:
            watts = dev.get("manual_override_w")
            if watts is None:
                watts = dev.get("allocated_wattage_w")
            try:
                total += float(watts or 0)
            except (TypeError, ValueError):
                continue
        return total

    async def async_update_settings(self, **changes: Any) -> None:
        """Change one or more settings, validate them, and re-plan."""
        new = replace(self.settings, **changes)
        try:
            new.validate()
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err
        self.settings = new
        await self.async_refresh()

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    async def async_load_planning(self) -> None:
        """Load persisted planning from storage."""
        stored = await self._store.async_load()
        if stored and isinstance(stored, dict):
            self._planning = stored.get("planning", {})
            self._battery_goal = stored.get("battery_goal") or None
            self.load_profile = LoadProfile.from_dict(stored.get("profile"))
            self._solar_log = log_from_dict(stored.get("solar_log"), parse_datetime)
            _LOGGER.debug(
                "Loaded %d planning overrides from storage", len(self._planning)
            )

    @callback
    def _async_save_planning(self) -> None:
        """Schedule a debounced write; a burst of edits ends up as one save.

        Store flushes pending delayed writes on shutdown, so nothing is lost.
        """
        self._store.async_delay_save(self._stored_data, _SAVE_DELAY_S)

    def _stored_data(self) -> dict[str, Any]:
        return {
            "planning": self._planning,
            "profile": self.load_profile.as_dict(),
            "battery_goal": self._battery_goal,
            "solar_log": log_as_dict(self._solar_log),
        }

    def async_start_price_tracking(self) -> None:
        """Track the price entity so we refresh as soon as it becomes available.

        On HA startup, other integrations may not have populated their entity
        states yet when our coordinator first runs.  By subscribing to state
        changes on the price entity we automatically refresh (and therefore
        show stored planning) the moment the entity is ready.
        """
        price_entity_id = self._cfg().get(CONF_PRICE_ENTITY_ID)
        if not price_entity_id:
            return

        @callback
        def _on_price_state_change(event: Any) -> None:
            self.async_schedule_refresh()

        self.config_entry.async_on_unload(
            async_track_state_change_event(
                self.hass, [price_entity_id], _on_price_state_change
            )
        )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _cfg(self) -> dict[str, Any]:
        return self.config_entry.data  # type: ignore[return-value]

    def _detect_slot_duration(self, price_list: list[dict]) -> float:
        """Return slot duration in hours from raw price feed."""
        if len(price_list) < 2:
            return 1.0
        start_key = self._cfg().get(CONF_START_KEY, "start")
        try:
            t1 = parse_datetime(str(price_list[0][start_key]))
            t2 = parse_datetime(str(price_list[1][start_key]))
            if t1 and t2:
                return (t2 - t1).total_seconds() / 3600.0
        except (KeyError, TypeError, ValueError):
            pass
        return 1.0

    def _slot_duration_from_slots(self, slots: list[dict]) -> float:
        """Return slot duration in hours from already-built slot list."""
        if len(slots) < 2:
            return 1.0
        t1 = parse_datetime(slots[0]["start"])
        t2 = parse_datetime(slots[1]["start"])
        if t1 and t2:
            return (t2 - t1).total_seconds() / 3600.0
        return 1.0

    def _get_current_soc(self) -> float | None:
        """Read current battery SoC % from the configured entity."""
        battery_entity_id = self._cfg().get(CONF_BATTERY_ENTITY_ID)
        if not battery_entity_id:
            return None
        state = self.hass.states.get(battery_entity_id)
        if state is None or state.state in ("unknown", "unavailable", ""):
            return None
        try:
            return float(state.state)
        except (ValueError, TypeError):
            return None

    def _find_slot_start_str(self, time_str: str) -> str:
        """Return the raw start string from the price feed matching *time_str*.

        Falls back to *time_str* as-is if no slot matches yet, so a slot can be
        planned before its price is published. Raises if *time_str* is not a
        timestamp at all, since that would only leave an orphaned entry behind.
        """
        if parse_datetime(time_str) is None:
            raise ServiceValidationError(f"Invalid slot time: {time_str!r}")
        cfg = self._cfg()
        price_entity_id = cfg.get(CONF_PRICE_ENTITY_ID, "")
        price_attribute = cfg.get(CONF_PRICE_ATTRIBUTE, "data")
        start_key = cfg.get(CONF_START_KEY, "start")

        state = self.hass.states.get(price_entity_id)
        if state is None:
            return time_str
        price_data = state.attributes.get(price_attribute, [])
        if not isinstance(price_data, list):
            return time_str

        # Exact match first
        for entry in price_data:
            raw = str(entry.get(start_key, ""))
            if raw == time_str:
                return raw

        # Datetime comparison fallback
        input_dt = parse_datetime(time_str)
        if input_dt is None:
            return time_str
        for entry in price_data:
            raw = str(entry.get(start_key, ""))
            slot_dt = parse_datetime(raw)
            if slot_dt and slot_dt == input_dt:
                return raw

        return time_str

    # ------------------------------------------------------------------
    # Core data build
    # ------------------------------------------------------------------

    def _build_slots(self) -> list[dict[str, Any]]:
        """Read price entity, merge planning overrides, simulate battery."""
        cfg = self._cfg()
        price_entity_id = cfg.get(CONF_PRICE_ENTITY_ID, "")
        price_attribute = cfg.get(CONF_PRICE_ATTRIBUTE, "data")
        start_key = cfg.get(CONF_START_KEY, "start")
        price_key = cfg.get(CONF_PRICE_KEY, "price")
        injection_price_key = cfg.get(CONF_INJECTION_PRICE_KEY) or None
        battery_size_kwh: float | None = cfg.get(CONF_BATTERY_SIZE_KWH)

        state = self.hass.states.get(price_entity_id)
        if state is None:
            return []

        price_data = state.attributes.get(price_attribute, [])
        if not isinstance(price_data, list) or not price_data:
            return []

        slot_duration_h = self._detect_slot_duration(price_data)
        current_time = now()

        # Build normalised slot list
        slots: list[dict[str, Any]] = []
        for entry in price_data:
            raw_start = entry.get(start_key)
            if raw_start is None:
                continue
            start_str = str(raw_start)
            # A missing price (e.g. tomorrow's prices not yet published) must
            # not be read as 0, or the optimiser would treat the slot as free
            # and charge there. Leave such slots out of the plan entirely.
            try:
                price = float(entry.get(price_key))
            except (TypeError, ValueError):
                continue
            if not math.isfinite(price):
                continue

            slot: dict[str, Any] = {"start": start_str, "price": price}

            if injection_price_key:
                try:
                    slot["injection_price"] = float(entry.get(injection_price_key, 0))
                except (TypeError, ValueError):
                    slot["injection_price"] = 0.0

            override = self._planning.get(start_str, {})
            slot["action"] = override.get("action", ACTION_IDLE)
            slot["locked"] = override.get("locked", False)
            slot["action_config"] = dict(override.get("action_config", {}))
            slot["devices"] = [
                {
                    "name": dev_name,
                    "control": (self._device_config(dev_name) or {}).get(
                        CONF_DEVICE_CONTROL, DEVICE_CONTROL_WATTAGE
                    ),
                    "mode": dev_cfg.get("mode"),
                    "manual_override_w": dev_cfg.get("wattage"),
                    "allocated_wattage_w": self._effective_device_wattage(
                        dev_name, dev_cfg
                    ),
                }
                for dev_name, dev_cfg in (override.get("devices") or {}).items()
            ]
            slot["surplus_rule"] = self.settings.car_on_surplus and surplus_rule_applies(slot)
            slot["battery_prediction"] = None
            slots.append(slot)

        self._add_forecasts(slots, slot_duration_h, current_time)

        # Battery simulation
        if battery_size_kwh and battery_size_kwh > 0:
            current_soc = self._get_current_soc()
            if current_soc is not None:
                self._simulate_battery(
                    slots, current_soc, battery_size_kwh, slot_duration_h, current_time
                )

        return slots

    def _add_forecasts(
        self, slots: list[dict[str, Any]], slot_duration_h: float, current_time: datetime
    ) -> None:
        """Add solar_w, base_load_w and load_w (house + devices) to every slot."""
        starts = [parse_datetime(slot["start"]) for slot in slots]
        valid = [ts for ts in starts if ts is not None]
        solar = iter(resample_energy_to_slots(self._solar_periods, valid, slot_duration_h))
        base = iter(
            predict_load_w(
                self.load_profile,
                [as_local(ts) for ts in valid],
                as_local(current_time),
                self.settings.avg_consumption,
                self._load_bias,
            )
        )
        for slot, ts in zip(slots, starts, strict=True):
            if ts is None:
                slot["solar_w"] = 0.0
                slot["base_load_w"] = self.settings.avg_consumption
            else:
                slot["solar_w"] = round(next(solar), 1)
                slot["base_load_w"] = round(next(base), 1)
            slot["load_w"] = round(self._slot_load_w(slot), 1)

    def _simulate_battery(
        self,
        slots: list[dict],
        current_soc: float,
        battery_size_kwh: float,
        slot_duration_h: float,
        current_time: datetime,
    ) -> None:
        """Fill battery_prediction for slots starting from the current one forward."""
        # Find current slot index
        current_idx = None
        for i, slot in enumerate(slots):
            ts = parse_datetime(slot["start"])
            if ts and ts <= current_time < ts + timedelta(hours=slot_duration_h):
                current_idx = i
                break

        anchor_idx = current_idx if current_idx is not None else 0

        soc = current_soc
        settings = self.settings
        for i in range(anchor_idx, len(slots)):
            slot = slots[i]
            hours = slot_duration_h
            if i == current_idx:
                # Only what is left of the running slot can still move the SoC.
                hours = self._remaining_hours(slot, slot_duration_h, current_time)
            action, action_config = slot["action"], slot.get("action_config") or {}
            if slot.get("surplus_rule"):
                # Expected to start the car: the card marks these slots.
                slot["car_surplus"] = soc >= settings.car_surplus_soc and (
                    slot["solar_w"] - slot["load_w"] >= settings.car_surplus_w
                )
                action, action_config = with_surplus_rule(
                    action, action_config, settings.car_surplus_soc, settings.car_surplus_w
                )
            soc = step_soc(
                soc,
                action,
                action_config,
                slot["load_w"],
                hours,
                battery_size_kwh,
                solar_w=slot["solar_w"],
                max_charge_w=self.max_charge_w,
                efficiency=self.efficiency,
                standby_w=settings.battery_standby_w,
                standby_floor=settings.min_battery,
            )
            slot["battery_prediction"] = round(soc, 1)

        # Past slots get no prediction
        for i in range(anchor_idx):
            slots[i]["battery_prediction"] = None

    @staticmethod
    def _remaining_hours(slot: dict, slot_duration_h: float, current_time: datetime) -> float:
        """Hours left of *slot* at *current_time* (the full slot if not started)."""
        start = parse_datetime(slot["start"])
        if start is None:
            return slot_duration_h
        left = (start + timedelta(hours=slot_duration_h) - current_time).total_seconds() / 3600.0
        return min(max(left, 0.0), slot_duration_h)

    @property
    def current_slot(self) -> dict[str, Any] | None:
        """The slot containing "now", as of the last refresh."""
        idx = self.current_slot_index
        slots = self.data or []
        return slots[idx] if idx is not None and idx < len(slots) else None

    def _nowslot_idx(self, slots: list[dict]) -> int | None:
        """Return index of the slot that contains the current time."""
        if not slots:
            return None
        slot_duration_h = self._slot_duration_from_slots(slots)
        current_time = now()
        for i, slot in enumerate(slots):
            ts = parse_datetime(slot["start"])
            if ts and ts <= current_time < ts + timedelta(hours=slot_duration_h):
                return i
        return None

    # ------------------------------------------------------------------
    # DataUpdateCoordinator hook
    # ------------------------------------------------------------------

    def _prune_planning(self) -> None:
        """Drop planning entries for slots that ended long ago.

        Nothing else ever removes them, so without this the store grows by a
        day's worth of slots every day. Unparseable keys are dropped too: no
        price slot can ever match them.
        """
        if self._battery_goal is not None:
            by = parse_datetime(str(self._battery_goal.get("by")))
            if by is None or as_local(by) <= now():
                self._battery_goal = None
                self._async_save_planning()

        cutoff = now() - _PLANNING_RETENTION
        stale = []
        for key in self._planning:
            ts = parse_datetime(key)
            if ts is None:
                stale.append(key)
            elif ts.tzinfo is not None and ts < cutoff:
                stale.append(key)
        if stale:
            for key in stale:
                del self._planning[key]
            _LOGGER.debug("Pruned %d old planning entries", len(stale))
            self._async_save_planning()

    async def _async_update_data(self) -> list[dict[str, Any]]:
        self._prune_planning()
        await self._async_update_forecasts()
        slots = self._build_slots()

        idx = self.current_slot_index = self._nowslot_idx(slots)
        self._resolve_live(slots[idx] if idx is not None else None)

        # Schedule a precise refresh at the next slot boundary so the current
        # action sensor updates immediately when the slot changes rather than
        # waiting up to 5 minutes for the regular poll.
        self._schedule_next_slot_refresh(slots)

        return slots

    def _cancel_slot_timer(self) -> None:
        if self._unsub_slot_timer is not None:
            self._unsub_slot_timer()
            self._unsub_slot_timer = None

    # ------------------------------------------------------------------
    # Live conditions
    # ------------------------------------------------------------------

    def async_start_live_tracking(self) -> None:
        """Re-judge the current slot's conditions whenever a live value changes."""
        cfg = self._cfg()
        entities = [
            entity_id
            for entity_id in (
                cfg.get(CONF_BATTERY_ENTITY_ID),
                cfg.get(CONF_SOLAR_POWER_ENTITY_ID),
                cfg.get(CONF_CAR_CONNECTED_ENTITY_ID),
            )
            if entity_id
        ]
        if not entities:
            return

        @callback
        def _on_change(_event: Any) -> None:
            self._async_rejudge()

        self.config_entry.async_on_unload(
            async_track_state_change_event(self.hass, entities, _on_change)
        )

    @callback
    def _async_rejudge(self) -> None:
        """Resolve the current slot again; push to entities if anything changed."""
        before = self.live
        self._resolve_live(self.current_slot)
        if self.live != before:
            self.async_update_listeners()

    def _live_solar_w(self, slot: dict[str, Any]) -> float:
        """Solar power now, or the slot's forecast without a live sensor."""
        entity_id = self._cfg().get(CONF_SOLAR_POWER_ENTITY_ID)
        state = self.hass.states.get(entity_id) if entity_id else None
        if state is not None:
            try:
                value = float(state.state)
            except (TypeError, ValueError):
                value = None
            if value is not None and math.isfinite(value):
                if state.attributes.get("unit_of_measurement") == "kW":
                    value *= 1000.0
                return value
        return float(slot.get("solar_w") or 0.0)

    def _live_values(self, slot: dict[str, Any]) -> dict[str, float | None]:
        solar = self._live_solar_w(slot)
        return {
            COND_SOC: self._get_current_soc(),
            COND_SOLAR: solar,
            # Against the expected house load rather than the grid meter: once
            # the car takes the surplus, the meter no longer shows it.
            COND_SURPLUS: solar - float(slot.get("load_w") or 0.0),
        }

    def _car_connected(self) -> bool:
        """Whether the car is plugged in; always, without a sensor for it."""
        entity_id = self._cfg().get(CONF_CAR_CONNECTED_ENTITY_ID)
        if not entity_id:
            return True
        state = self.hass.states.get(entity_id)
        return state is not None and state.state in ("on", "home")

    def _guard_holds(
        self, name: str, conds: list[Condition], values: dict[str, float | None]
    ) -> bool:
        """Judge guard *name* with hysteresis.

        Switching off is immediate (the margin is in is_met). Switching on waits
        _GUARD_ON_DELAY, except on the first check in a slot.
        """
        was = self._guard_on.get(name)
        met = all(is_met(c, values.get(c["on"]), holding=bool(was)) for c in conds)
        if was is None or was or not met:
            self._guard_on[name] = met
            self._guard_since.pop(name, None)
            return met
        current = now()
        since = self._guard_since.setdefault(name, current)
        wait = since + _GUARD_ON_DELAY - current
        if wait <= timedelta(0):
            self._guard_on[name] = True
            del self._guard_since[name]
            return True
        self._schedule_guard_check(wait)
        return False

    def _schedule_guard_check(self, wait: timedelta) -> None:
        self._cancel_guard_timer()

        @callback
        def _on_timer(_now: Any) -> None:
            self._unsub_guard_timer = None
            self._async_rejudge()

        self._unsub_guard_timer = async_call_later(
            self.hass, wait.total_seconds() + 0.5, _on_timer
        )

    def _cancel_guard_timer(self) -> None:
        if self._unsub_guard_timer is not None:
            self._unsub_guard_timer()
            self._unsub_guard_timer = None

    def _resolve_live(self, slot: dict[str, Any] | None) -> None:
        """Work out what *slot* (the current one) runs right now.

        Fires EVENT_ACTION_CHANGED when that differs from before, whether a
        new slot started or a condition changed within one.
        """
        if slot is None:
            self.live = {}
            return
        if slot["start"] != self._guard_slot:
            self._guard_slot = slot["start"]
            self._guard_on.clear()
            self._guard_since.clear()
            self._cancel_guard_timer()

        planned, cfg = slot["action"], slot.get("action_config") or {}
        values = self._live_values(slot)
        live: dict[str, Any] = {
            "action": planned,
            "action_config": dict(cfg),
            "planned_action": planned,
            "summary": summary(planned, cfg),
            "condition": None,
            "condition_met": None,
            "rule": None,
        }
        settings = self.settings
        if slot.get("surplus_rule") and self._car_connected():
            conds = surplus_rule(settings.car_surplus_soc, settings.car_surplus_w)
            if self._guard_holds("surplus", conds, values):
                live.update(
                    action=ACTION_CAR_CHARGE,
                    action_config=dict(SURPLUS_CAR_CONFIG),
                    summary=f"Car charging on excess solar ({describe_conditions(conds)})",
                    condition=describe_conditions(conds),
                    condition_met=True,
                    rule="surplus",
                )
        else:
            self._guard_on.pop("surplus", None)
            self._guard_since.pop("surplus", None)

        g = guard(cfg)
        if g is not None and live["rule"] is None:
            conds, other, other_cfg = g
            met = self._guard_holds("slot", conds, values)
            live.update(
                action=planned if met else other,
                action_config=strip_guard(cfg) if met else other_cfg,
                condition=describe_conditions(conds),
                condition_met=met,
                rule="slot",
            )
        self.live = live

        action = live["action"]
        if self._last_action is None:
            # First resolve after startup/reload: nothing actually changed, so
            # seed the state without waking up automations.
            self._last_action = action
        elif action != self._last_action:
            prev, self._last_action = self._last_action, action
            self.hass.bus.async_fire(
                EVENT_ACTION_CHANGED,
                {
                    "entry_id": self.config_entry.entry_id,
                    "previous_action": prev,
                    "action": action,
                    "planned_action": planned,
                    "start": slot["start"],
                    "price": slot["price"],
                },
            )

    async def async_shutdown(self) -> None:
        """Stop the slot-boundary timer along with the regular poll.

        Without this, the timer of an unloaded coordinator keeps re-arming itself
        on every refresh, leaving one live coordinator behind per reload.
        """
        self._cancel_slot_timer()
        self._cancel_guard_timer()
        # Flush any debounced write now, so a reload that loads the store
        # straight away doesn't read stale planning.
        await self._store.async_save(self._stored_data())
        await super().async_shutdown()

    def _schedule_next_slot_refresh(self, slots: list[dict]) -> None:
        """Schedule a one-shot refresh at the start of the next slot.

        We cancel any existing timer first so the regular 5-minute poll
        cannot accumulate duplicate timers.  We also bypass async_schedule_refresh()
        (which uses async_call_later and can be overwritten) in favour of
        hass.async_create_task(async_refresh()) which cannot be cancelled.
        """
        # Cancel the previous boundary timer if still pending
        self._cancel_slot_timer()

        if not slots:
            return

        current_time = now()
        for slot in slots:
            ts = parse_datetime(slot["start"])
            if ts is not None and ts > current_time:
                # Fire 1 second after the slot start to ensure we're inside it
                refresh_at = ts + timedelta(seconds=1)

                @callback
                def _on_slot_start(_now: Any) -> None:
                    self._unsub_slot_timer = None
                    self.hass.async_create_task(self.async_refresh())

                self._unsub_slot_timer = async_track_point_in_time(
                    self.hass, _on_slot_start, refresh_at
                )
                return

    # ------------------------------------------------------------------
    # Planning mutations
    # ------------------------------------------------------------------

    def _validate_device(self, device_name: str, mode: str | None) -> None:
        device = self._device_config(device_name)
        if device is None:
            raise ServiceValidationError(f"Unknown device: {device_name!r}")
        if mode is not None:
            known_modes = [m["name"] for m in device[CONF_DEVICE_MODES]]
            if mode not in known_modes:
                raise ServiceValidationError(
                    f"Unknown mode {mode!r} for {device_name!r}; "
                    f"expected one of {known_modes}"
                )

    def _slot_entry(self, key: str) -> dict[str, Any]:
        """Return the planning entry for *key*, creating a default one."""
        existing = self._planning.get(key, {})
        entry = {
            "action": existing.get("action", ACTION_IDLE),
            "locked": existing.get("locked", False),
            "action_config": dict(existing.get("action_config") or {}),
            "devices": dict(existing.get("devices") or {}),
        }
        self._planning[key] = entry
        return entry

    @staticmethod
    def _scheduled(wattage: float | None, mode: str | None) -> dict[str, Any]:
        scheduled: dict[str, Any] = {}
        if wattage is not None:
            scheduled["wattage"] = wattage
        if mode is not None:
            scheduled["mode"] = mode
        return scheduled

    async def _async_commit(self) -> None:
        self._async_save_planning()
        await self.async_refresh()

    async def async_set_planning(
        self,
        time_str: str,
        action: str,
        locked: bool,
        action_config: dict[str, Any],
    ) -> None:
        """Set or update a single slot override.

        Device scheduling lives alongside the battery action in the same slot,
        so it is carried over rather than overwritten.
        """
        entry = self._slot_entry(self._find_slot_start_str(time_str))
        entry.update(action=action, locked=locked, action_config=action_config)
        await self._async_commit()

    async def async_set_device_slot(
        self,
        time_str: str,
        device_name: str,
        wattage: float | None = None,
        mode: str | None = None,
    ) -> None:
        """Schedule *device_name* in a single slot, leaving its battery action alone.

        On/off devices need neither argument; mode devices pass *mode*; only
        'wattage' devices carry a per-slot power figure.
        """
        self._validate_device(device_name, mode)
        entry = self._slot_entry(self._find_slot_start_str(time_str))
        entry["devices"][device_name] = self._scheduled(wattage, mode)
        await self._async_commit()

    async def async_clear_device_slot(self, time_str: str, device_name: str) -> None:
        """Unschedule *device_name* from a single slot."""
        key = self._find_slot_start_str(time_str)
        existing = self._planning.get(key)
        if not existing or device_name not in (existing.get("devices") or {}):
            return
        self._slot_entry(key)["devices"].pop(device_name)
        await self._async_commit()

    async def async_apply_bulk(self, items: list[dict[str, Any]]) -> None:
        """Apply many slot edits with a single save and a single refresh.

        Each item: {time, action|None, locked|None, action_config|None, devices},
        where devices maps a device name to {wattage?, mode?} to schedule it,
        or to None to unschedule it. An item with *locked* but no action only
        locks or unlocks the slot. Everything is validated before anything
        changes, so a bad item leaves the plan untouched.
        """
        resolved: list[tuple[str, dict[str, Any]]] = []
        for item in items:
            for name, dev in (item.get("devices") or {}).items():
                if dev is not None:
                    self._validate_device(name, dev.get("mode"))
            resolved.append((self._find_slot_start_str(item["time"]), item))

        for key, item in resolved:
            entry = self._slot_entry(key)
            if item.get("action") is not None:
                entry["action"] = item["action"]
                entry["locked"] = bool(item.get("locked") or False)
                entry["action_config"] = item.get("action_config") or {}
            elif item.get("locked") is not None:
                entry["locked"] = bool(item["locked"])
            for name, dev in (item.get("devices") or {}).items():
                if dev is None:
                    entry["devices"].pop(name, None)
                else:
                    entry["devices"][name] = self._scheduled(
                        dev.get("wattage"), dev.get("mode")
                    )

        await self._async_commit()

    async def async_lock_range(
        self,
        start_str: str,
        end_str: str | None,
        lock: bool,
    ) -> None:
        """Lock or unlock all slots from start to end (inclusive)."""
        slots = self._build_slots()
        if not slots:
            return

        start_dt = parse_datetime(start_str)
        end_dt = parse_datetime(end_str) if end_str else start_dt
        if start_dt is None or end_dt is None:
            raise ServiceValidationError(
                f"Invalid time range for lock: {start_str!r} – {end_str!r}"
            )

        for slot in slots:
            ts = parse_datetime(slot["start"])
            if ts is None:
                continue
            if start_dt <= ts <= end_dt:
                key = slot["start"]
                existing = self._planning.get(key, {})
                self._planning[key] = {
                    "action": existing.get("action", ACTION_IDLE),
                    "locked": lock,
                    "action_config": existing.get("action_config", {}),
                    "devices": dict(existing.get("devices") or {}),
                }

        await self._async_commit()

    async def async_clear(self, clear_locked: bool = False) -> None:
        """Clear planning overrides."""
        if clear_locked:
            self._planning.clear()
        else:
            self._planning = {
                k: v for k, v in self._planning.items() if v.get("locked", False)
            }
        await self._async_commit()

    async def async_charge_car(
        self,
        start_time: str | None,
        stop_time: str,
        max_price: float | None = None,
        slots_wanted: int | None = None,
        use_solar: bool = True,
        use_net_wattage: float | None = None,
        use_battery_wattage: float | None = None,
        use_battery_until_pct: float | None = None,
        energy_kwh: float | None = None,
    ) -> None:
        """Select cheapest slots within window for car charging.

        The amount is either *slots_wanted* or *energy_kwh*; the latter is
        turned into slots using *use_net_wattage* as the car's charging power.
        Without *start_time* the window starts now, and without *max_price*
        any price will do.
        """
        if (slots_wanted is None) == (energy_kwh is None):
            raise ServiceValidationError("Give either slots_wanted or energy_kwh")
        if energy_kwh is not None and not (use_net_wattage and use_net_wattage > 0):
            raise ServiceValidationError("energy_kwh needs use_net_wattage, the charging power")

        slots = self._build_slots()
        if not slots:
            return

        slot_duration_h = self._slot_duration_from_slots(slots)
        current_time = now()
        start_dt = parse_datetime(start_time) if start_time else current_time
        stop_dt = parse_datetime(stop_time)
        if start_dt is None or stop_dt is None:
            raise ServiceValidationError(
                f"Invalid start/stop for car charging: {start_time!r} / {stop_time!r}"
            )
        start_dt, stop_dt = as_local(start_dt), as_local(stop_dt)
        if energy_kwh is not None:
            per_slot_kwh = use_net_wattage * slot_duration_h / 1000.0  # type: ignore[operator]
            slots_wanted = max(1, math.ceil(energy_kwh / per_slot_kwh - 1e-9))

        candidates = []
        for slot in slots:
            ts = parse_datetime(slot["start"])
            # The slot has to fit in the window; one that is already running
            # when the window opens still counts.
            if ts is None or ts + timedelta(hours=slot_duration_h) <= start_dt or ts >= stop_dt:
                continue
            key = slot["start"]
            existing = self._planning.get(key, {})
            if existing.get("locked"):
                # Locked slots are the user's call; never repurpose them.
                continue
            if ts + timedelta(hours=slot_duration_h) <= current_time:
                continue  # already over
            if existing.get("action") == ACTION_CAR_CHARGE:
                # Re-running replaces the previous selection in this window
                # instead of adding to it.
                existing["action"] = ACTION_IDLE
                existing["action_config"] = {}
            if max_price is None or slot["price"] <= max_price:
                candidates.append(slot)

        candidates.sort(key=lambda s: s["price"])
        for slot in candidates[:slots_wanted]:
            key = slot["start"]
            existing = self._planning.get(key, {})
            action_config: dict[str, Any] = {"use_solar": use_solar}
            if use_net_wattage is not None:
                action_config["use_net_wattage"] = use_net_wattage
            if use_battery_wattage is not None:
                action_config["use_battery_wattage"] = use_battery_wattage
            if use_battery_until_pct is not None:
                action_config["use_battery_until_pct"] = use_battery_until_pct
            self._planning[key] = {
                "action": ACTION_CAR_CHARGE,
                "locked": False,
                "action_config": action_config,
                "devices": dict(existing.get("devices") or {}),
            }

        await self._async_commit()

    @property
    def battery_goal(self) -> dict[str, Any] | None:
        """The standing battery goal, {"target_pct", "by"}, if there is one."""
        return dict(self._battery_goal) if self._battery_goal else None

    async def async_set_battery_goal(self, target_pct: float | None, by: str | None) -> None:
        """Set (or, without a target, clear) the battery goal and re-plan."""
        if target_pct is None:
            self._battery_goal = None
        else:
            by_dt = parse_datetime(by) if by else None
            if by_dt is None:
                raise ServiceValidationError(f"Invalid time for the battery goal: {by!r}")
            by_dt = as_local(by_dt)
            if by_dt <= now():
                raise ServiceValidationError("The battery goal must lie in the future")
            self._battery_goal = {"target_pct": float(target_pct), "by": by_dt.isoformat()}
        self._async_save_planning()
        await self.async_optimize()

    def _soc_goal(
        self, slots: list[dict], slot_duration_h: float, current_time: datetime
    ) -> tuple[str, float] | None:
        """The goal as (key of the last slot ending by the deadline, target %).

        None while the deadline lies beyond the published prices: aiming for
        the last known slot instead would charge a day too early.
        """
        if not self._battery_goal:
            return None
        by = parse_datetime(str(self._battery_goal.get("by")))
        if by is None or not slots:
            return None
        by = as_local(by)
        duration = timedelta(hours=slot_duration_h)
        last_end = (parse_datetime(slots[-1]["start"]) or current_time) + duration
        if by > last_end:
            return None
        key = None
        for slot in slots:
            start = parse_datetime(slot["start"])
            if start is None or start + duration <= current_time:
                continue
            if start + duration > by:
                break
            key = slot["start"]
        return (key, float(self._battery_goal["target_pct"])) if key else None

    async def async_optimize(self) -> None:
        """Re-plan every unlocked future slot; see optimizer.optimize."""
        cfg = self._cfg()
        battery_size_kwh: float | None = cfg.get(CONF_BATTERY_SIZE_KWH)
        battery_kwh = float(battery_size_kwh) if battery_size_kwh and battery_size_kwh > 0 else 0.0

        slots = self._build_slots()
        if not slots:
            return

        slot_duration_h = self._slot_duration_from_slots(slots)
        current_time = now()

        current_soc = self._get_current_soc()
        if current_soc is None:
            current_soc = (self.settings.min_battery + self.settings.max_battery) / 2.0

        # All slots that haven't ended yet, locked/car ones included so the
        # simulation sees their effect on the battery.
        opt_slots: list[OptimizerSlot] = []
        for slot in slots:
            start = parse_datetime(slot["start"]) or current_time
            if start + timedelta(hours=slot_duration_h) <= current_time:
                continue
            existing = self._planning.get(slot["start"], {})
            fixed = bool(
                existing.get("locked") or existing.get("action") == ACTION_CAR_CHARGE
            )
            opt_slots.append(
                OptimizerSlot(
                    key=slot["start"],
                    price=slot["price"],
                    load_w=slot["load_w"],
                    solar_w=slot["solar_w"],
                    injection_price=slot.get("injection_price"),
                    hours=(
                        self._remaining_hours(slot, slot_duration_h, current_time)
                        if start <= current_time
                        else None
                    ),
                    fixed_action=existing.get("action", ACTION_IDLE) if fixed else None,
                    fixed_config=dict(existing.get("action_config") or {}) if fixed else {},
                )
            )

        # A few hundred thousand transitions: keep them off the event loop.
        plan = await self.hass.async_add_executor_job(
            partial(
                optimize,
                opt_slots,
                settings=self.settings,
                current_soc=current_soc,
                slot_hours=slot_duration_h,
                battery_kwh=battery_kwh,
                # Charge at the kWp setting; discharging has its own limit.
                charge_wattage=self.max_charge_w if battery_kwh else 0.0,
                discharge_wattage=self.max_discharge_w,
                soc_goal=self._soc_goal(slots, slot_duration_h, current_time),
                roundtrip_loss_pct=float(
                    cfg.get(CONF_ROUNDTRIP_LOSS_PCT, DEFAULT_ROUNDTRIP_LOSS_PCT)
                ),
            )
        )

        for key, (action, action_config) in plan.items():
            # Scheduled devices are treated as fixed load: the optimiser plans
            # the battery around them, it does not move them.
            entry = self._slot_entry(key)
            entry.update(action=action, locked=False, action_config=action_config)

        await self._async_commit()

# A config entry whose runtime_data holds its coordinator.
type EMSConfigEntry = ConfigEntry[EMSCoordinator]
