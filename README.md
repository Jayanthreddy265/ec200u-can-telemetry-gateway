# EC200U CAN Telemetry Gateway (QuecPython)

Firmware for a Quectel **EC200U** LTE module. It receives framed CAN data from an
STM32 over UART2, decodes it into named signals and combines it with GNSS
position. It publishes live records to **AWS IoT Core** over MQTT/TLS, logs every
record locally as JSON lines, and uploads closed log files to **Amazon S3**.
It is built to run unattended and recover from network loss, power cycles and
corrupt input.

## Files

| File | Purpose |
|---|---|
| `main.py` | Boot sequence and the cooperative 20 ms main loop only |
| `protocol.py` | UART2 reception, 16-byte frame sync (`AA AA`), resync |
| `decoder.py` | CAN ID → named, scaled signals (table driven) |
| `state.py` | The single state dictionary with safe defaults |
| `gnss.py` | `quecgnss` init, NMEA GGA/RMC parsing, decimal degrees |
| `timesync.py` | NTP sync (3 retries), GNSS time fallback, Unix time |
| `packet.py` | Record building, derived values, CSV/JSON, bounded queue |
| `storage.py` | JSON-line logging under `/usr/DATA`, rotation, leftovers |
| `cloud.py` | AWS IoT MQTT (TLS 8883) and S3 SigV4 upload |
| `config.py` | Loads and validates `/usr/config.json` |
| `util.py` | Tagged logging, log throttling, watchdog |
| `config.example.json` | Configuration template (placeholders only) |
| `DESIGN.md` | Block diagram and design decisions |

## Requirements

* Quectel EC200U running QuecPython firmware. The firmware must include
  `umqtt`, `quecgnss`, `ntptime`, `checkNet`, `ussl`, `modem` and `ql_fs`.
