"""
main.py - EC200U CAN-to-cellular telemetry gateway: boot sequence + main loop.

Boot:  config -> UART -> GNSS -> MQTT -> NTP -> S3 client
       -> upload/clean leftovers from earlier sessions -> open today's file
       -> upload today's leftovers (never the active file) -> main loop

Loop (~20 ms, cooperative, single-threaded):
       read UART -> resync on AA AA -> decode frames -> (GNSS poll)
       -> snapshot when interval elapsed -> push to bounded queue
       -> pop ONE record: log to file + publish
       -> rotate log at 300 s, queue previous file for S3 -> S3 step
       -> MQTT reconnect / keepalive -> housekeeping
"""

import gc
import utime

import config
import packet
import state
import timesync
from cloud import MqttLink, S3Uploader, get_imei, wait_network
from gnss import Gnss
from protocol import FrameReceiver
from storage import LogStore, folder_for_now
from util import log, Throttle, Watchdog, TAG_BOOT, TAG_CFG, TAG_SYS, TAG_S3, TAG_NTP

FW_VERSION = "1.0.0"

LOOP_PERIOD_MS = 20
SNAPSHOT_MS_IGNITION_ON = 1000
SNAPSHOT_MS_IGNITION_OFF = 5000
KEEPALIVE_IDLE_MS = 10000
GC_INTERVAL_MS = 5000
STATS_INTERVAL_MS = 60000
NTP_RETRY_INTERVAL_MS = 10 * 60 * 1000
BOOT_UPLOAD_BUDGET_MS = 3 * 60 * 1000     # then remaining leftovers go to the loop
FATAL_HALT_SLEEP_MS = 60000
BOOT_FAIL_RESTART_MS = 10000


