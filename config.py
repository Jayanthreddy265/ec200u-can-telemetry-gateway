"""
config.py - loads /usr/config.json at boot.

All secrets (endpoint, certificate, private key, AWS access keys) live in
config.json on the module filesystem, never in source. The file is listed in
.gitignore; only config.example.json (placeholders) is committed.

`certificate` and `private_key` may be either:
  * a path to a PEM file on the module, e.g. "/usr/certs/device.pem.crt"
  * the PEM text itself (starting with "-----BEGIN")

load() raises ConfigError with a clear message if anything required is missing.
Secret values are never printed.
"""

import ujson

from util import log, TAG_CFG

CONFIG_PATH = "/usr/config.json"

REQUIRED_KEYS = (
    "device_id",
    "mqtt_endpoint",
    "mqtt_port",
    "certificate",
    "private_key",
    "s3_bucket",
    "aws_region",
    "aws_access_key_id",
    "aws_secret_access_key",
)

# Values that must never be printed.
SECRET_KEYS = ("certificate", "private_key", "aws_access_key_id", "aws_secret_access_key")

OPTIONAL_DEFAULTS = {
    "ntp_host": "pool.ntp.org",
    "topic_prefix": "telemetry",
    "watchdog_s": 120,          # 0 disables the hardware watchdog
}

PLACEHOLDER_PREFIX = "YOUR_"    # values in config.example.json start with this
PEM_PREFIX = "-----BEGIN"

# Keys derived at load time (loaded PEM text). Leading underscore = internal.
KEY_CERT_PEM = "_cert_pem"
KEY_KEY_PEM = "_key_pem"


class ConfigError(Exception):
    pass


def _read_text(path):
    with open(path, "r") as f:
        return f.read()


def _load_pem(value, name):
    """Return PEM text from an inline value or a file path."""
    if value.startswith(PEM_PREFIX):
        return value
    try:
        pem = _read_text(value)
    except OSError:
        raise ConfigError("'%s' file not found: %s" % (name, value))
    if PEM_PREFIX not in pem:
        raise ConfigError("'%s' file is not PEM: %s" % (name, value))
    return pem


def _mask(value):
    """Show only enough of a non-secret value to recognise it."""
    s = str(value)
    if len(s) <= 6:
        return "***"
    return s[:6] + "***"


def load(path=CONFIG_PATH):
    try:
        cfg = ujson.loads(_read_text(path))
    except OSError:
        raise ConfigError("%s not found - copy config.example.json to %s and fill it in"
                          % (path, path))
    except ValueError:
        raise ConfigError("%s is not valid JSON" % path)

    if not isinstance(cfg, dict):
        raise ConfigError("%s must contain a JSON object" % path)

    missing = [k for k in REQUIRED_KEYS if cfg.get(k) in (None, "")]
    if missing:
        raise ConfigError("missing required key(s): %s" % ", ".join(missing))

    # Refuse to run with untouched placeholder values from config.example.json.
    for k in REQUIRED_KEYS:
        v = cfg[k]
        if isinstance(v, str) and v.startswith(PLACEHOLDER_PREFIX):
            raise ConfigError("key '%s' still has a placeholder value" % k)

    try:
        cfg["mqtt_port"] = int(cfg["mqtt_port"])
    except (TypeError, ValueError):
        raise ConfigError("mqtt_port must be an integer")

    for k, v in OPTIONAL_DEFAULTS.items():
        if k not in cfg:
            cfg[k] = v

    cfg[KEY_CERT_PEM] = _load_pem(cfg["certificate"], "certificate")
    cfg[KEY_KEY_PEM] = _load_pem(cfg["private_key"], "private_key")

    # Only non-secret, masked values are printed.
    log(TAG_CFG, "loaded: device_id=%s region=%s endpoint=%s port=%d bucket=%s"
        % (cfg["device_id"], cfg["aws_region"], _mask(cfg["mqtt_endpoint"]),
           cfg["mqtt_port"], _mask(cfg["s3_bucket"])))
    return cfg
