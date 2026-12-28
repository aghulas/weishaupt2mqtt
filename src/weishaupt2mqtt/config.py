"""Runtime configuration for weishaupt2mqtt (env vars, JSON file, or HA add-on options.json)."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .guard import MAX_PER_HOUR, hourly_limit

def _find_default_metadata() -> Path:
    candidates = [
        Path("/etc/weishaupt/metadata.json"),
        Path(__file__).resolve().parents[2] / "data" / "metadata.json",
        Path(__file__).resolve().parent / "metadata.json",
    ]
    for c in candidates:
        if c.is_file():
            return c
    return candidates[0]


DEFAULT_METADATA_PATH = _find_default_metadata()


def _fetch_supervisor_mqtt() -> dict[str, Any]:
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        return {}
    try:
        import urllib.request
        req = urllib.request.Request(
            "http://supervisor/services/mqtt",
            headers={"Authorization": f"Bearer {token}"},
        )
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if data.get("result") == "ok":
                return data.get("data", {})
    except Exception:
        pass
    return {}


def _pairs(value: Any) -> dict[str, str]:
    """`fs1=em1,fs2=em2` (or a JSON object) -> {"fs1": "em1", "fs2": "em2"}; anything else of a pair is dropped."""
    if isinstance(value, dict):
        items = [(str(key), str(other)) for key, other in value.items()]
    else:
        items = [
            (k.strip(), v.strip())
            for pair in str(value or "").split(",")
            if "=" in pair
            for k, v in [pair.split("=", 1)]
        ]
    return {key: other for key, other in items if key and other}


def _bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


@dataclass
class Config:
    """Bridge configuration."""

    # ebusd connection
    ebusd_host: str = "127.0.0.1"
    ebusd_port: int = 8888
    ebusd_timeout: float = 10.0

    # MQTT broker
    mqtt_host: str = "127.0.0.1"
    mqtt_port: int = 1883
    mqtt_username: str | None = None
    mqtt_password: str | None = None
    # Largest message the bridge publishes, in bytes. A broker closes the connection of a client that sends a packet
    # over its own limit (Mosquitto: max_packet_size, about 2 MB by default from 2.1), and the bridge would reconnect
    # and send it again: a message over this size is not published. 1 900 000 leaves room under Mosquitto's 2 MB for
    # the topic and headers; lower it for a broker that takes less (EMQX: 1 MB by default). `bridge/metadata` is cut
    # into parts of 256 KiB at most (a quarter of this when that is less).
    mqtt_max_payload: int = 1_900_000
    base_topic: str = "weishaupt"

    # Definitions metadata
    metadata_path: Path = DEFAULT_METADATA_PATH

    # Polling intervals (seconds). Passive: what ebusd heard. Cyclic: live values ebusd asks for. Program: the
    # settings and counters (on_demand, some 600 reads from the devices), and the weekly programs. Faults: the
    # fault memory. Programs and fault memory are asked of the devices again only past their cache age.
    poll_passive_interval: float = 15.0
    poll_cyclic_interval: float = 60.0
    poll_program_interval: float = 3600.0
    poll_faults_interval: float = 3600.0
    program_cache_age: int = 86400
    faults_cache_age: int = 86400

    # Writes & safety
    writes_enabled: bool = False
    installer_writes_enabled: bool = False
    # Settings of a boiler automat (`boiler_writes`), on top of the two switches above. A running bridge can turn them off
    # (`bridge/config/set`), never on: only this option does.
    boiler_writes_enabled: bool = False
    # What a write under way or a block leaves for the next start. In a folder that outlives the container.
    boiler_state_file: Path = Path("/data/boiler_write.json")
    allow_stock_ebusd: bool = False
    max_writes_per_hour: int = MAX_PER_HOUR

    # Clock broadcast
    clock_sync_enabled: bool = False
    clock_sync_interval: float = 1800.0

    # Regulation descriptor: which heating module drives the circuit of a room unit, by ebusd circuit
    # ({"fs2": "em2"}). A fact of the installation, so it is not assumed: empty, each device is described on its own.
    # It changes the descriptor only (what a heating circuit follows), neither reads nor writes.
    room_unit_modules: dict[str, str] = field(default_factory=dict)

    # Experimental reads: the hypotheses of the definitions (4.0.0 and later, ebusd level NOT_YET_CONFIRMED) are
    # read with the settings, published marked experimental, never written, and added to the installation report.
    # Only an ebusd granted that level lists them (the add-on's option `experimental_reads` grants it).
    experimental_reads: bool = False
    # Version of the add-on that runs the bridge, for the installation report (set by the add-on); empty elsewhere
    addon_version: str = ""
    # Which of the add-on's bundled definitions sets the bridge and ebusd run: `stable`, or `preview` (the add-on's
    # option definitions_preview: a pre-release, its version ending in -rc.N); empty outside the add-on
    definitions_set: str = ""

    def poll_passes(self, interval: float) -> int:
        """Number of passive polling ticks between runs of a task with period `interval`."""
        return max(1, int(interval / max(1.0, self.poll_passive_interval)))

    def max_age_for(self, reading_class: str | None) -> int | None:
        """Cache max_age in seconds sent to ebusd (`read -m`) for a reading class."""
        if reading_class == "passive":
            return 3600
        if reading_class == "cyclic":
            return int(self.poll_cyclic_interval)
        if reading_class == "on_demand":
            return int(self.poll_program_interval)
        return None

    @classmethod
    def from_sources(cls, options_path: Path | None = None) -> "Config":
        """Load from an optional JSON file (e.g. /data/options.json), overridden by env vars."""
        raw: dict[str, Any] = {}
        if options_path is not None and options_path.is_file():
            raw = json.loads(options_path.read_text(encoding="utf-8"))

        def get(key: str, env: str, default: Any) -> Any:
            if env in os.environ and os.environ[env] != "":
                return os.environ[env]
            return raw.get(key, default)

        metadata_val = get("metadata_path", "WEISHAUPT_METADATA_PATH", str(DEFAULT_METADATA_PATH))
        base_topic = str(get("base_topic", "WEISHAUPT_BASE_TOPIC", "weishaupt")).strip("/") or "weishaupt"

        user_val = get("mqtt_username", "MQTT_USERNAME", None) or None
        pass_val = get("mqtt_password", "MQTT_PASSWORD", None) or None
        host_val = str(get("mqtt_host", "MQTT_HOST", "127.0.0.1"))
        port_val = int(get("mqtt_port", "MQTT_PORT", 1883))

        # Auto-discover credentials from Home Assistant Supervisor MQTT service if not explicitly configured
        if not user_val:
            svc_mqtt = _fetch_supervisor_mqtt()
            if svc_mqtt.get("username"):
                user_val = svc_mqtt.get("username")
                pass_val = svc_mqtt.get("password")
                if host_val in ("127.0.0.1", "localhost", "core-mosquitto") and svc_mqtt.get("host"):
                    host_val = str(svc_mqtt.get("host"))
                svc_port = svc_mqtt.get("port")
                if port_val == 1883 and svc_port is not None:
                    port_val = int(svc_port)

        def max_payload(val: int) -> int:
            if val < 16 * 1024:
                raise ValueError(f"mqtt_max_payload must be at least 16384 bytes, got {val}")
            return val

        def positive_float(key: str, env: str, default: float) -> float:
            val = float(get(key, env, default))
            if val <= 0:
                raise ValueError(f"{key} must be > 0, got {val}")
            return val

        return cls(
            ebusd_host=str(get("ebusd_host", "EBUSD_HOST", "127.0.0.1")),
            ebusd_port=int(get("ebusd_port", "EBUSD_PORT", 8888)),
            ebusd_timeout=positive_float("ebusd_timeout", "EBUSD_TIMEOUT", 10.0),
            mqtt_host=host_val,
            mqtt_port=port_val,
            mqtt_username=user_val,
            mqtt_password=pass_val,
            mqtt_max_payload=max_payload(int(get("mqtt_max_payload", "MQTT_MAX_PAYLOAD", 1_900_000))),
            base_topic=base_topic,
            metadata_path=Path(metadata_val),
            poll_passive_interval=positive_float("poll_passive_interval", "POLL_PASSIVE_INTERVAL", 15.0),
            poll_cyclic_interval=positive_float("poll_cyclic_interval", "POLL_CYCLIC_INTERVAL", 60.0),
            poll_program_interval=positive_float("poll_program_interval", "POLL_PROGRAM_INTERVAL", 3600.0),
            poll_faults_interval=positive_float("poll_faults_interval", "POLL_FAULTS_INTERVAL", 3600.0),
            writes_enabled=_bool(get("writes_enabled", "WRITES_ENABLED", False)),
            installer_writes_enabled=_bool(get("installer_writes_enabled", "INSTALLER_WRITES_ENABLED", False)),
            boiler_writes_enabled=_bool(get("boiler_writes_enabled", "BOILER_WRITES_ENABLED", False)),
            boiler_state_file=Path(str(get("boiler_state_file", "BOILER_STATE_FILE", "/data/boiler_write.json"))),
            allow_stock_ebusd=_bool(get("allow_stock_ebusd", "ALLOW_STOCK_EBUSD", False)),
            max_writes_per_hour=hourly_limit(int(get("max_writes_per_hour", "MAX_WRITES_PER_HOUR", MAX_PER_HOUR))),
            clock_sync_enabled=_bool(get("clock_sync_enabled", "CLOCK_SYNC_ENABLED", False)),
            clock_sync_interval=positive_float("clock_sync_interval", "CLOCK_SYNC_INTERVAL", 1800.0),
            room_unit_modules=_pairs(get("room_unit_modules", "ROOM_UNIT_MODULES", "")),
            experimental_reads=_bool(get("experimental_reads", "EXPERIMENTAL_READS", False)),
            addon_version=str(get("addon_version", "WEISHAUPT_ADDON_VERSION", "") or ""),
            definitions_set=str(get("definitions_set", "WEISHAUPT_DEFINITIONS_SET", "") or ""),
        )