class Gateway:
    # ================================================================ boot
    def boot(self):
        log(TAG_BOOT, "EC200U CAN telemetry gateway v%s starting" % FW_VERSION)
        cfg = config.load()                     # raises ConfigError -> halt
        self.cfg = cfg
        self.device_id = cfg["device_id"]
        self.wdt = Watchdog(cfg["watchdog_s"])
        feed = self.wdt.feed

        # 1. UART
        self.rx = FrameReceiver()

        # 2. GNSS (non-blocking; retries itself if init fails)
        self.gnss = Gnss()
        self.gnss.init()

        # 3. MQTT
        feed()
        wait_network()
        self.mqtt = MqttLink(cfg, get_imei())
        self.mqtt.connect_initial(feed=feed)

        # 4. NTP
        timesync.sync_ntp(cfg["ntp_host"], feed=feed)

        # 5. Local store + S3 client
        self.store = LogStore()
        self.s3 = S3Uploader(cfg, self.store)

        # 6. Leftovers from earlier sessions (folders other than today)
        today = self._today()
        self._upload_leftovers(self.store.closed_files(exclude_folder=today), "earlier-session")
        self.store.remove_empty_folders(keep_folder=today)

        # 7. Open today's file
        self.store.ensure_free_space()
        self.store.open_new()

        # 8. Today's leftovers (closed_files() always excludes the active file)
        self._upload_leftovers(self.store.closed_files(only_folder=today), "today's")

        self.queue = packet.RecordQueue()
        now = utime.ticks_ms()
        self._last_snapshot = now
        self._last_gc = now
        self._last_stats = now
        self._last_ntp_try = now
        self._loop_err = Throttle(10000)
        self._drop_log = Throttle(30000)
        gc.collect()
        log(TAG_BOOT, "boot complete, free mem %d B" % gc.mem_free())

    @staticmethod
    def _today():
        return folder_for_now()

    def _upload_leftovers(self, paths, label):
        if not paths:
            log(TAG_S3, "no %s leftovers" % label)
            return
        log(TAG_S3, "%d %s leftover file(s)" % (len(paths), label))
        start = utime.ticks_ms()
        blocking = True
        for path in paths:
            if blocking and utime.ticks_diff(utime.ticks_ms(), start) >= BOOT_UPLOAD_BUDGET_MS:
                log(TAG_S3, "boot upload budget used - rest continues in main loop")
                blocking = False
            if not blocking:
                self.s3.enqueue(path)
                continue
            if not self.s3.upload_now(path, feed=self.wdt.feed):
                # Network / clock problem: do not stall boot on every file.
                blocking = False

    # =========================================================== main loop
    def run(self):
        log(TAG_BOOT, "entering main loop (%d ms period)" % LOOP_PERIOD_MS)
        while True:
            t0 = utime.ticks_ms()
            self.wdt.feed()
            try:
                self._tick(t0)
            except MemoryError:
                gc.collect()
                self._loop_err.log(TAG_SYS, "MemoryError in loop - collected")
            except Exception as e:
                self._loop_err.log(TAG_SYS, "loop error: %s" % e)
            elapsed = utime.ticks_diff(utime.ticks_ms(), t0)
            if elapsed < LOOP_PERIOD_MS:
                utime.sleep_ms(LOOP_PERIOD_MS - elapsed)

    def _tick(self, now):
        # 1-3. Read UART, resync on AA AA, decode frames into state.
        self.rx.poll(state.apply_frame)

        # GNSS: rate limited internally, never blocks.
        self.gnss.poll()

        # 4. Snapshot when the interval elapsed AND fresh frames arrived.
        interval = SNAPSHOT_MS_IGNITION_ON if state.ignition_on() else SNAPSHOT_MS_IGNITION_OFF
        if utime.ticks_diff(now, self._last_snapshot) >= interval:
            self._last_snapshot = now
            if state.frames_since_snapshot() > 0:
                record = packet.build_record(state.snapshot(), self.gnss.data,
                                             timesync.unix_time())
                state.clear_frame_count()
                if self.queue.push(record):
                    self._drop_log.log(TAG_SYS, "queue full - dropped oldest (total %d)"
                                       % self.queue.dropped)

        # 5. Pop ONE record: log locally first (durable), then publish.
        record = self.queue.pop()
        if record is not None:
            closed = self.store.write_line(packet.file_json(record, self.device_id))
            if closed:
                self.s3.enqueue(closed)
            if self.mqtt.connected:
                self.mqtt.publish(packet.cloud_json(record))

        # 6. Rotate at 300 s, then upload the previous file (one step per tick).
        if self.store.rotate_due():
            closed = self.store.rotate()
            if closed:
                self.s3.enqueue(closed)
        self.s3.service()

        # 7. MQTT reconnect + keepalive (also keeps the link up with ignition off).
        self.mqtt.service()
        if self.mqtt.connected and self.mqtt.idle_ms() >= KEEPALIVE_IDLE_MS:
            self.mqtt.publish(packet.ping_json(timesync.unix_time()))

        self._housekeeping(now)

    def _housekeeping(self, now):
        if utime.ticks_diff(now, self._last_gc) >= GC_INTERVAL_MS:
            self._last_gc = now
            gc.collect()

        # Clock: prefer NTP; fall back to GNSS time while NTP keeps failing.
        if not timesync.is_synced():
            if self.gnss.has_fix():
                timesync.set_from_gnss(self.gnss.data["gnss_date"], self.gnss.data["gnss_utc"])
            elif self.mqtt.connected and \
                    utime.ticks_diff(now, self._last_ntp_try) >= NTP_RETRY_INTERVAL_MS:
                self._last_ntp_try = now
                log(TAG_NTP, "retrying NTP")
                timesync.sync_ntp(self.cfg["ntp_host"], retries=1, feed=self.wdt.feed)

        if utime.ticks_diff(now, self._last_stats) >= STATS_INTERVAL_MS:
            self._last_stats = now
            log(TAG_SYS, "uart[%s] frames=%d q=%d drop=%d mqtt=%s pub=%d gnss[%s] s3[%s] mem=%d"
                % (self.rx.stats(), state.frames_total(), len(self.queue), self.queue.dropped,
                   "up" if self.mqtt.connected else "down", self.mqtt.published,
                   self.gnss.stats(), self.s3.stats(), gc.mem_free()))


def main():
    gw = Gateway()
    try:
        gw.boot()
    except config.ConfigError as e:
        log(TAG_CFG, "FATAL: %s" % e)
        log(TAG_CFG, "stopped - fix /usr/config.json and reset the module")
        while True:                       # halt cleanly; nothing to run without config
            utime.sleep_ms(FATAL_HALT_SLEEP_MS)
    except Exception as e:
        # Unexpected boot failure (driver error etc.): restart rather than hang.
        log(TAG_BOOT, "FATAL boot error: %s - restarting in %d s"
            % (e, BOOT_FAIL_RESTART_MS // 1000))
        utime.sleep_ms(BOOT_FAIL_RESTART_MS)
        try:
            from misc import Power
            Power.powerRestart()
        except Exception:
            pass
        return
    gw.run()


main()
