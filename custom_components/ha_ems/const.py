"""Constants for the HA-EMS integration."""

DOMAIN = "ha_ems"

# Platforms
PLATFORMS = ["sensor", "binary_sensor", "number", "switch", "button"]

# ---------------------------------------------------------------------------
# Config keys
# ---------------------------------------------------------------------------
CONF_PRICE_ENTITY_ID = "price_entity_id"
CONF_PRICE_ATTRIBUTE = "price_attribute"
CONF_START_KEY = "start_key"
CONF_PRICE_KEY = "price_key"
CONF_INJECTION_PRICE_KEY = "injection_price_key"

CONF_BATTERY_ENTITY_ID = "battery_entity_id"
CONF_BATTERY_SIZE_KWH = "battery_size_kwh"
CONF_ROUNDTRIP_LOSS_PCT = "roundtrip_loss_pct"

# Optional live sensors for slot conditions. Without a solar power entity the
# slot's solar forecast stands in for the live value.
CONF_SOLAR_POWER_ENTITY_ID = "solar_power_entity_id"
CONF_CAR_CONNECTED_ENTITY_ID = "car_connected_entity_id"

# Energy-dashboard device statistics (e.g. the EV charger) to leave out of the
# learned house load, because the EMS plans their energy itself.
CONF_LOAD_EXCLUDED_STATS = "load_excluded_stats"

# Schedulable non-battery devices (heat pump, boiler, aircon, ...).
# Stored on the config entry as a list of
# {"name": str, "default_wattage": float, "switch_entity_id": str | None}
CONF_DEVICES = "devices"
CONF_DEVICE_NAME = "name"
CONF_DEVICE_DEFAULT_WATTAGE = "default_wattage"
CONF_DEVICE_SWITCH_ENTITY_ID = "switch_entity_id"
CONF_DEVICE_CONTROL = "control"
CONF_DEVICE_MODES = "modes"

# How a device is scheduled per slot.
#   wattage - a per-slot power figure (dishwasher, car charger, ...)
#   switch  - plain on/off; the configured default wattage is the load estimate
#   modes   - pick one of several named modes; no per-slot power entry
DEVICE_CONTROL_WATTAGE = "wattage"
DEVICE_CONTROL_SWITCH = "switch"
DEVICE_CONTROL_MODES = "modes"
DEVICE_CONTROLS = [DEVICE_CONTROL_WATTAGE, DEVICE_CONTROL_SWITCH, DEVICE_CONTROL_MODES]

# ---------------------------------------------------------------------------
# Defaults
# ---------------------------------------------------------------------------
DEFAULT_PRICE_ATTRIBUTE = "data"
DEFAULT_START_KEY = "start"
DEFAULT_PRICE_KEY = "price"
DEFAULT_ROUNDTRIP_LOSS_PCT = 20.0

DEFAULT_MIN_BATTERY = 10.0
DEFAULT_MAX_BATTERY = 95.0
DEFAULT_AVG_CONSUMPTION = 300.0
DEFAULT_KWP = 3000.0  # watts — default max charge power from solar/inverter
DEFAULT_DEVICE_WATTAGE = 2000.0  # watts — default draw for a scheduled device
DEFAULT_CAR_SURPLUS_SOC = 98.0  # % — car charges on surplus once the battery is this full
DEFAULT_CAR_SURPLUS_W = 1500.0  # W — ...and solar beats the house load by this much

# ---------------------------------------------------------------------------
# Action strings
# ---------------------------------------------------------------------------
ACTION_IDLE = "idle"
ACTION_CHARGE = "charge"
ACTION_DISCHARGE = "discharge"
ACTION_USE_NET = "use_net"
ACTION_CAR_CHARGE = "car_charge"

ACTIONS = [ACTION_IDLE, ACTION_CHARGE, ACTION_DISCHARGE, ACTION_USE_NET, ACTION_CAR_CHARGE]

ACTION_LABELS: dict[str, str] = {
    ACTION_IDLE: "Idle",
    ACTION_CHARGE: "Charging",
    ACTION_DISCHARGE: "Discharging",
    ACTION_USE_NET: "Using Net",
    ACTION_CAR_CHARGE: "Car Charging",
}

# ---------------------------------------------------------------------------
# Slot conditions
# ---------------------------------------------------------------------------
# action_config["when"] is a list of {"on": COND_*, "op": OP_*, "value": float},
# all of which must hold; action_config["otherwise"] = {"action", "config"} is
# what runs when they don't.
COND_SOC = "soc"  # battery SoC, %
COND_SOLAR = "solar"  # solar power, W
COND_SURPLUS = "surplus"  # solar power minus expected house load, W
CONDITIONS = [COND_SOC, COND_SOLAR, COND_SURPLUS]
OP_ABOVE = "above"
OP_BELOW = "below"
OPS = [OP_ABOVE, OP_BELOW]
MAX_CONDITIONS = 2

