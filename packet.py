"""
packet.py - telemetry record, derived values, serialisation, bounded queue.

A record is an immutable tuple (unix_ts, csv_string) built once per snapshot.
The CSV is the canonical payload; both JSON forms wrap it:

  cloud packet (MQTT, short):  {"v":1,"d":"<csv>"}
  file packet  (JSON line)  :  {"device_id":"...","epoch":<ts>,"v":1,"d":"<csv>"}

The first CSV column is the Unix timestamp, so the cloud packet stays short
while still being time-stamped.

CSV COLUMN ORDER IS A CONTRACT WITH THE BACKEND. Never reorder or remove
columns; append new ones at the end and bump SCHEMA_VERSION.
CSV_HEADER holds the column names in order (see README).
"""

import ujson

from decoder import MOTOR_POSITIONS, BATTERY_FAULT_BYTES

SCHEMA_VERSION = 1
QUEUE_CAPACITY = 100

# --- derived signal names ---
D_LEFT_MAX_TEMP = "left_max_temp_c"
D_RIGHT_MAX_TEMP = "right_max_temp_c"
D_MOTOR_VOLT_AVG = "motor_batt_voltage_avg_v"
D_MOTOR_CURR_TOTAL = "motor_batt_current_total_a"
D_SYSTEM_POWER = "system_power_w"

# Precomputed key tuples (avoid string concatenation on every snapshot).
_LEFT_TEMP_KEYS = ("fl_motor_temp_c", "fl_ctrl_temp_c", "rl_motor_temp_c", "rl_ctrl_temp_c")
_RIGHT_TEMP_KEYS = ("fr_motor_temp_c", "fr_ctrl_temp_c", "rr_motor_temp_c", "rr_ctrl_temp_c")
_MOTOR_VOLT_KEYS = tuple(p + "_batt_voltage_v" for p in MOTOR_POSITIONS)
_MOTOR_CURR_KEYS = tuple(p + "_batt_current_a" for p in MOTOR_POSITIONS)
_FAULT_KEYS = tuple("batt_fault_%d" % i for i in range(BATTERY_FAULT_BYTES))
BYTE_MASK = 0xFF

# ---------------------------------------------------------------------------
# Fixed CSV column order: (key, decimals). DO NOT REORDER.
# ---------------------------------------------------------------------------
_COLUMNS_BASE = (
    ("ts", 0),
    # GNSS
    ("gnss_utc", 0), ("gnss_date", 0), ("gnss_lat", 6), ("gnss_lon", 6),
    ("gnss_fix", 0), ("gnss_sats", 0), ("gnss_alt_m", 1),
    ("gnss_speed_kmh", 2), ("gnss_course_deg", 1),
    # Vehicle status
    ("ignition", 0), ("vehicle_mode", 0), ("vehicle_state", 0), ("estop", 0),
    ("status_flags", 0), ("vehicle_error", 0),
    # Odometry / motion / encoders
    ("odom_distance_m", 3), ("odom_heading_deg", 2), ("odom_trip_m", 1),
    ("lin_vel_mps", 3), ("ang_vel_radps", 3), ("accel_x_mps2", 2), ("accel_y_mps2", 2),
    ("enc_left_count", 0), ("enc_right_count", 0),
    # Load
    ("load_kg", 1), ("load_pct", 0), ("load_status", 0), ("load_front_kg", 1), ("load_rear_kg", 1),
    # Main battery
    ("batt_voltage_v", 2), ("batt_current_a", 1), ("batt_soc_pct", 0), ("batt_soh_pct", 0),
    ("batt_temp_c", 1),
    ("batt_fault_0", 0), ("batt_fault_1", 0), ("batt_fault_2", 0), ("batt_fault_3", 0),
    ("batt_fault_4", 0), ("batt_fault_5", 0), ("batt_fault_6", 0), ("batt_fault_7", 0),
    # Barometer
    ("baro_pressure_pa", 0), ("baro_temp_c", 2), ("baro_alt_m", 1),
    # RC input
    ("rc_ch1", 0), ("rc_ch2", 0), ("rc_ch3", 0), ("rc_ch4", 0), ("rc_ch5", 0), ("rc_ch6", 0),
    ("rc_switches", 0), ("rc_link_quality", 0), ("rc_failsafe", 0),
)

