"""
cloud.py - AWS IoT Core MQTT (TLS 8883, X.509 client cert) and S3 upload.

MqttLink
  * Topic derived from the module IMEI: <topic_prefix>/<imei>/telemetry
  * Initial connect: 3 attempts. After that, and after any publish failure,
    reconnection is attempted from the main loop with exponential backoff.
    The umqtt internal reconnect thread is disabled (reconn=False) so the
    firmware stays single-threaded and predictable.
  * QoS 0: a publish never waits for a PUBACK. Durability comes from the local
    log + S3, so a lost MQTT message is not lost data.

S3Uploader
  * HTTPS PUT to https://<bucket>.s3.<region>.amazonaws.com/<device_id>/<folder>/<file>
    signed with AWS Signature V4 (UNSIGNED-PAYLOAD, so the file is read once).
  * Streams the file in UPLOAD_CHUNK pieces, one chunk per main-loop tick, so a
    ~100 kB file does not stall the loop. Only the TCP/TLS connect is
    blocking, bounded by S3_IO_TIMEOUT_S.
  * The local file is deleted only after HTTP 200/204. On any failure the file
    stays and is retried with backoff.
  * Never touches the file currently open for writing.
"""

import ubinascii
import uhashlib
import usocket
import utime

import timesync
from storage import split_path, file_size
from config import KEY_CERT_PEM, KEY_KEY_PEM
from util import log, Throttle, TAG_AWS, TAG_S3, TAG_NET

try:
    from umqtt import MQTTClient
except ImportError:
    MQTTClient = None

try:
    import ussl
except ImportError:
    ussl = None

# ----------------------------------------------------------------- MQTT
MQTT_INITIAL_RETRIES = 3
MQTT_RETRY_DELAY_MS = 3000
MQTT_KEEPALIVE_S = 60             # broker-side keepalive; we publish far more often
MQTT_RECONNECT_MIN_MS = 5000
MQTT_RECONNECT_MAX_MS = 120000
MQTT_HEALTH_CHECK_MS = 5000
MQTT_QOS = 0
MQTT_STATE_CONNECTED = 0          # MQTTClient.get_mqttsta()

NETWORK_WAIT_S = 60
NET_STAGE_READY = 3               # checkNet: stage 3 + state 1 = data call up
NET_STATE_READY = 1


def get_imei():
    try:
        import modem
        imei = modem.getDevImei()
        if isinstance(imei, str) and imei:
            return imei
    except Exception as e:
        log(TAG_NET, "IMEI read failed: %s" % e)
    return "unknown-imei"


def wait_network(timeout_s=NETWORK_WAIT_S):
    """Wait (bounded) for SIM + registration + data call. Returns True if ready."""
    try:
        import checkNet
        stage, st = checkNet.waitNetworkReady(timeout_s)
        ok = stage == NET_STAGE_READY and st == NET_STATE_READY
        log(TAG_NET, "network %s (stage=%s state=%s)" % ("ready" if ok else "NOT ready", stage, st))
        return ok
    except Exception as e:
        log(TAG_NET, "network check unavailable: %s" % e)
        return False