# ---------------------------------------------------------------------------
# Entity unique-id suffixes / names
# ---------------------------------------------------------------------------
ENTITY_MIN_BATTERY = "ems_min_battery"
ENTITY_MAX_BATTERY = "ems_max_battery"
ENTITY_AVG_CONSUMPTION = "ems_avg_consumption"
ENTITY_ALLOW_DISCHARGE = "ems_allow_discharge"
ENTITY_ALLOW_IDLE_FOR_OPTIMIZE = "ems_allow_idle_for_optimize"
ENTITY_KWP = "ems_kwp"
ENTITY_MAX_DISCHARGE = "ems_max_discharge"
ENTITY_CYCLE_COST = "ems_cycle_cost"
ENTITY_STANDBY_LOSS = "ems_battery_standby_loss"
ENTITY_CAR_ON_SURPLUS = "ems_car_on_surplus"
ENTITY_CAR_SURPLUS_SOC = "ems_car_surplus_soc"
ENTITY_CAR_SURPLUS_W = "ems_car_surplus_w"
ENTITY_PLANNING = "ems_planning"
ENTITY_CURRENT_ACTION = "ems_current_action"
ENTITY_SOLAR_FORECAST = "ems_solar_forecast"
ENTITY_PREDICTED_LOAD = "ems_predicted_load"
ENTITY_OPTIMIZE = "ems_optimize"
ENTITY_DEVICE_PREFIX = "ems_device"

# ---------------------------------------------------------------------------
# Service names
# ---------------------------------------------------------------------------
SERVICE_PLANNING_IDLE = "planning_idle"
SERVICE_PLANNING_CHARGE = "planning_charge"
SERVICE_PLANNING_DISCHARGE = "planning_discharge"
SERVICE_PLANNING_USE_NET = "planning_use_net"
SERVICE_PLANNING_CHARGE_CAR = "planning_charge_car"
SERVICE_PLANNING_CAR_CHARGE_SLOT = "planning_car_charge_slot"
SERVICE_PLANNING_LOCK = "planning_lock"
SERVICE_PLANNING_CLEAR = "planning_clear"
SERVICE_PLANNING_OPTIMIZE = "planning_optimize"
SERVICE_PLANNING_DEVICE_SLOT = "planning_device_slot"
SERVICE_PLANNING_DEVICE_CLEAR = "planning_device_clear"
SERVICE_PLANNING_BULK = "planning_bulk"
SERVICE_PLANNING_BATTERY_GOAL = "planning_battery_goal"

# ---------------------------------------------------------------------------
# Service field names
# ---------------------------------------------------------------------------
FIELD_DEVICE_ID = "device_id"
FIELD_TIME = "time"
FIELD_LOCKED = "locked"
FIELD_CAR_USE_SOLAR = "car_use_solar"
FIELD_WATTAGE = "wattage"
FIELD_UNTIL_PCT = "until_pct"
FIELD_MAX_WATTAGE = "max_wattage"
FIELD_USE_SOLAR = "use_solar"
FIELD_START_TIME = "start_time"
FIELD_STOP_TIME = "stop_time"
FIELD_MAX_PRICE = "max_price"
FIELD_SLOTS_WANTED = "slots_wanted"
FIELD_ENERGY_KWH = "energy_kwh"
FIELD_TARGET_PCT = "target_pct"
FIELD_BY = "by"
FIELD_START = "start"
FIELD_END = "end"
FIELD_LOCK = "lock"
FIELD_CLEAR_LOCKED = "clear_locked"
FIELD_USE_NET_WATTAGE = "use_net_wattage"
FIELD_USE_BATTERY_WATTAGE = "use_battery_wattage"
FIELD_USE_BATTERY_UNTIL_PCT = "use_battery_until_pct"
FIELD_DEVICE_NAME = "device_name"
FIELD_MODE = "mode"
FIELD_ACTION = "action"
FIELD_SLOTS = "slots"
FIELD_DEVICES = "devices"
FIELD_WHEN = "when"
FIELD_OTHERWISE = "otherwise"

# ---------------------------------------------------------------------------
# Event name
# ---------------------------------------------------------------------------
EVENT_ACTION_CHANGED = "ha_ems_action_changed"

# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------
STORAGE_VERSION = 1

# Optimizer cap: maximum default wattage used when no explicit value given
MAX_DEFAULT_WATTAGE = 10000.0  # 10 kW
