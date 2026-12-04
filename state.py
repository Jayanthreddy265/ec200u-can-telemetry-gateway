"""
state.py - the single live state dictionary.

  * Every signal the decoder knows starts at a safe default (0), so a snapshot
    is always complete and valid, even before the first frame arrives.
  * Each decoded frame overwrites only its own fields (decoder.decode writes
    only the signals of that CAN ID).
  * Tracks how many valid frames arrived since the last snapshot, so the main
    loop only builds a record when there is fresh data.

The firmware is single-threaded (cooperative loop), so no locking is needed.
"""

import decoder

SAFE_DEFAULT = 0

_DEFAULTS = {}
for _name in decoder.signal_names():
    _DEFAULTS[_name] = SAFE_DEFAULT

# The one state dictionary.
STATE = dict(_DEFAULTS)

_frames_since_snapshot = 0
_frames_total = 0


def apply_frame(can_id, dlc, frame_type, buf, off):
    """FrameReceiver callback: decode one frame into STATE.

    frame_type is passed through by the STM32 protocol but not needed for
    decoding (TODO(spec) if it distinguishes std/ext IDs with equal numbers).
    """
    global _frames_since_snapshot, _frames_total
    if decoder.decode(can_id, dlc, buf, off, STATE):
        _frames_since_snapshot += 1
        _frames_total += 1
        return True
    return False                     # unknown CAN ID: ignored silently


def snapshot():
    """Shallow copy of the state; values are numbers, so this is a full copy."""
    return dict(STATE)


def frames_since_snapshot():
    return _frames_since_snapshot


def clear_frame_count():
    global _frames_since_snapshot
    _frames_since_snapshot = 0


def frames_total():
    return _frames_total


def ignition_on():
    return STATE["ignition"] != 0


def reset():
    """Restore every field to its safe default."""
    STATE.clear()
    STATE.update(_DEFAULTS)
    clear_frame_count()
