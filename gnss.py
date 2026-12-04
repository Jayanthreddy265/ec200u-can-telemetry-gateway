"""
gnss.py - internal GNSS via quecgnss, NMEA GGA + RMC parsing.

  * init() starts the GNSS engine; if it fails, poll() retries later.
  * poll() is rate limited and never waits: quecgnss.read() returns whatever
    NMEA text is already buffered. Partial sentences are carried over to the
    next read.
  * Each sentence's *XX checksum is verified before it is used.
  * Latitude / longitude are converted from NMEA ddmm.mmmm to decimal degrees
    with integer maths and kept as fixed 6-decimal strings. QuecPython floats
    are single precision, which would lose ~0.5 m of resolution.
  * With no fix (GGA quality 0, RMC status V, or no valid sentence for
    GNSS_STALE_MS) all fix fields drop back to zero defaults.

Fields exported in Gnss.data (keys are used directly in the telemetry CSV):
  gnss_utc        int  hhmmss (UTC)
  gnss_date       int  ddmmyy
  gnss_lat/lon    str  decimal degrees, "-12.345678"
  gnss_fix        int  GGA fix quality (0 = none, 1 = GPS, 2 = DGPS, ...)
  gnss_sats       int  satellites in use
  gnss_alt_m      float altitude above MSL
  gnss_speed_kmh  float ground speed
  gnss_course_deg float course over ground
"""

import utime

from util import log, Throttle, TAG_GNSS

try:
    import quecgnss
except ImportError:
    quecgnss = None

GNSS_POLL_MS = 500              # NMEA is 1 Hz; poll twice per second
GNSS_READ_SIZE = 1024
GNSS_STALE_MS = 5000            # no valid fix sentence for this long -> no fix
GNSS_INIT_RETRY_MS = 30000
GNSS_MAX_PARTIAL = 256          # longest carry-over of an unfinished line
GNSS_STATE_WORKING = 2          # quecgnss.get_state() value when running

KNOTS_TO_KMH = 1.852
COORD_DECIMALS = 6
COORD_SCALE = 1000000           # 10^COORD_DECIMALS
MINUTES_PER_DEGREE = 60
ZERO_COORD = "0.000000"

# GGA field indices
GGA_TIME, GGA_LAT, GGA_NS, GGA_LON, GGA_EW, GGA_QUALITY, GGA_SATS, GGA_ALT = 1, 2, 3, 4, 5, 6, 7, 9
GGA_MIN_FIELDS = 10
# RMC field indices
RMC_TIME, RMC_STATUS, RMC_LAT, RMC_NS, RMC_LON, RMC_EW, RMC_SPEED, RMC_COURSE, RMC_DATE = 1, 2, 3, 4, 5, 6, 7, 8, 9
RMC_MIN_FIELDS = 10
RMC_VALID = "A"


def _default_data():
    return {
        "gnss_utc": 0,
        "gnss_date": 0,
        "gnss_lat": ZERO_COORD,
        "gnss_lon": ZERO_COORD,
        "gnss_fix": 0,
        "gnss_sats": 0,
        "gnss_alt_m": 0.0,
        "gnss_speed_kmh": 0.0,
        "gnss_course_deg": 0.0,
    }