* A data-enabled SIM.
* STM32 connected to the EC200U **UART2** at 115200 8N1 (TX↔RX, common GND).
* GNSS antenna on the module's GNSS port.
* QPYcom (Quectel's QuecPython IDE/flash tool) on a PC with the module's USB drivers.

## AWS setup

1. **IoT Core:** create a Thing and download its device certificate and
   private key. Attach a policy that allows `iot:Connect` for the client ID
   (= `device_id`) and `iot:Publish` on `telemetry/<IMEI>/telemetry`. Note the
   ATS endpoint (`xxxx-ats.iot.<region>.amazonaws.com`).
2. **S3:** create a bucket. Create an IAM user whose only permission is
   `s3:PutObject` on `arn:aws:s3:::<bucket>/<device_id>/*`, and generate an
   access key for it.

## Configuration

1. Copy `config.example.json` to `config.json` and fill in real values:

   | Key | Meaning |
   |---|---|
   | `device_id` | MQTT client ID, S3 prefix, and `device_id` in file records |
   | `mqtt_endpoint` / `mqtt_port` | AWS IoT ATS endpoint, `8883` |
   | `certificate` / `private_key` | Path to a PEM file on the module, or the PEM text itself |
   | `s3_bucket` / `aws_region` | Upload target |
   | `aws_access_key_id` / `aws_secret_access_key` | IAM credentials for S3 PUT |
   | `ntp_host` | Optional, default `pool.ntp.org` |
   | `topic_prefix` | Optional, default `telemetry` → topic `telemetry/<IMEI>/telemetry` |
   | `watchdog_s` | Optional hardware watchdog period, default 120; `0` disables it |

2. `config.json` is in `.gitignore`. **Never commit it, or the certificates.**
3. If any required key is missing or still holds a `YOUR_...` placeholder, the
   firmware stops at boot with `[CFG] FATAL: ...`. Secrets are never printed.

## Flashing and deploying

1. Flash the QuecPython firmware for EC200U with QPYcom (*Download* tab →
   select the firmware `.pac`, then *Download FW*).
2. In QPYcom's *File* tab, upload to `/usr`:
   * all `.py` files from this repository
   * `config.json`
   * the certificates, e.g. `/usr/certs/device.pem.crt` and `/usr/certs/private.pem.key`.
     They must match the paths in `config.json`.
3. Reset the module. QuecPython runs `/usr/main.py` automatically at power-up.

Optionally compile the modules to `.mpy` with `mpy-cross` (the version that
matches the firmware) for faster boot and lower RAM use. Keep `main.py` as source.

## Running and monitoring

Open the REPL/debug port in QPYcom to see tagged log lines:

```
[BOOT] EC200U CAN telemetry gateway v1.0.0 starting
[CFG] loaded: device_id=gw-001 region=eu-west-1 endpoint=a1b2c3*** port=8883 bucket=my-tel***
[UART] UART2 open 115200 8N1
[GNSS] init ok (state=2)
[NET] network ready (stage=3 state=1)
[AWS] connected (attempt 1), topic telemetry/86xxxxxxxxxxxxx/telemetry
[NTP] synced via pool.ntp.org: 2026-12-04 10:15:02 UTC (attempt 1)
[S3] 2 earlier-session leftover file(s)
[S3] uploaded gw-001/03-12-2026/03-12-2026_7.json (98211 B, HTTP 200) - local copy deleted
[FILE] opened /usr/DATA/04-12-2026/04-12-2026_1.json
[BOOT] entering main loop (20 ms period)
[SYS] uart[ok=6012 bad=0 discarded=3B ...] frames=6012 q=0 drop=0 mqtt=up pub=60 ...
```

Nothing is printed per frame. A statistics line is printed every 60 s.

## Data formats

**MQTT (cloud packet)**, topic `<topic_prefix>/<IMEI>/telemetry`:
```json
{"v": 1, "d": "<csv>"}
```
**Keepalive** (after 10 s without a publish): `{"ping": <unix_ts>}`

**Local file / S3** (`/usr/DATA/DD-MM-YYYY/DD-MM-YYYY_n.json`, one record per line):
```json
{"device_id": "gw-001", "epoch": 1764843302, "v": 1, "d": "<csv>"}
```
S3 key: `<device_id>/<DD-MM-YYYY>/<DD-MM-YYYY>_n.json`

**CSV column order** (fixed; defined in `packet.COLUMNS` and available as
`packet.CSV_HEADER`). It is 108 columns:

1. `ts` (Unix seconds)
2. GNSS: `gnss_utc, gnss_date, gnss_lat, gnss_lon, gnss_fix, gnss_sats, gnss_alt_m, gnss_speed_kmh, gnss_course_deg`
3. Vehicle status, odometry, motion, encoders, load
4. Main battery, plus `batt_fault_0` … `batt_fault_7` as integers
5. Barometer and RC input
6. 12 columns for each motor controller, in the order `fl, fr, rl, rr`
7. Derived: `left_max_temp_c, right_max_temp_c, motor_batt_voltage_avg_v, motor_batt_current_total_a, system_power_w`

New columns may only be **appended**, and `SCHEMA_VERSION` must be bumped.

## Before production: fill in the CAN spec

The CAN signal spec sheet was not provided with the assignment, so the byte
layouts, scales and offsets in `decoder.py` are **placeholders**. Each is a
named constant marked `TODO(spec)`, ready to be filled in from the spec sheet.
Decoding, signed/endian handling and the rest of the pipeline do not change;
only those constants need updating. Also confirm:

* the 0xF2–0xFB ID → message mapping
* the 0xD0–0xDB motor grouping (currently FL = D0–D2, FR = D3–D5, RL = D6–D8, RR = D9–DB)
* the definition of `system_power_w` in `packet.py`

## Troubleshooting

| Symptom | Check |
|---|---|
| `[CFG] FATAL` | `/usr/config.json` exists, is valid JSON, and has every required key |
| `[AWS] connect attempt ... failed` | Endpoint, certificate/key paths, IoT policy, SIM data |
| `[S3] upload failed ... HTTP 403` | IAM permissions, keys, region, **clock** (NTP/GNSS) |
| `[S3] ... clock not synchronised` | NTP is blocked and there is no GNSS fix yet. Files are kept and retried |
| `uart[... discarded=...]` grows | Baud rate, wiring, or the STM32 frame format |
