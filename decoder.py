"""
decoder.py - decode CAN frames into named, scaled signals.

Table driven: each known CAN ID maps to a tuple of signal definitions

    (name, byte_offset, ustruct_format, size, scale, offset)

    physical_value = raw * scale + offset

Multi-byte payload fields are BIG endian (">"). Signed fields use "h" (int16)
and "i" (int32) so two's complement is handled by ustruct, not by hand.
Unknown CAN IDs are ignored silently. A signal that does not fit inside the
received DLC is skipped (its previous / default value is kept).

PLACEHOLDER VALUES
The CAN signal spec sheet was not available when this module was written.
Every byte layout, scale and offset below marked TODO(spec) is a placeholder
and must be verified against the spec sheet before field use. Signal names are what the rest of the firmware
uses, so only the numbers here should need to change.
"""

import ustruct

_unpack_from = ustruct.unpack_from

# ---------------------------------------------------------------------------
# Field encodings: (ustruct format, size in bytes). Multi-byte = big endian.
# ---------------------------------------------------------------------------
U8 = ("B", 1)
I8 = ("b", 1)
U16 = (">H", 2)
I16 = (">h", 2)
U32 = (">I", 4)
I32 = (">i", 4)

NO_SCALE = 1
NO_OFFSET = 0

# ---------------------------------------------------------------------------
# CAN IDs - vehicle (0xF2..0xFB)
# TODO(spec): confirm which message lives at which ID. The spec names 8 groups
# for 10 IDs; battery and RC input are assumed to use two IDs each.
# ---------------------------------------------------------------------------
CAN_ID_ODOMETRY = 0xF2
CAN_ID_VEHICLE_STATUS = 0xF3
CAN_ID_LOAD = 0xF4
CAN_ID_MOTION = 0xF5
CAN_ID_BATTERY = 0xF6
CAN_ID_BATTERY_FAULTS = 0xF7
CAN_ID_BAROMETER = 0xF8
CAN_ID_RC_INPUT_A = 0xF9
CAN_ID_RC_INPUT_B = 0xFA
CAN_ID_ENCODER = 0xFB

# ---------------------------------------------------------------------------
# CAN IDs - motor controllers (0xD0..0xDB): 4 controllers x 3 messages.
# Assumed layout: controller N owns IDs BASE + N*3 + {0,1,2}
#   FL = D0..D2, FR = D3..D5, RL = D6..D8, RR = D9..DB
# TODO(spec): confirm grouping (could instead be interleaved by message type).
# ---------------------------------------------------------------------------
CAN_ID_MOTOR_BASE = 0xD0
MOTOR_MSGS_PER_CONTROLLER = 3
MOTOR_POSITIONS = ("fl", "fr", "rl", "rr")     # front-left, front-right, rear-left, rear-right
MOTOR_MSG_DRIVE = 0      # rpm / currents / duty
MOTOR_MSG_POWER = 1      # supply voltage / temperatures / power
MOTOR_MSG_STATUS = 2     # odometer / fault / status

BATTERY_FAULT_BYTES = 8

# ---------------------------------------------------------------------------
# Scale / offset constants.  ALL TODO(spec): placeholders until spec sheet.
# ---------------------------------------------------------------------------
# Odometry
ODOM_DISTANCE_SCALE = 0.001      # TODO(spec) m per bit
ODOM_HEADING_SCALE = 0.01        # TODO(spec) deg per bit
ODOM_TRIP_SCALE = 0.1            # TODO(spec) m per bit
# Load
LOAD_MASS_SCALE = 0.1            # TODO(spec) kg per bit
# Motion
MOTION_LIN_VEL_SCALE = 0.001     # TODO(spec) m/s per bit
MOTION_ANG_VEL_SCALE = 0.001     # TODO(spec) rad/s per bit
MOTION_ACCEL_SCALE = 0.01        # TODO(spec) m/s^2 per bit
# Main battery
BATT_VOLTAGE_SCALE = 0.01        # TODO(spec) V per bit
BATT_CURRENT_SCALE = 0.1         # TODO(spec) A per bit (signed: +discharge?)
BATT_TEMP_SCALE = 0.1            # TODO(spec) degC per bit
BATT_TEMP_OFFSET = 0             # TODO(spec) e.g. -40 if sent unsigned
# Barometer
BARO_PRESSURE_SCALE = 1          # TODO(spec) Pa per bit
BARO_TEMP_SCALE = 0.01           # TODO(spec) degC per bit
BARO_ALT_SCALE = 0.1             # TODO(spec) m per bit
# Motor controllers
MOTOR_CURRENT_SCALE = 0.1        # TODO(spec) A per bit
MOTOR_DUTY_SCALE = 0.1           # TODO(spec) % per bit
MOTOR_VOLTAGE_SCALE = 0.1        # TODO(spec) V per bit
MOTOR_TEMP_SCALE = 0.1           # TODO(spec) degC per bit
MOTOR_TEMP_OFFSET = 0            # TODO(spec)


def _sig(name, pos, enc, scale=NO_SCALE, offset=NO_OFFSET):
    return (name, pos, enc[0], enc[1], scale, offset)


