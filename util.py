"""
util.py - small shared helpers.

  * log()      : tagged console logging, e.g. "[UART] resync"
  * Throttle   : rate-limits a repeating log line so errors that happen every
                 loop tick do not flood the console (or slow the loop down)
  * Watchdog   : optional hardware watchdog wrapper (machine.WDT)

Kept dependency-free so every other module can import it.
"""

import utime

# Log tags used across the firmware (spec section 15).
TAG_BOOT = "BOOT"
TAG_CFG = "CFG"
TAG_UART = "UART"
TAG_CAN = "CAN"
TAG_GNSS = "GNSS"
TAG_NTP = "NTP"
TAG_NET = "NET"
TAG_AWS = "AWS"
TAG_S3 = "S3"
TAG_FILE = "FILE"
TAG_SYS = "SYS"


def log(tag, msg):
    """Print one tagged line. Never pass secrets in msg."""
    print("[%s] %s" % (tag, msg))


class Throttle:
    """Allow a message at most once per interval; count what was suppressed."""

    def __init__(self, interval_ms):
        self._interval = interval_ms
        self._last = None
        self._suppressed = 0

    def log(self, tag, msg):
        now = utime.ticks_ms()
        if self._last is not None and utime.ticks_diff(now, self._last) < self._interval:
            self._suppressed += 1
            return False
        self._last = now
        if self._suppressed:
            msg = "%s (+%d similar suppressed)" % (msg, self._suppressed)
            self._suppressed = 0
        log(tag, msg)
        return True


class Watchdog:
    """Hardware watchdog. period_s <= 0 disables it (useful while debugging).

    The period must be longer than the longest blocking call in the firmware
    (TLS handshakes, network registration wait), see DESIGN.md.
    """

    def __init__(self, period_s):
        self._wdt = None
        if not period_s or period_s <= 0:
            log(TAG_SYS, "watchdog disabled by config")
            return
        try:
            from machine import WDT
            self._wdt = WDT(period_s)
            log(TAG_SYS, "watchdog armed (%d s)" % period_s)
        except Exception as e:
            log(TAG_SYS, "watchdog unavailable: %s" % e)

    def feed(self):
        if self._wdt is not None:
            try:
                self._wdt.feed()
            except Exception:
                pass