def dm_to_decimal(value, hemi):
    """NMEA (d)ddmm.mmmm + hemisphere -> decimal degree string, 6 decimals.

    '4807.038','N'  -> '48.117300'
    '01131.000','W' -> '-11.516667'
    Raises ValueError on malformed input.
    """
    dot = value.find(".")
    if dot < 0:
        dot = len(value)
    if dot < 3:
        raise ValueError("bad coordinate")
    deg = int(value[:dot - 2])
    whole_min = int(value[dot - 2:dot])
    frac = value[dot + 1:dot + 1 + COORD_DECIMALS]
    frac = frac + "0" * (COORD_DECIMALS - len(frac))
    minutes_e6 = whole_min * COORD_SCALE + int(frac)          # < 60e6, small int
    deg_frac = (minutes_e6 + MINUTES_PER_DEGREE // 2) // MINUTES_PER_DEGREE
    if deg_frac >= COORD_SCALE:
        deg += 1
        deg_frac -= COORD_SCALE
    sign = "-" if hemi in ("S", "W") and (deg or deg_frac) else ""
    return "%s%d.%06d" % (sign, deg, deg_frac)


def _checksum_ok(line):
    """Validate '$....*HH'. Sentences without a checksum are rejected."""
    star = line.rfind("*")
    if star < 1 or star + 3 > len(line):
        return False
    cs = 0
    for ch in line[1:star]:
        cs ^= ord(ch)
    try:
        return cs == int(line[star + 1:star + 3], 16)
    except ValueError:
        return False


def _hhmmss(field):
    return int(field[:6]) if len(field) >= 6 else 0


def _float(field):
    return float(field) if field else 0.0


class Gnss:
    def __init__(self):
        self.data = _default_data()
        self._ready = False
        self._partial = ""
        self._last_poll = utime.ticks_ms()
        self._last_valid = None          # ticks of last sentence with a fix
        self._next_init = utime.ticks_ms()
        self._had_fix = False
        self.sentences_ok = 0
        self.sentences_bad = 0
        self._err = Throttle(30000)

    # ----------------------------------------------------------------- init
    def init(self):
        if quecgnss is None:
            log(TAG_GNSS, "quecgnss module not available - GNSS disabled")
            return False
        try:
            ret = quecgnss.init()
        except Exception as e:
            ret = e
        if ret == 0:
            self._ready = True
            log(TAG_GNSS, "init ok (state=%s)" % self._engine_state())
            return True
        log(TAG_GNSS, "init failed (%s), retry in %d s" % (ret, GNSS_INIT_RETRY_MS // 1000))
        self._next_init = utime.ticks_add(utime.ticks_ms(), GNSS_INIT_RETRY_MS)
        return False

    def _engine_state(self):
        try:
            return quecgnss.get_state()
        except Exception:
            return "?"

    # ----------------------------------------------------------------- poll
    def poll(self):
        """Non-blocking. Call every loop tick; does real work every GNSS_POLL_MS."""
        now = utime.ticks_ms()
        if utime.ticks_diff(now, self._last_poll) < GNSS_POLL_MS:
            return
        self._last_poll = now

        if not self._ready:
            if quecgnss is not None and utime.ticks_diff(now, self._next_init) >= 0:
                self.init()
            return

        try:
            ret = quecgnss.read(GNSS_READ_SIZE)
            chunk = ret[1] if isinstance(ret, tuple) else ret
            if chunk:
                if not isinstance(chunk, str):
                    chunk = chunk.decode()
                self._feed(chunk)
        except Exception as e:
            # UnicodeError from garbage bytes or a driver error: drop the carry-over.
            self._partial = ""
            self._err.log(TAG_GNSS, "read/parse error: %s" % e)

        if self._last_valid is not None and \
                utime.ticks_diff(now, self._last_valid) > GNSS_STALE_MS:
            self._no_fix()
            self._last_valid = None

    def _feed(self, text):
        lines = (self._partial + text).split("\n")
        tail = lines.pop()                       # possibly incomplete
        self._partial = tail if len(tail) <= GNSS_MAX_PARTIAL else ""
        for line in lines:
            line = line.strip()
            if len(line) < 7 or line[0] != "$":
                continue
            if not _checksum_ok(line):
                self.sentences_bad += 1
                continue
            kind = line[3:6]                     # talker-agnostic: GP/GN/GL/GA/BD
            try:
                if kind == "GGA":
                    self._parse_gga(line[:line.rfind("*")].split(","))
                elif kind == "RMC":
                    self._parse_rmc(line[:line.rfind("*")].split(","))
                else:
                    continue
                self.sentences_ok += 1
            except (ValueError, IndexError):
                self.sentences_bad += 1

    # -------------------------------------------------------------- parsers
    def _parse_gga(self, f):
        if len(f) < GGA_MIN_FIELDS:
            raise ValueError("short GGA")
        quality = int(f[GGA_QUALITY]) if f[GGA_QUALITY] else 0
        sats = int(f[GGA_SATS]) if f[GGA_SATS] else 0
        d = self.data
        if quality == 0 or not f[GGA_LAT] or not f[GGA_LON]:
            self._no_fix()
            d["gnss_sats"] = sats                # still useful diagnostically
            return
        lat = dm_to_decimal(f[GGA_LAT], f[GGA_NS])
        lon = dm_to_decimal(f[GGA_LON], f[GGA_EW])
        d["gnss_lat"] = lat
        d["gnss_lon"] = lon
        d["gnss_fix"] = quality
        d["gnss_sats"] = sats
        d["gnss_alt_m"] = _float(f[GGA_ALT])
        d["gnss_utc"] = _hhmmss(f[GGA_TIME])
        self._got_fix()

    def _parse_rmc(self, f):
        if len(f) < RMC_MIN_FIELDS:
            raise ValueError("short RMC")
        if f[RMC_STATUS] != RMC_VALID:
            self._no_fix()
            return
        d = self.data
        d["gnss_lat"] = dm_to_decimal(f[RMC_LAT], f[RMC_NS])
        d["gnss_lon"] = dm_to_decimal(f[RMC_LON], f[RMC_EW])
        d["gnss_speed_kmh"] = _float(f[RMC_SPEED]) * KNOTS_TO_KMH
        d["gnss_course_deg"] = _float(f[RMC_COURSE])
        d["gnss_utc"] = _hhmmss(f[RMC_TIME])
        d["gnss_date"] = int(f[RMC_DATE]) if f[RMC_DATE] else 0
        self._got_fix()

    def _got_fix(self):
        self._last_valid = utime.ticks_ms()
        if not self._had_fix:
            self._had_fix = True
            log(TAG_GNSS, "fix acquired: %s,%s sats=%d" % (
                self.data["gnss_lat"], self.data["gnss_lon"], self.data["gnss_sats"]))

    def _no_fix(self):
        if self._had_fix:
            self._had_fix = False
            log(TAG_GNSS, "fix lost")
        sats = self.data["gnss_sats"]
        self.data.update(_default_data())
        self.data["gnss_sats"] = sats

    # -------------------------------------------------------------- queries
    def has_fix(self):
        return self._had_fix

    def stats(self):
        return "fix=%d sats=%d ok=%d bad=%d" % (
            self.data["gnss_fix"], self.data["gnss_sats"],
            self.sentences_ok, self.sentences_bad)