# ---------------------------------------------------------------------------
# Vehicle message definitions (byte positions are TODO(spec) placeholders)
# ---------------------------------------------------------------------------
_VEHICLE_TABLE = {
    CAN_ID_ODOMETRY: (
        _sig("odom_distance_m", 0, I32, ODOM_DISTANCE_SCALE),
        _sig("odom_heading_deg", 4, I16, ODOM_HEADING_SCALE),
        _sig("odom_trip_m", 6, U16, ODOM_TRIP_SCALE),
    ),
    CAN_ID_VEHICLE_STATUS: (
        _sig("ignition", 0, U8),            # 0 = off, non-zero = on
        _sig("vehicle_mode", 1, U8),
        _sig("vehicle_state", 2, U8),
        _sig("estop", 3, U8),
        _sig("status_flags", 4, U16),
        _sig("vehicle_error", 6, U16),
    ),
    CAN_ID_LOAD: (
        _sig("load_kg", 0, U16, LOAD_MASS_SCALE),
        _sig("load_pct", 2, U8),
        _sig("load_status", 3, U8),
        _sig("load_front_kg", 4, U16, LOAD_MASS_SCALE),
        _sig("load_rear_kg", 6, U16, LOAD_MASS_SCALE),
    ),
    CAN_ID_MOTION: (
        _sig("lin_vel_mps", 0, I16, MOTION_LIN_VEL_SCALE),
        _sig("ang_vel_radps", 2, I16, MOTION_ANG_VEL_SCALE),
        _sig("accel_x_mps2", 4, I16, MOTION_ACCEL_SCALE),
        _sig("accel_y_mps2", 6, I16, MOTION_ACCEL_SCALE),
    ),
    CAN_ID_BATTERY: (
        _sig("batt_voltage_v", 0, U16, BATT_VOLTAGE_SCALE),
        _sig("batt_current_a", 2, I16, BATT_CURRENT_SCALE),
        _sig("batt_soc_pct", 4, U8),
        _sig("batt_soh_pct", 5, U8),
        _sig("batt_temp_c", 6, I16, BATT_TEMP_SCALE, BATT_TEMP_OFFSET),
    ),
    # 8 raw fault bytes, each kept as an integer 0..255
    CAN_ID_BATTERY_FAULTS: tuple(
        _sig("batt_fault_%d" % i, i, U8) for i in range(BATTERY_FAULT_BYTES)),
    CAN_ID_BAROMETER: (
        _sig("baro_pressure_pa", 0, U32, BARO_PRESSURE_SCALE),
        _sig("baro_temp_c", 4, I16, BARO_TEMP_SCALE),
        _sig("baro_alt_m", 6, I16, BARO_ALT_SCALE),
    ),
    CAN_ID_RC_INPUT_A: (
        _sig("rc_ch1", 0, I16),
        _sig("rc_ch2", 2, I16),
        _sig("rc_ch3", 4, I16),
        _sig("rc_ch4", 6, I16),
    ),
    CAN_ID_RC_INPUT_B: (
        _sig("rc_ch5", 0, I16),
        _sig("rc_ch6", 2, I16),
        _sig("rc_switches", 4, U16),
        _sig("rc_link_quality", 6, U8),
        _sig("rc_failsafe", 7, U8),
    ),
    CAN_ID_ENCODER: (
        _sig("enc_left_count", 0, I32),
        _sig("enc_right_count", 4, I32),
    ),
}


def _motor_messages(p):
    """Three message definitions for one motor controller, prefix p ('fl'...)."""
    return {
        MOTOR_MSG_DRIVE: (
            _sig(p + "_rpm", 0, I16),
            _sig(p + "_motor_current_a", 2, I16, MOTOR_CURRENT_SCALE),
            _sig(p + "_batt_current_a", 4, I16, MOTOR_CURRENT_SCALE),
            _sig(p + "_duty_pct", 6, I16, MOTOR_DUTY_SCALE),
        ),
        MOTOR_MSG_POWER: (
            _sig(p + "_batt_voltage_v", 0, U16, MOTOR_VOLTAGE_SCALE),
            _sig(p + "_motor_temp_c", 2, I16, MOTOR_TEMP_SCALE, MOTOR_TEMP_OFFSET),
            _sig(p + "_ctrl_temp_c", 4, I16, MOTOR_TEMP_SCALE, MOTOR_TEMP_OFFSET),
            _sig(p + "_power_w", 6, I16),
        ),
        MOTOR_MSG_STATUS: (
            _sig(p + "_odometer", 0, I32),
            _sig(p + "_fault_code", 4, U16),
            _sig(p + "_status", 6, U8),
            _sig(p + "_mode", 7, U8),
        ),
    }


def _build_table():
    table = dict(_VEHICLE_TABLE)
    for idx, pos in enumerate(MOTOR_POSITIONS):
        base = CAN_ID_MOTOR_BASE + idx * MOTOR_MSGS_PER_CONTROLLER
        for msg, sigs in _motor_messages(pos).items():
            table[base + msg] = sigs
    return table


# CAN ID -> tuple of signal definitions. Built once at import.
SIGNAL_TABLE = _build_table()


def signal_names():
    """Every signal name the decoder can write (used to build state defaults)."""
    names = []
    for sigs in SIGNAL_TABLE.values():
        for s in sigs:
            names.append(s[0])
    return names


def decode(can_id, dlc, buf, off, out):
    """Decode the payload at buf[off:off+8] into dict `out`.

    Only the fields belonging to this CAN ID are written.
    Returns True for a known CAN ID, False (silently) otherwise.
    """
    sigs = SIGNAL_TABLE.get(can_id)
    if sigs is None:
        return False
    for name, pos, fmt, size, scale, offset in sigs:
        if pos + size > dlc:
            continue                            # not present in a short frame
        raw = _unpack_from(fmt, buf, off + pos)[0]
        if scale == NO_SCALE and offset == NO_OFFSET:
            out[name] = raw                     # keep integers as integers
        else:
            out[name] = raw * scale + offset
    return True