class MqttLink:
    def __init__(self, cfg, imei):
        self._cfg = cfg
        self.topic = "%s/%s/telemetry" % (cfg["topic_prefix"], imei)
        self._client = None
        self.connected = False
        now = utime.ticks_ms()
        self._last_pub = now
        self._last_health = now
        self._backoff = MQTT_RECONNECT_MIN_MS
        self._next_retry = now
        self.published = 0
        self.failures = 0
        self._err = Throttle(30000)

    def _drop(self):
        c = self._client
        self._client = None
        self.connected = False
        if c is not None:
            try:
                c.disconnect()
            except Exception:
                pass

    def _connect_once(self):
        if MQTTClient is None:
            raise OSError("umqtt not available")
        self._drop()
        cfg = self._cfg
        client = MQTTClient(cfg["device_id"], cfg["mqtt_endpoint"], cfg["mqtt_port"],
                            keepalive=MQTT_KEEPALIVE_S, ssl=True,
                            ssl_params={"cert": cfg[KEY_CERT_PEM], "key": cfg[KEY_KEY_PEM]},
                            reconn=False)
        client.connect()
        self._client = client
        self.connected = True
        self._backoff = MQTT_RECONNECT_MIN_MS
        self._last_pub = utime.ticks_ms()

    def connect_initial(self, retries=MQTT_INITIAL_RETRIES, feed=None):
        for attempt in range(1, retries + 1):
            if feed:
                feed()
            try:
                self._connect_once()
                log(TAG_AWS, "connected (attempt %d), topic %s" % (attempt, self.topic))
                return True
            except Exception as e:
                log(TAG_AWS, "connect attempt %d/%d failed: %s" % (attempt, retries, e))
                if attempt < retries:
                    utime.sleep_ms(MQTT_RETRY_DELAY_MS)
        log(TAG_AWS, "initial connect FAILED - logging locally, retrying from main loop")
        self._schedule_retry()
        return False

    def _schedule_retry(self):
        self._next_retry = utime.ticks_add(utime.ticks_ms(), self._backoff)
        self._backoff = min(self._backoff * 2, MQTT_RECONNECT_MAX_MS)

    def publish(self, payload):
        """Publish one message. Never raises. Returns True on success."""
        if not self.connected:
            return False
        try:
            self._client.publish(self.topic, payload, False, MQTT_QOS)
            self._last_pub = utime.ticks_ms()
            self.published += 1
            return True
        except Exception as e:
            self.failures += 1
            log(TAG_AWS, "publish failed: %s - will reconnect" % e)
            self._drop()
            self._backoff = MQTT_RECONNECT_MIN_MS
            self._schedule_retry()
            return False

    def idle_ms(self):
        return utime.ticks_diff(utime.ticks_ms(), self._last_pub)

    def service(self):
        """Reconnect when due; periodically verify the session is still up."""
        now = utime.ticks_ms()
        if self.connected:
            if utime.ticks_diff(now, self._last_health) >= MQTT_HEALTH_CHECK_MS:
                self._last_health = now
                try:
                    st = self._client.get_mqttsta()
                    if st != MQTT_STATE_CONNECTED:
                        log(TAG_AWS, "connection lost (state %s)" % st)
                        self._drop()
                        self._schedule_retry()
                except AttributeError:
                    pass                         # firmware without get_mqttsta
                except Exception:
                    pass
            return
        if utime.ticks_diff(now, self._next_retry) < 0:
            return
        try:
            self._connect_once()
            log(TAG_AWS, "reconnected")
        except Exception as e:
            self._err.log(TAG_AWS, "reconnect failed: %s (next in %d s)" % (e, self._backoff // 1000))
            self._drop()
            self._schedule_retry()


# ------------------------------------------------------------------- S3
S3_PORT = 443
S3_SERVICE = "s3"
UPLOAD_CHUNK = 2048
S3_IO_TIMEOUT_S = 15              # connect / send timeout
S3_POLL_TIMEOUT_S = 0.02          # per-tick wait while polling for the response
S3_RESPONSE_TIMEOUT_MS = 20000
S3_RETRY_MIN_MS = 30 * 1000
S3_RETRY_MAX_MS = 10 * 60 * 1000
S3_OK_STATUS = (200, 204)
S3_STEP_SLEEP_MS = 5              # used only by the blocking boot-time upload
S3_MAX_RESP = 512
UNSIGNED_PAYLOAD = "UNSIGNED-PAYLOAD"
SIGNED_HEADERS = "host;x-amz-content-sha256;x-amz-date"
SHA256_BLOCK = 64
_UNRESERVED = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_.~/"

JOB_SENDING = 1
JOB_RESPONSE = 2


def _sha256(data):
    return uhashlib.sha256(data).digest()


def _hmac_sha256(key, msg):
    if len(key) > SHA256_BLOCK:
        key = _sha256(key)
    key = key + b"\x00" * (SHA256_BLOCK - len(key))
    inner = bytes([b ^ 0x36 for b in key])
    outer = bytes([b ^ 0x5C for b in key])
    return _sha256(outer + _sha256(inner + msg))


def _hex(data):
    return ubinascii.hexlify(data).decode()


def _uri_encode(path):
    out = []
    for b in path.encode():
        if b in _UNRESERVED:
            out.append(chr(b))
        else:
            out.append("%%%02X" % b)
    return "".join(out)


class _Job:
    def __init__(self, path, key):
        self.path = path
        self.key = key
        self.size = 0
        self.sock = None
        self.raw = None
        self.file = None
        self.remaining = 0
        self.phase = JOB_SENDING
        self.resp = b""
        self.deadline = 0


class S3Uploader:
    def __init__(self, cfg, store):
        self._store = store
        self._device_id = cfg["device_id"]
        self._region = cfg["aws_region"]
        self._akid = cfg["aws_access_key_id"]
        self._secret = cfg["aws_secret_access_key"]
        self._host = "%s.s3.%s.amazonaws.com" % (cfg["s3_bucket"], self._region)
        self._pending = []                # paths, oldest first
        self._retry = {}                  # path -> (retry_at_ticks, backoff_ms)
        self._job = None
        self._chunk = bytearray(UPLOAD_CHUNK)
        self._mv = memoryview(self._chunk)
        self._sig_date = None
        self._sig_key = None
        self.uploaded = 0
        self.failed = 0

    # ------------------------------------------------------------ queue
    def enqueue(self, path):
        if path and path not in self._pending:
            self._pending.append(path)

    def pending_count(self):
        return len(self._pending)

    def _forget(self, path):
        if path in self._pending:
            self._pending.remove(path)
        if path in self._retry:
            del self._retry[path]

    def _next_ready(self):
        now = utime.ticks_ms()
        for path in self._pending:
            if path == self._store.active_path:
                continue                          # never touch the open file
            r = self._retry.get(path)
            if r is None or utime.ticks_diff(now, r[0]) >= 0:
                return path
        return None

    # ---------------------------------------------------------- signing
    def _signing_key(self, date):
        if date != self._sig_date:
            k = _hmac_sha256(("AWS4" + self._secret).encode(), date.encode())
            k = _hmac_sha256(k, self._region.encode())
            k = _hmac_sha256(k, S3_SERVICE.encode())
            self._sig_key = _hmac_sha256(k, b"aws4_request")
            self._sig_date = date
        return self._sig_key

    def _request_head(self, key, size):
        t = utime.localtime()
        date = "%04d%02d%02d" % (t[0], t[1], t[2])
        amz_date = "%sT%02d%02d%02dZ" % (date, t[3], t[4], t[5])
        uri = "/" + _uri_encode(key)
        canonical = "PUT\n%s\n\nhost:%s\nx-amz-content-sha256:%s\nx-amz-date:%s\n\n%s\n%s" % (
            uri, self._host, UNSIGNED_PAYLOAD, amz_date, SIGNED_HEADERS, UNSIGNED_PAYLOAD)
        scope = "%s/%s/%s/aws4_request" % (date, self._region, S3_SERVICE)
        to_sign = "AWS4-HMAC-SHA256\n%s\n%s\n%s" % (amz_date, scope, _hex(_sha256(canonical.encode())))
        signature = _hex(_hmac_sha256(self._signing_key(date), to_sign.encode()))
        auth = "AWS4-HMAC-SHA256 Credential=%s/%s, SignedHeaders=%s, Signature=%s" % (
            self._akid, scope, SIGNED_HEADERS, signature)
        return ("PUT %s HTTP/1.1\r\n"
                "Host: %s\r\n"
                "Content-Type: application/x-ndjson\r\n"
                "Content-Length: %d\r\n"
                "x-amz-content-sha256: %s\r\n"
                "x-amz-date: %s\r\n"
                "Authorization: %s\r\n"
                "Connection: close\r\n\r\n") % (
            uri, self._host, size, UNSIGNED_PAYLOAD, amz_date, auth)

    # ------------------------------------------------------------- job
    def _start(self, path):
        """Open the connection and send the request head (bounded blocking)."""
        if path == self._store.active_path:
            return
        try:
            size = file_size(path)
        except OSError:
            self._forget(path)                    # file vanished (e.g. purged)
            return
        if size == 0:
            self._store.delete(path)
            self._forget(path)
            log(TAG_S3, "removed empty %s" % path)
            return

        folder, name = split_path(path)
        job = _Job(path, "%s/%s/%s" % (self._device_id, folder, name))
        job.size = size
        job.remaining = size
        self._job = job                           # set early so failures are tracked

        if not timesync.clock_valid():
            raise OSError("clock not synchronised")
        if ussl is None:
            raise OSError("ussl not available")

        addr = usocket.getaddrinfo(self._host, S3_PORT)[0][-1]
        raw = usocket.socket(usocket.AF_INET, usocket.SOCK_STREAM)
        job.raw = raw
        raw.settimeout(S3_IO_TIMEOUT_S)
        raw.connect(addr)
        job.sock = ussl.wrap_socket(raw, server_hostname=self._host)
        self._write_all(job.sock, self._request_head(job.key, size).encode())
        job.file = open(path, "rb")

    @staticmethod
    def _write_all(sock, data):
        mv = memoryview(data)
        sent = 0
        total = len(data)
        while sent < total:
            n = sock.write(mv[sent:])
            if n is None:
                n = 0
            if n <= 0:
                raise OSError("socket write returned %s" % n)
            sent += n

    def _step(self):
        """Advance the active upload by one small step."""
        job = self._job
        if job.phase == JOB_SENDING:
            n = job.file.readinto(self._chunk)
            if n:
                self._write_all(job.sock, self._mv[:n])
                job.remaining -= n
            if not n or job.remaining <= 0:
                job.file.close()
                job.file = None
                if job.remaining != 0:
                    raise OSError("file size changed during upload")
                job.phase = JOB_RESPONSE
                job.deadline = utime.ticks_add(utime.ticks_ms(), S3_RESPONSE_TIMEOUT_MS)
                job.raw.settimeout(S3_POLL_TIMEOUT_S)
            return

        # JOB_RESPONSE: poll briefly for the status line.
        data = None
        try:
            data = job.sock.read(S3_MAX_RESP)
        except OSError:
            pass                                  # timeout: nothing yet
        if data:
            job.resp += data
        if b"\r\n" in job.resp or data == b"":
            self._finish(self._status_code(job.resp))
        elif utime.ticks_diff(utime.ticks_ms(), job.deadline) >= 0:
            raise OSError("response timeout")

    @staticmethod
    def _status_code(resp):
        try:
            line = resp.split(b"\r\n", 1)[0]
            return int(line.split(b" ")[1])
        except (IndexError, ValueError):
            return 0

    def _close_job(self, job):
        for obj in (job.file, job.sock, job.raw):
            if obj is not None:
                try:
                    obj.close()
                except Exception:
                    pass

    def _finish(self, status, err=None):
        job = self._job
        self._job = None
        if job is None:
            return False
        self._close_job(job)
        if status in S3_OK_STATUS:
            self.uploaded += 1
            self._forget(job.path)
            self._store.delete(job.path)          # only after 200/204
            log(TAG_S3, "uploaded %s (%d B, HTTP %d) - local copy deleted"
                % (job.key, job.size, status))
            return True
        self.failed += 1
        prev = self._retry.get(job.path)
        backoff = S3_RETRY_MIN_MS if prev is None else min(prev[1] * 2, S3_RETRY_MAX_MS)
        self._retry[job.path] = (utime.ticks_add(utime.ticks_ms(), backoff), backoff)
        self.enqueue(job.path)
        reason = err if err is not None else "HTTP %d" % status
        log(TAG_S3, "upload failed %s: %s - kept, retry in %d s"
            % (job.key, reason, backoff // 1000))
        return False

    # -------------------------------------------------------- public API
    def service(self):
        """Call once per main-loop tick. Never raises."""
        try:
            if self._job is None:
                path = self._next_ready()
                if path is not None:
                    self._start(path)
            else:
                self._step()
        except Exception as e:
            self._finish(0, e)

    def upload_now(self, path, feed=None):
        """Blocking upload used at boot. Returns True on success.
        On failure the file stays queued for retry from the main loop."""
        self.enqueue(path)
        self._retry.pop(path, None)
        try:
            self._start(path)
        except Exception as e:
            return self._finish(0, e)
        if self._job is None:                     # empty / missing file handled
            return path not in self._pending
        while self._job is not None:
            if feed:
                feed()
            try:
                self._step()
            except Exception as e:
                return self._finish(0, e)
            utime.sleep_ms(S3_STEP_SLEEP_MS)
        return path not in self._pending

    def busy(self):
        return self._job is not None

    def stats(self):
        return "pending=%d uploaded=%d failed=%d" % (len(self._pending), self.uploaded, self.failed)
