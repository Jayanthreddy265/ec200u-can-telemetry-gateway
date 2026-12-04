"""
timesync.py - clock synchronisation and Unix timestamps.

  * sync_ntp(): NTP at boot with retries (default 3). Failure is logged clearly
    and the firmware keeps running; records then carry the module's
    unsynchronised clock until NTP (retried periodically by main) or GNSS time
    sets it.
  * set_from_gnss(): fallback that sets the RTC from an RMC date/time.
  * unix_time(): seconds since 1970-01-01 UTC, independent of whether the
    port's utime epoch is 1970 or 2000.
  * clock_valid(): False while the RTC still holds a pre-sync date; S3 uploads
    wait for this (AWS SigV4 rejects requests with clock skew > 15 min).
"""

import utime

from util import log, TAG_NTP

try:
    import ntptime
except ImportError:
    ntptime = None

NTP_DEFAULT_HOST = "pool.ntp.org"
NTP_RETRIES = 3
NTP_RETRY_DELAY_MS = 2000
NTP_OK = 0                       # QuecPython ntptime.settime() success code
UTC_TIMEZONE = 0

MIN_VALID_YEAR = 2024            # anything earlier = RTC never set
UNIX_2000_OFFSET = 946684800     # seconds from 1970-01-01 to 2000-01-01


def _detect_epoch_offset():
    """0 if utime counts from 1970, UNIX_2000_OFFSET if it counts from 2000."""
    try:
        if utime.mktime((2000, 1, 1, 0, 0, 0, 0, 0)) == 0:
            return UNIX_2000_OFFSET
    except Exception:
        pass
    return 0


_EPOCH_OFFSET = _detect_epoch_offset()
_synced = False
_source = None


def is_synced():
    return _synced


def source():
    return _source


def clock_valid():
    return utime.localtime()[0] >= MIN_VALID_YEAR


def unix_time():
    """Unix timestamp (UTC; the RTC is kept in UTC via timezone=0)."""
    return utime.mktime(utime.localtime()) + _EPOCH_OFFSET


def _fmt_now():
    t = utime.localtime()
    return "%04d-%02d-%02d %02d:%02d:%02d UTC" % (t[0], t[1], t[2], t[3], t[4], t[5])


def sync_ntp(host=NTP_DEFAULT_HOST, retries=NTP_RETRIES, feed=None, quiet=False):
    """Blocking (bounded) NTP sync. Returns True on success."""
    global _synced, _source
    if ntptime is None:
        log(TAG_NTP, "ntptime module not available - NTP sync FAILED")
        return False
    try:
        ntptime.sethost(host)
    except Exception:
        pass
    for attempt in range(1, retries + 1):
        if feed:
            feed()
        try:
            ret = ntptime.settime(timezone=UTC_TIMEZONE)
        except Exception as e:
            ret = e
        if ret == NTP_OK or (ret is None and clock_valid()):
            _synced = True
            _source = "ntp"
            log(TAG_NTP, "synced via %s: %s (attempt %d)" % (host, _fmt_now(), attempt))
            return True
        if not quiet:
            log(TAG_NTP, "attempt %d/%d failed: %s" % (attempt, retries, ret))
        if attempt < retries:
            utime.sleep_ms(NTP_RETRY_DELAY_MS)
    if not quiet:
        log(TAG_NTP, "SYNC FAILED after %d attempts - clock %s; will retry later "
            "(GNSS time used as fallback when a fix is available)" % (retries, _fmt_now()))
    return False


def set_from_gnss(date_ddmmyy, utc_hhmmss):
    """Set the RTC from an RMC date/time if NTP has not succeeded yet."""
    global _synced, _source
    if _synced or not date_ddmmyy:
        return False
    day = date_ddmmyy // 10000
    month = (date_ddmmyy // 100) % 100
    year = 2000 + date_ddmmyy % 100
    hour = utc_hhmmss // 10000
    minute = (utc_hhmmss // 100) % 100
    second = utc_hhmmss % 100
    if not (1 <= month <= 12 and 1 <= day <= 31 and hour < 24 and minute < 60
            and second < 60 and year >= MIN_VALID_YEAR):
        return False
    try:
        from machine import RTC
        weekday = utime.localtime(utime.mktime((year, month, day, 0, 0, 0, 0, 0)))[6]
        RTC().datetime((year, month, day, weekday, hour, minute, second, 0))
    except Exception as e:
        log(TAG_NTP, "RTC set from GNSS failed: %s" % e)
        return False
    _synced = True
    _source = "gnss"
    log(TAG_NTP, "clock set from GNSS: %s" % _fmt_now())
    return True
