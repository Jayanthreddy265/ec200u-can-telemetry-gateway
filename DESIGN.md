# Design Note: EC200U CAN Telemetry Gateway

## Block diagram

```
                        EC200U (QuecPython, single cooperative loop, 20 ms)
 +--------+  UART2   +-------------+   frames    +-----------+  fields  +----------+
 | STM32  |--------->| protocol.py |------------>| decoder.py|--------->| state.py |
 | (CAN)  | 115200   | ring buffer |(buf,offset) | ID table  |          | STATE{}  |
 +--------+  8N1     | AA AA sync  |             | BE, scale |          | defaults |
                     +-------------+             +-----------+          +----+-----+
 +--------+          +-------------+                                         | snapshot
 | GNSS   |--------->|  gnss.py    |-------------- position/time ------+     | (1 s / 5 s)
 | engine | quecgnss | GGA / RMC   |                                   v     v
 +--------+          +-------------+   +-------------+          +---------------+
                                       | timesync.py |--ts----->|   packet.py   |
                         NTP --------->| NTP + GNSS  |          | derived + CSV |
                                       +-------------+          | queue[100]    |
                                                                +-------+-------+
                                                                        | pop 1 / tick
                              +-----------------------------------------+------------+
                              v                                                      v
                     +------------------+  closed file  +------------+     +-----------------+
                     |   storage.py     |-------------->| cloud.py   |     |   cloud.py      |
                     | /usr/DATA/date/  |               | S3Uploader |     |   MqttLink      |
                     | JSONL, 300 s rot |<-- delete ----| SigV4 PUT  |     | TLS 8883, QoS0  |
                     +------------------+  on 200/204   +-----+------+     +--------+--------+
                                                              | HTTPS              | MQTT
                                                              v                    v
                                                          Amazon S3         AWS IoT Core
```

## Key decisions

**Cooperative single loop, no threads.** Each tick does a bounded amount of
work: at most 1024 UART bytes and 64 frames, one queue pop, and one 2 KB S3
chunk. Then it sleeps out the rest of the 20 ms. The umqtt auto-reconnect
thread is disabled (`reconn=False`) and reconnection runs from the loop with
exponential backoff (5 s → 120 s). Without threads there are no locks or races
on `STATE`.

**Zero-copy framing.** A pre-allocated 2 KB `bytearray` is indexed with
head/tail pointers. Frames are never sliced. The decoder reads fields in place
with `ustruct.unpack_from(buf, offset)`. The few leftover bytes are moved to the
front only when the buffer is half used. A frame is accepted only when the
*next* frame's `AA AA` header has also arrived. On a mismatch the parser slides
one byte and rescans, which handles noise, partial frames and misalignment. The
cost is one frame of latency at the end of a burst, which does not matter for a
continuous stream.

**Table-driven decoder.** Every CAN ID maps to a tuple of
`(name, offset, format, scale, offset)`. Big-endian, signed int16 and int32
handling is done by `ustruct` (`>h`, `>i`), not by hand. State defaults are
built from the same table, so a snapshot can never be missing a field.
Unknown IDs return early. Scales are named `TODO(spec)` constants.

**CSV inside JSON.** The record is built once per snapshot as a fixed-order
CSV string, with `ts` as the first column. The cloud packet wraps only the CSV,
which keeps it short (~370 B). The file packet adds `device_id` and `epoch`.
Queued records are immutable `(ts, csv)` tuples, so the 100-slot ring buffer
holds about 40 KB at most.

**Durability before delivery.** Each popped record is written to flash and
then published. MQTT uses QoS 0, so a publish never blocks waiting for a
PUBACK. If MQTT is down, records are still logged and reach S3 later. The cloud
can use the live MQTT stream for monitoring and treat S3 as the complete record.

**Flash wear and file safety.** Files are append-only, with one line per
record and a flush after each line, as the spec requires. Files are never
rewritten in place. A small `.next_idx` marker is written once per file open
(every 5 minutes). It keeps file numbering monotonic after uploaded files are
deleted, so a reboot cannot reuse `_1.json` and overwrite an S3 object. After a
power loss, the only possible damage is a torn final line. The file is uploaded
at the next boot, and consumers must skip lines that do not parse. If free
flash falls below 256 KB, the oldest unsent files are purged so logging can
continue.

**S3 without an SDK.** The uploader sends a raw HTTPS PUT signed with AWS
SigV4 and `UNSIGNED-PAYLOAD`. This means the file is read once and streamed in
2 KB chunks, one per tick, instead of being loaded into RAM. The local file is
deleted only on HTTP 200/204. A failed upload is retried per file with backoff
(30 s → 10 min). The active file is excluded both when files are listed and
when an upload starts. Only the TCP/TLS connect blocks, for at most 15 s.

**Time.** NTP runs at boot with 3 retries and is retried every 10 minutes
while MQTT is up. When it fails, the RTC is set from GNSS RMC date/time. S3
uploads wait until the clock is valid, because SigV4 rejects more than 15
minutes of skew. Files written before the sync stay queued; they are not lost.
Coordinates are converted with integer maths into 6-decimal strings, because
QuecPython floats are single precision.

**Unattended operation.** An optional hardware watchdog (120 s) is fed every
tick and between blocking boot steps. Every loop stage is wrapped so that an
exception is logged (throttled) and the loop continues. A missing config stops
the firmware with a clear message. Any other boot failure restarts the module.

## Known limitations / TODO

* CAN byte layouts, scales and offsets are placeholders (`TODO(spec)` in
  `decoder.py`), and so is the definition of `system_power_w`.
* TLS connects (MQTT reconnect, S3 start) block the loop for up to ~15 s. The
  UART driver buffer may overflow during that time. The framer resyncs
  automatically, but frames received in that window can be lost.
* The device certificate is used for MQTT. Server CA pinning depends on whether
  the firmware's `ssl_params` supports it.
* If folder names come from an unsynced clock (e.g. `01-01-1980`), those files
  are uploaded only after the clock is set. Files keep their original folder name.