# Per-motor columns, repeated in the fixed order fl, fr, rl, rr. DO NOT REORDER.
_MOTOR_COLUMN_SUFFIXES = (
    ("_rpm", 0), ("_motor_current_a", 1), ("_batt_current_a", 1), ("_duty_pct", 1),
    ("_batt_voltage_v", 1), ("_motor_temp_c", 1), ("_ctrl_temp_c", 1), ("_power_w", 0),
    ("_odometer", 0), ("_fault_code", 0), ("_status", 0), ("_mode", 0),
)

_COLUMNS_DERIVED = (
    (D_LEFT_MAX_TEMP, 1), (D_RIGHT_MAX_TEMP, 1), (D_MOTOR_VOLT_AVG, 2),
    (D_MOTOR_CURR_TOTAL, 1), (D_SYSTEM_POWER, 1),
)

_MAX_DECIMALS = 6
_FMT = tuple("%%.%df" % d for d in range(_MAX_DECIMALS + 1))


def _build_columns():
    cols = list(_COLUMNS_BASE)
    for p in ("fl", "fr", "rl", "rr"):           # fixed literal order on purpose
        for suffix, dec in _MOTOR_COLUMN_SUFFIXES:
            cols.append((p + suffix, dec))
    cols.extend(_COLUMNS_DERIVED)
    return tuple(cols)


COLUMNS = _build_columns()
CSV_HEADER = ",".join(c[0] for c in COLUMNS)


def _fmt(value, decimals):
    if isinstance(value, str):                   # GNSS coordinates are pre-formatted
        return value
    if decimals == 0:
        return str(int(round(value)))
    return _FMT[decimals] % value


def add_derived(s):
    """Add derived values to snapshot dict s (in place)."""
    s[D_LEFT_MAX_TEMP] = max(s[k] for k in _LEFT_TEMP_KEYS)
    s[D_RIGHT_MAX_TEMP] = max(s[k] for k in _RIGHT_TEMP_KEYS)

    # Average only controllers that have reported a voltage; 0 if none yet.
    total = 0
    count = 0
    for k in _MOTOR_VOLT_KEYS:
        v = s[k]
        if v > 0:
            total += v
            count += 1
    s[D_MOTOR_VOLT_AVG] = (total / count) if count else 0

    s[D_MOTOR_CURR_TOTAL] = sum(s[k] for k in _MOTOR_CURR_KEYS)

    # TODO(spec): confirm definition. Here: main pack voltage x pack current.
    s[D_SYSTEM_POWER] = s["batt_voltage_v"] * s["batt_current_a"]

    # 8 battery fault bytes expanded to plain integers 0..255.
    for k in _FAULT_KEYS:
        s[k] = int(s[k]) & BYTE_MASK


def build_record(snapshot, gnss_data, ts):
    """snapshot: dict from state.snapshot() (a copy, modified here).
    Returns (ts, csv)."""
    add_derived(snapshot)
    snapshot.update(gnss_data)
    snapshot["ts"] = ts
    get = snapshot.get
    csv = ",".join([_fmt(get(key, 0), dec) for key, dec in COLUMNS])
    return (ts, csv)


def cloud_json(record):
    return ujson.dumps({"v": SCHEMA_VERSION, "d": record[1]})


def file_json(record, device_id):
    return ujson.dumps({"device_id": device_id, "epoch": record[0],
                        "v": SCHEMA_VERSION, "d": record[1]})


def ping_json(ts):
    return ujson.dumps({"ping": ts})


class RecordQueue:
    """Fixed-capacity FIFO ring buffer. When full, push() drops the oldest."""

    def __init__(self, capacity=QUEUE_CAPACITY):
        self._buf = [None] * capacity
        self._cap = capacity
        self._head = 0
        self._len = 0
        self.dropped = 0

    def push(self, item):
        """Returns True if the oldest record had to be dropped."""
        dropped = False
        if self._len == self._cap:
            self._buf[self._head] = None
            self._head = (self._head + 1) % self._cap
            self._len -= 1
            self.dropped += 1
            dropped = True
        self._buf[(self._head + self._len) % self._cap] = item
        self._len += 1
        return dropped

    def pop(self):
        if self._len == 0:
            return None
        item = self._buf[self._head]
        self._buf[self._head] = None
        self._head = (self._head + 1) % self._cap
        self._len -= 1
        return item

    def __len__(self):
        return self._len
