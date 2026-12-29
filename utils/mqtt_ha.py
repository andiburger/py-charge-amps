"""Home Assistant MQTT Auto-Discovery bridge for Charge Amps EAPI v5.

Publishes all Charge Amps station and connector sensors, binary sensors,
lights (downlight & LED ring with 3-step dimmer), switches (connector enable,
RFID lock, cable lock), selects (mode, LED ring dimmer level), numbers
(station/connector max current), and buttons (remote start/stop, schedule
override, reboot) using Home Assistant MQTT Discovery.
"""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import inspect
import json
import os
import re
import secrets
import ssl
import sys
import threading
import time
from typing import Any, Callable

from aiohttp import ClientResponseError

from chargeampsdata import (
    ChargePointConnectorSettings,
    ChargePointSchedule,
    ChargePointSettings,
    StartAuth,
)
from utils.i18n import DEFAULT_LANGUAGE, normalize_language, translate_connector_status
from utils.logging_setup import get_logger
from utils.utils import get_app_timezone, resolve_price_for_date, to_local_naive

log = get_logger("mqtt_ha")

_UNUSED_RFID_SLOT = "00000000000000"
SESSIONS_REFRESH_INTERVAL_S = 300.0
DIMMER_VALUES = ("Off", "Low", "Medium", "High")
DIMMER_TO_BRIGHTNESS = {"Off": 0, "Low": 1, "Medium": 2, "High": 3}
BRIGHTNESS_TO_DIMMER = {0: "Off", 1: "Low", 2: "Medium", 3: "High"}
CONNECTOR_MODES = ("Off", "On", "Schedule")
CONNECTED_STATES = frozenset({
    "connected",
    "preparing",
    "charging",
    "suspendedev",
    "suspendedevse",
    "finishing",
})

_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_-]+")
_HEX_RE = re.compile(r"^[0-9A-F]+$")
_CMD_STATION_RE = re.compile(
    r"^/([^/]+)/set/(downlight|dimmer|led_ring/state|led_ring/brightness|max_current|reboot|remote_start_rfid)$"
)
_CMD_CONNECTOR_RE = re.compile(
    r"^/([^/]+)/set/connector/(\d+)/(mode|enabled|rfid_lock|cable_lock|max_current|remote_start|remote_stop|schedule_override)$"
)
_CMD_SCHEDULE_RE = re.compile(r"^/([^/]+)/set/schedule/(\d+)$")


def _sanitize_id(raw: Any) -> str:
    cleaned = _SAFE_ID_RE.sub("_", str(raw or "").strip()).strip("_")
    return cleaned.lower() or "device"


def _normalize_dimmer(raw: Any) -> str:
    val = str(raw or "").strip().lower()
    for opt in DIMMER_VALUES:
        if opt.lower() == val:
            return opt
    return "Off"


def _normalize_mode(raw: Any) -> str:
    val = str(raw or "").strip().lower()
    if val in ("schedule", "scheduled"):
        return "Schedule"
    if val in ("on", "true", "1"):
        return "On"
    return "Off"


def _parse_bool_payload(payload: str) -> bool | None:
    norm = str(payload or "").strip().upper()
    if norm in ("ON", "TRUE", "1", "YES"):
        return True
    if norm in ("OFF", "FALSE", "0", "NO"):
        return False
    return None


def _iso_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc).isoformat(timespec="seconds")
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _format_rfid_label(raw_rfid: str | None, aliases: dict[str, str] | None = None) -> str | None:
    cleaned = str(raw_rfid or "").strip()
    if not cleaned or cleaned in ("-", _UNUSED_RFID_SLOT):
        return None
    upper = cleaned.upper()
    if aliases:
        alias = aliases.get(upper)
        if alias:
            return str(alias).strip()
    return upper


def _build_start_auth(rfid_raw: str | None, external_transaction_id: str) -> StartAuth:
    """Build Swagger v5 `StartAuth` payload with correct format and byte/digit length."""
    cleaned = str(rfid_raw or "").strip()
    if not cleaned or cleaned.lower() in ("-", "none") or cleaned == _UNUSED_RFID_SLOT:
        return StartAuth(
            rfid_length=0,
            rfid_format="Hex",
            rfid="",
            external_transaction_id=external_transaction_id,
        )
    upper = cleaned.upper()
    if _HEX_RE.fullmatch(upper) and len(upper) % 2 == 0:
        rfid_format = "Hex"
        rfid_length = len(upper) // 2
    elif upper.isdigit():
        rfid_format = "Dec"
        rfid_length = len(upper)
    else:
        rfid_format = "Hex"
        rfid_length = max(1, len(upper) // 2)
    return StartAuth(
        rfid_length=rfid_length,
        rfid_format=rfid_format,
        rfid=upper,
        external_transaction_id=external_transaction_id,
    )


def _build_schedule_payload(sc: Any) -> dict[str, Any]:
    """Build retained JSON state dictionary for a single CAPI charge point schedule."""
    sc_id = int(getattr(sc, "id", 0) or 0)
    sc_name = str(getattr(sc, "name", "") or "").strip() or f"Schedule {sc_id}"
    return {
        "active": "ON" if bool(getattr(sc, "active", False)) else "OFF",
        "schedule_id": sc_id,
        "name": sc_name,
        "start_time": f"{int(getattr(sc, 'startHours', 0) or 0):02d}:{int(getattr(sc, 'startMinutes', 0) or 0):02d}",
        "end_time": f"{int(getattr(sc, 'endHours', 0) or 0):02d}:{int(getattr(sc, 'endMinutes', 0) or 0):02d}",
        "time_zone": str(getattr(sc, "timeZone", "") or ""),
        "days": [
            day
            for day in ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
            if bool(getattr(sc, day, False))
        ],
        "connectors": str(getattr(sc, "connectorIdList", "") or ""),
    }


def _session_start_ts(sess: Any) -> float:
    st = getattr(sess, "start_time", None)
    if st is None:
        return 0.0
    if st.tzinfo is None:
        st = st.replace(tzinfo=timezone.utc)
    return st.timestamp()


def _resolve_effective_rate(
    dt: datetime | None,
    price_kwh: float | None,
    price_history: list[dict] | None,
) -> float | None:
    if price_kwh is not None:
        return resolve_price_for_date(dt, float(price_kwh), price_history)
    if price_history:
        sentinel = -1.0
        resolved = resolve_price_for_date(dt, sentinel, price_history)
        return resolved if resolved >= 0 else None
    return None


def build_discovery_messages(
    cp: Any,
    cp_settings: Any | None = None,
    connector_settings_map: dict[int, Any] | None = None,
    base_topic: str = "chargeamps",
    discovery_prefix: str = "homeassistant",
    has_price: bool = True,
    rfid_entries: list[tuple[str, str]] | None = None,
    schedules: list[Any] | None = None,
) -> list[tuple[str, dict[str, Any]]]:
    """Build Home Assistant MQTT Discovery `(topic, payload)` pairs for a ChargePoint."""
    cp_id = str(getattr(cp, "id", ""))
    cp_slug = _sanitize_id(cp_id)
    node_id = f"chargeamps_{cp_slug}"
    clean_base = base_topic.strip("/") or "chargeamps"
    clean_prefix = discovery_prefix.strip("/") or "homeassistant"
    availability_topic = f"{clean_base}/bridge/status"
    station_state_topic = f"{clean_base}/{cp_slug}/state"
    c_settings_map = connector_settings_map or {}
    is_read_only = bool(getattr(cp, "owner_read_only", False))

    device_info: dict[str, Any] = {
        "identifiers": [f"chargeamps_{cp_id}"],
        "name": getattr(cp, "name", None) or cp_id,
        "manufacturer": "Charge Amps",
        "model": getattr(cp, "type", None) or "ChargePoint",
    }
    fw = getattr(cp, "firmware_version", None)
    hw = getattr(cp, "hardware_version", None)
    if fw:
        device_info["sw_version"] = str(fw)
    if hw:
        device_info["hw_version"] = str(hw)

    def _base_cfg(object_id: str, name: str, state_topic: str | None = None) -> dict[str, Any]:
        cfg: dict[str, Any] = {
            "name": name,
            "unique_id": f"chargeamps_{cp_slug}_{object_id}",
            "availability_topic": availability_topic,
            "payload_available": "online",
            "payload_not_available": "offline",
            "device": device_info,
        }
        if state_topic is not None:
            cfg["state_topic"] = state_topic
        return cfg

    msgs: list[tuple[str, dict[str, Any]]] = []

    def _add(component: str, object_id: str, payload: dict[str, Any]) -> None:
        topic = f"{clean_prefix}/{component}/{node_id}/{object_id}/config"
        msgs.append((topic, payload))

    # --- Station-level binary sensors & sensors ---
    p = _base_cfg("connectivity", "Connectivity", station_state_topic)
    p.update({
        "device_class": "connectivity",
        "value_template": "{{ value_json.online }}",
        "payload_on": "ON",
        "payload_off": "OFF",
    })
    _add("binary_sensor", "connectivity", p)

    p = _base_cfg("load_balanced", "Load Balanced", station_state_topic)
    p.update({
        "entity_category": "diagnostic",
        "value_template": "{{ value_json.is_loadbalanced }}",
        "payload_on": "ON",
        "payload_off": "OFF",
    })
    _add("binary_sensor", "load_balanced", p)

    p = _base_cfg("status", "Status", station_state_topic)
    p.update({
        "device_class": "enum",
        "options": ["Online", "Offline"],
        "value_template": "{{ value_json.status }}",
    })
    _add("sensor", "status", p)

    p = _base_cfg("total_power", "Total Power", station_state_topic)
    p.update({
        "unit_of_measurement": "kW",
        "device_class": "power",
        "state_class": "measurement",
        "suggested_display_precision": 2,
        "value_template": "{{ value_json.total_power_kw }}",
    })
    _add("sensor", "total_power", p)

    p = _base_cfg("installation_current", "Installation Current", station_state_topic)
    p.update({
        "unit_of_measurement": "A",
        "device_class": "current",
        "entity_category": "diagnostic",
        "value_template": "{{ value_json.installation_current }}",
    })
    _add("sensor", "installation_current", p)

    p = _base_cfg("schedules_count", "Active Schedules", station_state_topic)
    p.update({
        "state_class": "measurement",
        "entity_category": "diagnostic",
        "icon": "mdi:calendar-clock",
        "value_template": "{{ value_json.schedules_count }}",
    })
    _add("sensor", "schedules_count", p)

    p = _base_cfg("firmware_version", "Firmware Version", station_state_topic)
    p.update({
        "entity_category": "diagnostic",
        "icon": "mdi:chip",
        "value_template": "{{ value_json.firmware_version }}",
    })
    _add("sensor", "firmware_version", p)

    p = _base_cfg("ocpp_version", "OCPP Version", station_state_topic)
    p.update({
        "entity_category": "diagnostic",
        "icon": "mdi:protocol",
        "value_template": "{{ value_json.ocpp_version }}",
    })
    _add("sensor", "ocpp_version", p)

    p = _base_cfg("owner_read_only", "Owner Read Only", station_state_topic)
    p.update({
        "entity_category": "diagnostic",
        "value_template": "{{ value_json.owner_read_only }}",
        "payload_on": "ON",
        "payload_off": "OFF",
    })
    _add("binary_sensor", "owner_read_only", p)

    if has_price:
        p = _base_cfg("electricity_price", "Electricity Price", station_state_topic)
        p.update({
            "unit_of_measurement": "EUR/kWh",
            "state_class": "measurement",
            "suggested_display_precision": 4,
            "icon": "mdi:currency-eur",
            "value_template": "{{ value_json.price_eur_kwh }}",
        })
        _add("sensor", "electricity_price", p)

    # --- Station-level lights & controls (omitted when owner_read_only is True) ---
    if not is_read_only:
        p = _base_cfg("downlight", "Downlight", station_state_topic)
        p.update({
            "schema": "basic",
            "state_value_template": "{{ value_json.down_light }}",
            "command_topic": f"{clean_base}/{cp_slug}/set/downlight",
            "payload_on": "ON",
            "payload_off": "OFF",
            "icon": "mdi:wall-sconce-flat",
        })
        _add("light", "downlight", p)

        p = _base_cfg("led_ring", "LED Ring", station_state_topic)
        p.update({
            "schema": "basic",
            "state_value_template": "{{ value_json.led_ring_state }}",
            "command_topic": f"{clean_base}/{cp_slug}/set/led_ring/state",
            "brightness_state_topic": station_state_topic,
            "brightness_value_template": "{{ value_json.led_ring_brightness }}",
            "brightness_command_topic": f"{clean_base}/{cp_slug}/set/led_ring/brightness",
            "brightness_scale": 3,
            "on_command_type": "brightness",
            "payload_on": "ON",
            "payload_off": "OFF",
            "icon": "mdi:led-outline",
        })
        _add("light", "led_ring", p)

        p = _base_cfg("dimmer", "LED Ring Level", station_state_topic)
        p.update({
            "options": list(DIMMER_VALUES),
            "entity_category": "config",
            "value_template": "{{ value_json.dimmer }}",
            "command_topic": f"{clean_base}/{cp_slug}/set/dimmer",
            "icon": "mdi:brightness-6",
        })
        _add("select", "dimmer", p)

        cp_max_cur = getattr(cp_settings, "max_current", None) if cp_settings else None
        cp_inst_cur = getattr(cp_settings, "installation_current", None) if cp_settings else None
        if cp_settings is not None and (cp_max_cur is not None or cp_inst_cur is not None):
            p = _base_cfg("max_current", "Station Max Current", station_state_topic)
            p.update({
                "min": 6,
                "max": max(16, int(cp_inst_cur or 32)),
                "step": 1,
                "unit_of_measurement": "A",
                "device_class": "current",
                "entity_category": "config",
                "mode": "slider",
                "value_template": "{{ value_json.max_current }}",
                "command_topic": f"{clean_base}/{cp_slug}/set/max_current",
            })
            _add("number", "max_current", p)

        rfid_select_options = ["None"]
        seen_opts = {"none"}
        for _tag_u, label in rfid_entries or []:
            lbl = str(label or "").strip()
            if lbl and lbl.lower() not in seen_opts:
                rfid_select_options.append(lbl)
                seen_opts.add(lbl.lower())
        p = _base_cfg("remote_start_rfid", "Remote Start RFID", station_state_topic)
        p.update({
            "options": rfid_select_options,
            "entity_category": "config",
            "value_template": "{{ value_json.remote_start_rfid }}",
            "command_topic": f"{clean_base}/{cp_slug}/set/remote_start_rfid",
            "icon": "mdi:card-account-details-outline",
        })
        _add("select", "remote_start_rfid", p)

        p = _base_cfg("reboot", "Reboot")
        p.update({
            "device_class": "restart",
            "entity_category": "config",
            "command_topic": f"{clean_base}/{cp_slug}/set/reboot",
            "payload_press": "PRESS",
        })
        _add("button", "reboot", p)

    # --- Per-connector entities ---
    connectors = list(getattr(cp, "connectors", None) or [])
    for conn in connectors:
        cid = int(getattr(conn, "connector_id", 1) or 1)
        ctype = str(getattr(conn, "type", "Charger") or "Charger")
        is_schuko = ctype.lower() == "schuko"
        c_state_topic = f"{clean_base}/{cp_slug}/connector/{cid}/state"
        c_prefix = f"c{cid}"
        c_label = f"Connector {cid}"
        c_settings = c_settings_map.get(cid)

        p = _base_cfg(f"{c_prefix}_status", f"{c_label} Status", c_state_topic)
        p.update({
            "value_template": "{{ value_json.status }}",
            "json_attributes_topic": c_state_topic,
            "json_attributes_template": "{{ {'raw_status': value_json.raw_status} | tojson }}",
            "icon": "mdi:ev-station",
        })
        _add("sensor", f"{c_prefix}_status", p)

        p = _base_cfg(f"{c_prefix}_charging", f"{c_label} Charging", c_state_topic)
        p.update({
            "device_class": "battery_charging",
            "value_template": "{{ value_json.is_charging }}",
            "payload_on": "ON",
            "payload_off": "OFF",
        })
        _add("binary_sensor", f"{c_prefix}_charging", p)

        p = _base_cfg(f"{c_prefix}_connected", f"{c_label} Cable Connected", c_state_topic)
        p.update({
            "device_class": "plug",
            "value_template": "{{ value_json.is_connected }}",
            "payload_on": "ON",
            "payload_off": "OFF",
        })
        _add("binary_sensor", f"{c_prefix}_connected", p)

        p = _base_cfg(f"{c_prefix}_schedule_overridden", f"{c_label} Schedule Overridden", c_state_topic)
        p.update({
            "entity_category": "diagnostic",
            "value_template": "{{ value_json.schedule_overridden }}",
            "payload_on": "ON",
            "payload_off": "OFF",
        })
        _add("binary_sensor", f"{c_prefix}_schedule_overridden", p)

        p = _base_cfg(f"{c_prefix}_power", f"{c_label} Power", c_state_topic)
        p.update({
            "unit_of_measurement": "kW",
            "device_class": "power",
            "state_class": "measurement",
            "suggested_display_precision": 2,
            "value_template": "{{ value_json.power_kw }}",
        })
        _add("sensor", f"{c_prefix}_power", p)

        p = _base_cfg(f"{c_prefix}_session_energy", f"{c_label} Session Energy", c_state_topic)
        p.update({
            "unit_of_measurement": "kWh",
            "device_class": "energy",
            "state_class": "total_increasing",
            "suggested_display_precision": 3,
            "value_template": "{{ value_json.session_kwh }}",
        })
        _add("sensor", f"{c_prefix}_session_energy", p)

        if has_price:
            p = _base_cfg(f"{c_prefix}_session_cost", f"{c_label} Session Cost", c_state_topic)
            p.update({
                "unit_of_measurement": "EUR",
                "device_class": "monetary",
                "state_class": "total",
                "suggested_display_precision": 2,
                "value_template": "{{ value_json.session_cost_eur }}",
            })
            _add("sensor", f"{c_prefix}_session_cost", p)

        p = _base_cfg(f"{c_prefix}_active_phases", f"{c_label} Active Phases", c_state_topic)
        p.update({
            "state_class": "measurement",
            "icon": "mdi:sine-wave",
            "value_template": "{{ value_json.phases }}",
        })
        _add("sensor", f"{c_prefix}_active_phases", p)

        p = _base_cfg(f"{c_prefix}_session_type", f"{c_label} Session Type", c_state_topic)
        p.update({
            "entity_category": "diagnostic",
            "value_template": "{{ value_json.session_type }}",
        })
        _add("sensor", f"{c_prefix}_session_type", p)

        p = _base_cfg(f"{c_prefix}_session_id", f"{c_label} Session ID", c_state_topic)
        p.update({
            "entity_category": "diagnostic",
            "value_template": "{{ value_json.session_id }}",
        })
        _add("sensor", f"{c_prefix}_session_id", p)

        p = _base_cfg(f"{c_prefix}_session_start", f"{c_label} Session Start", c_state_topic)
        p.update({
            "device_class": "timestamp",
            "value_template": "{{ value_json.start_time }}",
        })
        _add("sensor", f"{c_prefix}_session_start", p)

        p = _base_cfg(f"{c_prefix}_connector_type", f"{c_label} Type", c_state_topic)
        p.update({
            "entity_category": "diagnostic",
            "value_template": "{{ value_json.connector_type }}",
        })
        _add("sensor", f"{c_prefix}_connector_type", p)

        p = _base_cfg(f"{c_prefix}_installation_current", f"{c_label} Installation Current", c_state_topic)
        p.update({
            "unit_of_measurement": "A",
            "device_class": "current",
            "entity_category": "diagnostic",
            "value_template": "{{ value_json.installation_current }}",
        })
        _add("sensor", f"{c_prefix}_installation_current", p)

        if getattr(conn, "connector_user_id", None):
            p = _base_cfg(f"{c_prefix}_connector_user_id", f"{c_label} User ID", c_state_topic)
            p.update({
                "entity_category": "diagnostic",
                "icon": "mdi:account-outline",
                "value_template": "{{ value_json.connector_user_id }}",
            })
            _add("sensor", f"{c_prefix}_connector_user_id", p)

        # Per-phase electrical sensors (L1 only for Schuko, L1-L3 otherwise)
        phase_nums = (1,) if is_schuko else (1, 2, 3)
        for pn in phase_nums:
            pk = f"l{pn}"
            p = _base_cfg(f"{c_prefix}_{pk}_current", f"{c_label} L{pn} Current", c_state_topic)
            p.update({
                "unit_of_measurement": "A",
                "device_class": "current",
                "state_class": "measurement",
                "suggested_display_precision": 2,
                "value_template": f"{{{{ value_json.{pk}_current }}}}",
            })
            _add("sensor", f"{c_prefix}_{pk}_current", p)

            p = _base_cfg(f"{c_prefix}_{pk}_voltage", f"{c_label} L{pn} Voltage", c_state_topic)
            p.update({
                "unit_of_measurement": "V",
                "device_class": "voltage",
                "state_class": "measurement",
                "suggested_display_precision": 1,
                "value_template": f"{{{{ value_json.{pk}_voltage }}}}",
            })
            _add("sensor", f"{c_prefix}_{pk}_voltage", p)

            p = _base_cfg(f"{c_prefix}_{pk}_power", f"{c_label} L{pn} Power", c_state_topic)
            p.update({
                "unit_of_measurement": "kW",
                "device_class": "power",
                "state_class": "measurement",
                "suggested_display_precision": 2,
                "value_template": f"{{{{ value_json.{pk}_power_kw }}}}",
            })
            _add("sensor", f"{c_prefix}_{pk}_power", p)

        # Per-connector controls (omitted when owner_read_only is True)
        if not is_read_only:
            p = _base_cfg(f"{c_prefix}_mode", f"{c_label} Mode", c_state_topic)
            p.update({
                "options": list(CONNECTOR_MODES),
                "value_template": "{{ value_json.mode }}",
                "command_topic": f"{clean_base}/{cp_slug}/set/connector/{cid}/mode",
                "icon": "mdi:ev-plug-type2",
            })
            _add("select", f"{c_prefix}_mode", p)

            p = _base_cfg(f"{c_prefix}_enabled", f"{c_label} Enabled", c_state_topic)
            p.update({
                "value_template": "{{ value_json.enabled }}",
                "command_topic": f"{clean_base}/{cp_slug}/set/connector/{cid}/enabled",
                "payload_on": "ON",
                "payload_off": "OFF",
                "icon": "mdi:power",
            })
            _add("switch", f"{c_prefix}_enabled", p)

            p = _base_cfg(f"{c_prefix}_rfid_lock", f"{c_label} RFID Lock", c_state_topic)
            p.update({
                "entity_category": "config",
                "value_template": "{{ value_json.rfid_lock }}",
                "command_topic": f"{clean_base}/{cp_slug}/set/connector/{cid}/rfid_lock",
                "payload_on": "ON",
                "payload_off": "OFF",
                "icon": "mdi:credit-card-wireless",
            })
            _add("switch", f"{c_prefix}_rfid_lock", p)

            p = _base_cfg(f"{c_prefix}_cable_lock", f"{c_label} Cable Lock", c_state_topic)
            p.update({
                "entity_category": "config",
                "value_template": "{{ value_json.cable_lock }}",
                "command_topic": f"{clean_base}/{cp_slug}/set/connector/{cid}/cable_lock",
                "payload_on": "ON",
                "payload_off": "OFF",
                "icon": "mdi:lock",
            })
            _add("switch", f"{c_prefix}_cable_lock", p)

            c_inst_cur = getattr(c_settings, "installation_current", None) if c_settings else None
            max_slider = 16 if is_schuko else max(16, int(c_inst_cur or 32))
            p = _base_cfg(f"{c_prefix}_max_current", f"{c_label} Max Current", c_state_topic)
            p.update({
                "min": 6,
                "max": max_slider,
                "step": 1,
                "unit_of_measurement": "A",
                "device_class": "current",
                "mode": "slider",
                "value_template": "{{ value_json.max_current }}",
                "command_topic": f"{clean_base}/{cp_slug}/set/connector/{cid}/max_current",
            })
            _add("number", f"{c_prefix}_max_current", p)

            p = _base_cfg(f"{c_prefix}_remote_start", f"{c_label} Remote Start")
            p.update({
                "command_topic": f"{clean_base}/{cp_slug}/set/connector/{cid}/remote_start",
                "payload_press": "PRESS",
                "icon": "mdi:play-circle-outline",
            })
            _add("button", f"{c_prefix}_remote_start", p)

            p = _base_cfg(f"{c_prefix}_remote_stop", f"{c_label} Remote Stop")
            p.update({
                "command_topic": f"{clean_base}/{cp_slug}/set/connector/{cid}/remote_stop",
                "payload_press": "PRESS",
                "icon": "mdi:stop-circle-outline",
            })
            _add("button", f"{c_prefix}_remote_stop", p)

            p = _base_cfg(f"{c_prefix}_schedule_override", f"{c_label} Override Schedule")
            p.update({
                "command_topic": f"{clean_base}/{cp_slug}/set/connector/{cid}/schedule_override",
                "payload_press": "PRESS",
                "icon": "mdi:calendar-clock",
            })
            _add("button", f"{c_prefix}_schedule_override", p)

        # Active RFID & Last Session sensors
        p = _base_cfg(f"{c_prefix}_active_rfid", f"{c_label} Active RFID", c_state_topic)
        p.update({
            "icon": "mdi:card-account-details-outline",
            "value_template": "{{ value_json.active_rfid }}",
        })
        _add("sensor", f"{c_prefix}_active_rfid", p)

        p = _base_cfg(f"{c_prefix}_last_session_rfid", f"{c_label} Last Session RFID", c_state_topic)
        p.update({
            "icon": "mdi:card-account-details",
            "value_template": "{{ value_json.last_session_rfid }}",
        })
        _add("sensor", f"{c_prefix}_last_session_rfid", p)

        p = _base_cfg(f"{c_prefix}_last_session_energy", f"{c_label} Last Session Energy", c_state_topic)
        p.update({
            "unit_of_measurement": "kWh",
            "device_class": "energy",
            "suggested_display_precision": 3,
            "value_template": "{{ value_json.last_session_kwh }}",
        })
        _add("sensor", f"{c_prefix}_last_session_energy", p)

        if has_price:
            p = _base_cfg(f"{c_prefix}_last_session_cost", f"{c_label} Last Session Cost", c_state_topic)
            p.update({
                "unit_of_measurement": "EUR",
                "device_class": "monetary",
                "suggested_display_precision": 2,
                "value_template": "{{ value_json.last_session_cost_eur }}",
            })
            _add("sensor", f"{c_prefix}_last_session_cost", p)

        p = _base_cfg(f"{c_prefix}_last_session_duration", f"{c_label} Last Session Duration", c_state_topic)
        p.update({
            "unit_of_measurement": "min",
            "device_class": "duration",
            "suggested_display_precision": 0,
            "value_template": "{{ value_json.last_session_duration_min }}",
        })
        _add("sensor", f"{c_prefix}_last_session_duration", p)

        p = _base_cfg(f"{c_prefix}_last_session_end", f"{c_label} Last Session End", c_state_topic)
        p.update({
            "device_class": "timestamp",
            "value_template": "{{ value_json.last_session_end }}",
        })
        _add("sensor", f"{c_prefix}_last_session_end", p)

    # --- Per-RFID monthly sensors ---
    for tag_upper, label in rfid_entries or []:
        rfid_slug = _sanitize_id(tag_upper)
        r_state_topic = f"{clean_base}/{cp_slug}/rfid/{rfid_slug}/state"

        p = _base_cfg(f"rfid_{rfid_slug}_month_energy", f"RFID {label} Month Energy", r_state_topic)
        p.update({
            "unit_of_measurement": "kWh",
            "device_class": "energy",
            "state_class": "total_increasing",
            "suggested_display_precision": 3,
            "icon": "mdi:ev-station",
            "value_template": "{{ value_json.month_kwh }}",
        })
        _add("sensor", f"rfid_{rfid_slug}_month_energy", p)

        if has_price:
            p = _base_cfg(f"rfid_{rfid_slug}_month_cost", f"RFID {label} Month Cost", r_state_topic)
            p.update({
                "unit_of_measurement": "EUR",
                "device_class": "monetary",
                "state_class": "total",
                "suggested_display_precision": 2,
                "icon": "mdi:currency-eur",
                "value_template": "{{ value_json.month_cost_eur }}",
            })
            _add("sensor", f"rfid_{rfid_slug}_month_cost", p)

        p = _base_cfg(f"rfid_{rfid_slug}_month_sessions", f"RFID {label} Month Sessions", r_state_topic)
        p.update({
            "state_class": "measurement",
            "icon": "mdi:counter",
            "value_template": "{{ value_json.month_sessions }}",
        })
        _add("sensor", f"rfid_{rfid_slug}_month_sessions", p)

    # --- Controllable CAPI Schedule switches (omitted when owner_read_only is True) ---
    if not is_read_only and schedules:
        for sc in schedules:
            sc_id = int(getattr(sc, "id", 0) or 0)
            sc_name = str(getattr(sc, "name", "") or "").strip() or f"Schedule {sc_id}"
            sc_state_topic = f"{clean_base}/{cp_slug}/schedule/{sc_id}/state"
            p = _base_cfg(f"schedule_{sc_id}", f"Schedule {sc_name}", sc_state_topic)
            p.update({
                "entity_category": "config",
                "icon": "mdi:calendar-clock",
                "value_template": "{{ value_json.active }}",
                "payload_on": "ON",
                "payload_off": "OFF",
                "command_topic": f"{clean_base}/{cp_slug}/set/schedule/{sc_id}",
                "json_attributes_topic": sc_state_topic,
                "json_attributes_template": (
                    "{{ {'schedule_id': value_json.schedule_id, 'name': value_json.name, "
                    "'start_time': value_json.start_time, 'end_time': value_json.end_time, "
                    "'time_zone': value_json.time_zone, 'days': value_json.days, "
                    "'connectors': value_json.connectors} | tojson }}"
                ),
            })
            _add("switch", f"schedule_{sc_id}", p)

    return msgs


def build_state_payloads(
    cp: Any,
    cp_status: Any | None,
    cp_settings: Any | None,
    connector_settings_map: dict[int, Any] | None,
    override_map: dict[int, bool] | None,
    schedules: list[Any] | None,
    price_kwh: float | None,
    price_history: list[dict] | None = None,
    cloud_sessions: list[Any] | None = None,
    rfid_aliases: dict[str, str] | None = None,
    previous_connector_states: dict[int, dict[str, Any]] | None = None,
    lang: str | None = None,
    remote_start_rfid_label: str | None = None,
) -> tuple[dict[str, Any], dict[int, dict[str, Any]]]:
    """Build retained JSON state dictionaries for a station and each connector."""
    lang_code = normalize_language(lang or DEFAULT_LANGUAGE)
    c_settings_map = connector_settings_map or {}
    ovr_map = override_map or {}
    prev_map = previous_connector_states or {}
    sessions_list = list(cloud_sessions or [])
    status_by_conn = {
        int(getattr(cs, "connector_id", 1) or 1): cs
        for cs in (getattr(cp_status, "connector_statuses", None) or [])
    }

    station_status = str(getattr(cp_status, "status", None) or "Offline") if cp_status else "Offline"
    station_offline = station_status.strip().lower() == "offline"

    connector_states: dict[int, dict[str, Any]] = {}
    total_power_kw = 0.0

    for conn in getattr(cp, "connectors", None) or []:
        cid = int(getattr(conn, "connector_id", 1) or 1)
        ctype = str(getattr(conn, "type", "Charger") or "Charger")
        cs = status_by_conn.get(cid)
        c_set = c_settings_map.get(cid)
        prev_c = prev_map.get(cid) or {}

        phases_data = {
            1: {"current": 0.0, "voltage": 0.0, "power_kw": 0.0},
            2: {"current": 0.0, "voltage": 0.0, "power_kw": 0.0},
            3: {"current": 0.0, "voltage": 0.0, "power_kw": 0.0},
        }
        meas_watts = 0.0
        phases_active = 0
        for idx, m in enumerate(getattr(cs, "measurements", None) or [] if cs else []):
            cur = max(0.0, float(getattr(m, "current", 0.0) or 0.0))
            volt = max(0.0, float(getattr(m, "voltage", 0.0) or 0.0))
            watts = cur * volt
            meas_watts += watts
            if cur > 0.1:
                phases_active += 1
            raw_phase = str(getattr(m, "phase", "") or "").strip().upper()
            if raw_phase in ("L1", "1", "L1-N"):
                p_idx = 1
            elif raw_phase in ("L2", "2", "L2-N"):
                p_idx = 2
            elif raw_phase in ("L3", "3", "L3-N"):
                p_idx = 3
            else:
                p_idx = min(3, idx + 1)
            phases_data[p_idx]["current"] += cur
            phases_data[p_idx]["voltage"] = volt if volt > 0 else phases_data[p_idx]["voltage"]
            phases_data[p_idx]["power_kw"] += watts / 1000.0

        api_power_kw = getattr(cs, "charging_power_kw", None) if cs else None
        if api_power_kw is not None and float(api_power_kw or 0.0) > 0:
            power_kw = round(float(api_power_kw), 2)
        else:
            power_kw = round(meas_watts / 1000.0, 2)
        total_power_kw += power_kw

        conn_status_raw = str(getattr(cs, "status", None) or "Unknown").strip() if cs else "Unknown"
        if not conn_status_raw:
            conn_status_raw = "Unknown"
        status_norm = conn_status_raw.lower()
        conn_status_localized = translate_connector_status(conn_status_raw, lang_code)
        is_charging = status_norm == "charging" or power_kw > 0.05
        is_connected = status_norm in CONNECTED_STATES or power_kw > 0.05

        raw_sid = getattr(cs, "session_id", None) if cs else None
        sid_str = str(raw_sid) if raw_sid is not None else None
        start_iso = _iso_utc(getattr(cs, "start_time", None)) if cs else None

        # Offline / Reboot / missing-connector spike guard for `total_increasing` session_kwh
        prev_kwh = prev_c.get("session_kwh")
        prev_sid = prev_c.get("session_id")
        prev_start = prev_c.get("start_time")
        raw_kwh = getattr(cs, "total_consumption_kwh", None) if cs is not None else None

        if cs is None or raw_kwh is None:
            session_kwh = round(float(prev_kwh), 3) if prev_kwh is not None else 0.0
        else:
            cand_kwh = round(max(0.0, float(raw_kwh)), 3)
            is_new_session = bool(
                (sid_str and prev_sid and sid_str != prev_sid)
                or (start_iso and prev_start and start_iso > prev_start)
                or (status_norm in ("preparing", "charging") and prev_c.get("is_charging") != "ON")
            )
            if (
                cand_kwh == 0.0
                and prev_kwh is not None
                and float(prev_kwh) > 0.0
                and not is_new_session
                and (
                    station_offline
                    or (not is_charging and status_norm in ("unknown", "offline", "unavailable", "available"))
                )
            ):
                session_kwh = round(float(prev_kwh), 3)
            else:
                session_kwh = cand_kwh

        eff_session_rate = _resolve_effective_rate(
            getattr(cs, "start_time", None) if cs else None,
            price_kwh,
            price_history,
        )
        session_cost = (
            round((session_kwh * float(eff_session_rate)) / 100.0, 2)
            if eff_session_rate is not None
            else None
        )

        # Match cloud sessions for Active RFID & Last Session sensors
        conn_sessions = sorted(
            [s for s in sessions_list if int(getattr(s, "connector_id", 1) or 1) == cid],
            key=_session_start_ts,
            reverse=True,
        )
        active_rfid: str | None = None
        if is_charging or is_connected:
            active_match = None
            if sid_str:
                active_match = next(
                    (s for s in conn_sessions if str(getattr(s, "id", "")) == sid_str),
                    None,
                )
            if active_match is None:
                active_match = next(
                    (s for s in conn_sessions if getattr(s, "end_time", None) is None),
                    None,
                )
            if active_match is not None:
                active_rfid = _format_rfid_label(getattr(active_match, "rfid", None), rfid_aliases)

        completed_sessions = [s for s in conn_sessions if getattr(s, "end_time", None) is not None]
        last_sess = completed_sessions[0] if completed_sessions else (conn_sessions[0] if conn_sessions else None)

        last_session_rfid: str | None = None
        last_session_kwh: float | None = None
        last_session_cost_eur: float | None = None
        last_session_duration_min: int | None = None
        last_session_end: str | None = None
        if last_sess is not None:
            last_session_rfid = _format_rfid_label(getattr(last_sess, "rfid", None), rfid_aliases) or "-"
            last_session_kwh = round(max(0.0, float(getattr(last_sess, "total_consumption_kwh", 0.0) or 0.0)), 3)
            last_rate = _resolve_effective_rate(getattr(last_sess, "start_time", None), price_kwh, price_history)
            if last_rate is not None:
                last_session_cost_eur = round((last_session_kwh * float(last_rate)) / 100.0, 2)
            ls_start = getattr(last_sess, "start_time", None)
            ls_end = getattr(last_sess, "end_time", None)
            if ls_start is not None and ls_end is not None:
                last_session_duration_min = int(round(max(0.0, (ls_end - ls_start).total_seconds() / 60.0)))
            last_session_end = _iso_utc(ls_end)

        mode = _normalize_mode(getattr(c_set, "mode", "Off")) if c_set else "Off"
        max_cur_raw = getattr(c_set, "max_current", None) if c_set else None
        inst_cur_raw = getattr(c_set, "installation_current", None) if c_set else None

        connector_states[cid] = {
            "status": conn_status_localized,
            "raw_status": conn_status_raw,
            "is_charging": "ON" if is_charging else "OFF",
            "is_connected": "ON" if is_connected else "OFF",
            "schedule_overridden": "ON" if ovr_map.get(cid, False) else "OFF",
            "power_kw": power_kw,
            "session_kwh": session_kwh,
            "session_cost_eur": session_cost,
            "phases": phases_active,
            "session_type": getattr(cs, "session_type", None) if cs else None,
            "session_id": sid_str,
            "start_time": start_iso,
            "connector_type": ctype,
            "connector_user_id": str(getattr(conn, "connector_user_id", "") or "") or None,
            "installation_current": int(inst_cur_raw) if inst_cur_raw is not None else None,
            "l1_current": round(phases_data[1]["current"], 2),
            "l1_voltage": round(phases_data[1]["voltage"], 1),
            "l1_power_kw": round(phases_data[1]["power_kw"], 2),
            "l2_current": round(phases_data[2]["current"], 2),
            "l2_voltage": round(phases_data[2]["voltage"], 1),
            "l2_power_kw": round(phases_data[2]["power_kw"], 2),
            "l3_current": round(phases_data[3]["current"], 2),
            "l3_voltage": round(phases_data[3]["voltage"], 1),
            "l3_power_kw": round(phases_data[3]["power_kw"], 2),
            "mode": mode,
            "enabled": "ON" if mode == "On" else "OFF",
            "rfid_lock": "ON" if (c_set and bool(getattr(c_set, "rfid_lock", False))) else "OFF",
            "cable_lock": "ON" if (c_set and bool(getattr(c_set, "cable_lock", False))) else "OFF",
            "max_current": round(float(max_cur_raw), 1) if max_cur_raw is not None else None,
            "active_rfid": active_rfid,
            "last_session_rfid": last_session_rfid,
            "last_session_kwh": last_session_kwh,
            "last_session_cost_eur": last_session_cost_eur,
            "last_session_duration_min": last_session_duration_min,
            "last_session_end": last_session_end,
        }

    dimmer_str = _normalize_dimmer(getattr(cp_settings, "dimmer", "Off")) if cp_settings else "Off"
    brightness = DIMMER_TO_BRIGHTNESS.get(dimmer_str, 0)
    down_light = bool(getattr(cp_settings, "down_light", False)) if cp_settings else False
    cp_max_cur = getattr(cp_settings, "max_current", None) if cp_settings else None
    cp_inst_cur = getattr(cp_settings, "installation_current", None) if cp_settings else None
    active_schedules = sum(1 for sc in (schedules or []) if getattr(sc, "active", False))

    station_state: dict[str, Any] = {
        "status": station_status,
        "online": "ON" if station_status.lower() == "online" else "OFF",
        "is_loadbalanced": "ON" if bool(getattr(cp, "is_loadbalanced", False)) else "OFF",
        "total_power_kw": round(total_power_kw, 2),
        "installation_current": int(cp_inst_cur) if cp_inst_cur is not None else None,
        "schedules_count": active_schedules,
        "firmware_version": str(getattr(cp, "firmware_version", "") or ""),
        "ocpp_version": str(getattr(cp, "ocpp_version", "") or "") or None,
        "owner_read_only": "ON" if bool(getattr(cp, "owner_read_only", False)) else "OFF",
        "remote_start_rfid": remote_start_rfid_label or "None",
        "price_eur_kwh": round(float(price_kwh) / 100.0, 4) if price_kwh is not None else None,
        "down_light": "ON" if down_light else "OFF",
        "dimmer": dimmer_str,
        "led_ring_state": "ON" if brightness > 0 else "OFF",
        "led_ring_brightness": brightness,
        "max_current": round(float(cp_max_cur), 1) if cp_max_cur is not None else None,
    }
    return station_state, connector_states


def build_rfid_month_payloads(
    cloud_sessions: list[Any] | None,
    rfid_aliases: dict[str, str] | None,
    price_kwh: float | None,
    price_history: list[dict] | None = None,
    connector_states: dict[int, dict[str, Any]] | None = None,
    now_local: datetime | None = None,
) -> tuple[list[tuple[str, str]], dict[str, dict[str, Any]]]:
    """Compute per-RFID monthly kWh, EUR cost (with tariff history), and session count."""
    aliases_upper = {
        str(k).strip().upper(): str(v).strip()
        for k, v in (rfid_aliases or {}).items()
        if str(k).strip() and str(k).strip() != _UNUSED_RFID_SLOT and str(v).strip()
    }
    ref_now = now_local or datetime.now(get_app_timezone())
    target_ym = (ref_now.year, ref_now.month)

    tags_map: dict[str, str] = dict(aliases_upper)
    seen_session_ids: set[str] = set()
    totals: dict[str, dict[str, Any]] = {}

    def _bucket(tag_u: str) -> dict[str, Any]:
        return totals.setdefault(
            tag_u, {"month_kwh": 0.0, "month_cost_eur": 0.0, "month_sessions": 0, "has_cost": False}
        )

    for sess in cloud_sessions or []:
        sid = str(getattr(sess, "id", "") or "").strip()
        if sid:
            seen_session_ids.add(sid)
        raw_rfid = str(getattr(sess, "rfid", "") or "").strip()
        if not raw_rfid or raw_rfid in ("-", _UNUSED_RFID_SLOT):
            continue
        tag_u = raw_rfid.upper()
        st = getattr(sess, "start_time", None)
        local_st = to_local_naive(st) if st is not None else None
        if local_st is None or (local_st.year, local_st.month) != target_ym:
            continue
        tags_map.setdefault(tag_u, aliases_upper.get(tag_u, tag_u))
        b = _bucket(tag_u)
        kwh = max(0.0, float(getattr(sess, "total_consumption_kwh", 0.0) or 0.0))
        b["month_kwh"] += kwh
        b["month_sessions"] += 1
        eff_rate = _resolve_effective_rate(st, price_kwh, price_history)
        if eff_rate is not None:
            b["month_cost_eur"] += (kwh * float(eff_rate)) / 100.0
            b["has_cost"] = True

    # Include any active live session not yet present in cloud_sessions without double counting
    label_to_tag = {lbl.lower(): tag_u for tag_u, lbl in tags_map.items()}
    for c_state in (connector_states or {}).values():
        if c_state.get("is_charging") != "ON":
            continue
        c_sid = str(c_state.get("session_id") or "").strip()
        if c_sid and c_sid in seen_session_ids:
            continue
        act_label = str(c_state.get("active_rfid") or "").strip()
        if not act_label:
            continue
        tag_u = label_to_tag.get(act_label.lower()) or (act_label.upper() if act_label.upper() in tags_map else None)
        if tag_u:
            b = _bucket(tag_u)
            b["month_kwh"] += max(0.0, float(c_state.get("session_kwh") or 0.0))
            b["month_sessions"] += 1
            if c_state.get("session_cost_eur") is not None:
                b["month_cost_eur"] += float(c_state["session_cost_eur"])
                b["has_cost"] = True

    rfid_entries = sorted(tags_map.items(), key=lambda kv: kv[0])
    rfid_states: dict[str, dict[str, Any]] = {}
    for tag_u, label in rfid_entries:
        b = totals.get(tag_u) or {"month_kwh": 0.0, "month_cost_eur": 0.0, "month_sessions": 0, "has_cost": price_kwh is not None}
        slug = _sanitize_id(tag_u)
        rfid_states[slug] = {
            "rfid": tag_u,
            "label": label,
            "month_kwh": round(b["month_kwh"], 3),
            "month_cost_eur": round(b["month_cost_eur"], 2) if (b["has_cost"] or price_kwh is not None or price_history) else None,
            "month_sessions": int(b["month_sessions"]),
        }
    return rfid_entries, rfid_states


def _create_paho_client(client_id: str, username: str, password: str, use_tls: bool):
    import paho.mqtt.client as mqtt

    client = mqtt.Client(
        callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
        client_id=client_id,
    )
    if username:
        client.username_pw_set(username, password or None)
    if use_tls:
        client.tls_set(cert_reqs=ssl.CERT_REQUIRED)
    return client


def test_mqtt_connection(
    host: str,
    port: int = 1883,
    username: str = "",
    password: str = "",
    use_tls: bool = False,
    timeout: float = 5.0,
) -> tuple[bool, str]:
    """Perform a short synchronous MQTT broker connectivity and authentication check."""
    clean_host = (host or "").strip()
    if not clean_host:
        return False, "Missing MQTT broker host."

    result_event = threading.Event()
    outcome: dict[str, Any] = {"ok": False, "error": "Connection timed out."}

    try:
        client = _create_paho_client(
            client_id=f"py-charge-amps-test-{secrets.token_hex(4)}",
            username=username,
            password=password,
            use_tls=use_tls,
        )

        def _on_connect(_client, _userdata, _flags, reason_code, _properties):
            if hasattr(reason_code, "is_failure") and reason_code.is_failure:
                outcome["ok"] = False
                outcome["error"] = str(reason_code)
            else:
                outcome["ok"] = True
                outcome["error"] = ""
            result_event.set()

        def _on_connect_fail(_client, _userdata):
            outcome["ok"] = False
            outcome["error"] = "Connection failed."
            result_event.set()

        client.on_connect = _on_connect
        client.on_connect_fail = _on_connect_fail
        client.connect_async(clean_host, int(port), keepalive=15)
        client.loop_start()
        try:
            result_event.wait(timeout=max(1.0, float(timeout)))
        finally:
            try:
                client.disconnect()
            except Exception:
                pass
            client.loop_stop()
        return bool(outcome["ok"]), str(outcome["error"])
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


class ChargeAmpsMqttBridge:
    """Thread-safe Home Assistant MQTT Auto-Discovery and command bridge."""

    def __init__(
        self,
        cfg_getter: Callable,
        key_getter: Callable,
        telemetry_store_getter: Callable | None,
        client_cls: Any,
    ):
        self._cfg_getter = cfg_getter
        self._key_getter = key_getter
        self._telemetry_store_getter = telemetry_store_getter
        self._client_cls = client_cls

        self._state_lock = threading.RLock()
        self._lifecycle_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._mqtt_client: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None

        self._slug_to_cp_id: dict[str, str] = {}
        self._last_led_level: dict[str, str] = {}
        self._discovery_published = False

        self._async_stop: asyncio.Event | None = None
        self._async_wakeup: asyncio.Event | None = None
        self._api_lock: asyncio.Lock | None = None
        self._persistent_client: Any = None
        self._persistent_cred_key: tuple[str, str, str, str] | None = None
        self._cached_station_settings: dict[str, Any] = {}
        self._cached_connector_settings: dict[tuple[str, int], Any] = {}
        self._cached_station_state: dict[str, dict[str, Any]] = {}
        self._cached_connector_state: dict[tuple[str, int], dict[str, Any]] = {}
        self._cached_cloud_sessions: dict[str, list[Any]] = {}
        self._last_sessions_fetch_mono: dict[str, float] = {}
        self._last_seen_session_markers: dict[str, dict[int, tuple[str | None, bool]]] = {}
        self._known_rfid_signatures: dict[str, tuple[tuple[str, str], ...]] = {}
        self._installation_current_station: dict[str, int | None] = {}
        self._installation_current_connector: dict[tuple[str, int], int | None] = {}
        self._station_read_only: dict[str, bool] = {}
        self._selected_remote_start_rfid: dict[str, str | None] = {}
        self._known_rfid_entries: dict[str, list[tuple[str, str]]] = {}
        self._cached_schedules: dict[tuple[str, int], Any] = {}
        self._known_schedule_signatures: dict[str, tuple[tuple[int, str], ...]] = {}

        self._running = False
        self._connected = False
        self._last_sync: str | None = None
        self._last_sync_mono: float = 0.0
        self._last_poll_interval: int = 30
        self._last_error: str | None = None
        self._entities_count = 0
        self._chargepoints_count = 0

    def get_status(self) -> dict[str, Any]:
        with self._state_lock:
            return {
                "running": self._running,
                "connected": self._connected,
                "last_sync": self._last_sync,
                "last_error": self._last_error,
                "entities_count": self._entities_count,
                "chargepoints_count": self._chargepoints_count,
            }

    def is_actively_polling(self) -> bool:
        """Return True when the MQTT bridge is connected and has synced recently."""
        with self._state_lock:
            if not (self._running and self._connected and self._last_sync_mono > 0.0):
                return False
            max_age = max(120.0, float(self._last_poll_interval) * 3.0)
            return (time.monotonic() - self._last_sync_mono) < max_age

    def trigger_sync(self, force_discovery: bool = False) -> None:
        """Wake the async MQTT worker loop so updated config/price/aliases publish immediately."""
        if force_discovery:
            with self._state_lock:
                self._discovery_published = False
                self._last_sessions_fetch_mono.clear()
        self._signal_wakeup()

    def publish_price_update(
        self,
        mqtt_publish_fn: Callable[[str, str, bool], None] | None = None,
    ) -> int:
        """Immediately publish updated electricity price & dependent cost sensors without any Cloud API call."""
        if mqtt_publish_fn is None:
            with self._state_lock:
                ready = bool(self._connected and self._mqtt_client is not None)
            if not ready:
                return 0

        cfg = self._cfg_getter()
        key = self._key_getter()
        mqtt_cfg = cfg.get_mqtt_config(key)
        base_topic = mqtt_cfg["base_topic"].strip("/") or "chargeamps"
        price_kwh = cfg.get_effective_price_kwh()
        price_history = cfg.get_price_history()
        rfid_aliases = cfg.get_rfid_aliases()
        price_eur = round(float(price_kwh) / 100.0, 4) if price_kwh is not None else None

        messages: list[tuple[str, dict[str, Any]]] = []
        updated_stations = 0

        with self._state_lock:
            for cp_id, st in list(self._cached_station_state.items()):
                patched = dict(st)
                patched["price_eur_kwh"] = price_eur
                self._cached_station_state[cp_id] = dict(patched)
                cp_slug = _sanitize_id(cp_id)
                messages.append((f"{base_topic}/{cp_slug}/state", patched))
                updated_stations += 1

            conn_states_by_cp: dict[str, dict[int, dict[str, Any]]] = {}
            for (cp_id, cid), c_st in list(self._cached_connector_state.items()):
                patched_c = dict(c_st)
                start_dt: datetime | None = None
                raw_start = patched_c.get("start_time")
                if raw_start:
                    try:
                        start_dt = datetime.fromisoformat(str(raw_start))
                    except ValueError:
                        start_dt = None
                eff_rate = _resolve_effective_rate(start_dt, price_kwh, price_history)
                sess_kwh = float(patched_c.get("session_kwh") or 0.0)
                patched_c["session_cost_eur"] = (
                    round((sess_kwh * float(eff_rate)) / 100.0, 2)
                    if eff_rate is not None
                    else None
                )
                self._cached_connector_state[(cp_id, cid)] = dict(patched_c)
                conn_states_by_cp.setdefault(cp_id, {})[cid] = patched_c
                cp_slug = _sanitize_id(cp_id)
                messages.append((f"{base_topic}/{cp_slug}/connector/{cid}/state", patched_c))

            for cp_id, cached_sessions in list(self._cached_cloud_sessions.items()):
                _rfid_entries, rfid_states = build_rfid_month_payloads(
                    cloud_sessions=list(cached_sessions),
                    rfid_aliases=rfid_aliases,
                    price_kwh=price_kwh,
                    price_history=price_history,
                    connector_states=conn_states_by_cp.get(cp_id),
                )
                cp_slug = _sanitize_id(cp_id)
                for rfid_slug, r_state in rfid_states.items():
                    messages.append((f"{base_topic}/{cp_slug}/rfid/{rfid_slug}/state", r_state))

        publish = mqtt_publish_fn or self._publish_with_active_client
        for topic, payload in messages:
            publish(topic, json.dumps(payload, separators=(",", ":")), True)
        return updated_stations

    def start_if_enabled(self) -> bool:
        """Start the MQTT bridge thread if enabled & configured (disabled in unit tests)."""
        if "unittest" in sys.modules or os.getenv("PYTEST_CURRENT_TEST"):
            return False
        mqtt_cfg = self._cfg_getter().get_mqtt_config(self._key_getter())
        if not mqtt_cfg.get("is_active"):
            return False
        self.reconfigure()
        return True

    def reconfigure(self) -> None:
        """Reload MQTT configuration and start, stop, or restart the bridge cleanly."""
        self.stop()
        if "unittest" in sys.modules or os.getenv("PYTEST_CURRENT_TEST"):
            return
        mqtt_cfg = self._cfg_getter().get_mqtt_config(self._key_getter())
        if not mqtt_cfg.get("is_active"):
            return
        with self._lifecycle_lock:
            self._stop_event.clear()
            with self._state_lock:
                self._discovery_published = False
                self._cached_station_settings.clear()
                self._cached_connector_settings.clear()
                self._cached_station_state.clear()
                self._cached_connector_state.clear()
                self._cached_cloud_sessions.clear()
                self._last_sessions_fetch_mono.clear()
                self._last_seen_session_markers.clear()
                self._known_rfid_signatures.clear()
                self._installation_current_station.clear()
                self._installation_current_connector.clear()
                self._station_read_only.clear()
                self._selected_remote_start_rfid.clear()
                self._known_rfid_entries.clear()
                self._cached_schedules.clear()
                self._known_schedule_signatures.clear()
            self._thread = threading.Thread(
                target=self._run_worker,
                args=(mqtt_cfg,),
                name="chargeamps-mqtt-ha",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        """Gracefully publish offline availability and terminate the MQTT worker."""
        with self._lifecycle_lock:
            self._stop_event.set()
            mqtt_client = self._mqtt_client
            self._mqtt_client = None
            thread = self._thread
            self._thread = None
            loop = self._loop
            async_stop = self._async_stop

        if loop is not None and async_stop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(async_stop.set)
            except RuntimeError:
                pass

        if mqtt_client is not None:
            try:
                mqtt_cfg = self._cfg_getter().get_mqtt_config(self._key_getter())
                avail_topic = f"{mqtt_cfg['base_topic']}/bridge/status"
                mqtt_client.publish(avail_topic, "offline", qos=1, retain=True)
            except Exception:
                pass
            try:
                mqtt_client.disconnect()
            except Exception:
                pass
            try:
                mqtt_client.loop_stop()
            except Exception:
                pass

        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=3.0)

        with self._state_lock:
            self._running = False
            self._connected = False

    def _signal_wakeup(self) -> None:
        loop = self._loop
        wakeup = self._async_wakeup
        if loop is not None and wakeup is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(wakeup.set)
            except RuntimeError:
                pass

    async def _close_persistent_client(self) -> None:
        client = self._persistent_client
        self._persistent_client = None
        self._persistent_cred_key = None
        if client is not None:
            try:
                await client.close_session()
            except Exception:
                pass

    def _using_persistent_loop(self, client_cls: Any = None) -> bool:
        return (
            client_cls is None
            and self._loop is not None
            and asyncio.get_running_loop() is self._loop
            and self._api_lock is not None
        )

    @asynccontextmanager
    async def _acquire_client(self, conn: dict[str, Any], client_cls: Any = None):
        cred_key = (conn["email"], conn["password"], conn["api_key"], conn["base_url"])
        if not self._using_persistent_loop(client_cls):
            cls_to_use = client_cls or self._client_cls
            async with cls_to_use(*cred_key) as api_client:
                yield api_client
            return

        assert self._api_lock is not None
        async with self._api_lock:
            if self._persistent_client is None or self._persistent_cred_key != cred_key:
                await self._close_persistent_client()
                client = self._client_cls(*cred_key)
                await client.init_session()
                self._persistent_client = client
                self._persistent_cred_key = cred_key
            try:
                yield self._persistent_client
            except Exception:
                await self._close_persistent_client()
                raise

    async def _handle_command_safe(self, topic: str, payload: str) -> None:
        try:
            await self.handle_command_async(topic, payload)
        except Exception as exc:
            log.warning(
                "MQTT command failed topic=%s (%s): %s",
                topic,
                type(exc).__name__,
                exc,
            )
            await self._close_persistent_client()

    async def _async_worker(self, mqtt_cfg: dict[str, Any]) -> None:
        base_topic = mqtt_cfg["base_topic"]
        avail_topic = f"{base_topic}/bridge/status"
        poll_interval = int(mqtt_cfg.get("poll_interval", 30))

        self._async_stop = asyncio.Event()
        self._async_wakeup = asyncio.Event()
        self._api_lock = asyncio.Lock()

        with self._state_lock:
            self._running = True
            self._last_poll_interval = poll_interval
            self._last_error = None

        try:
            client = _create_paho_client(
                client_id=mqtt_cfg["client_id"],
                username=mqtt_cfg["username"],
                password=mqtt_cfg["password"],
                use_tls=mqtt_cfg["use_tls"],
            )
            client.will_set(avail_topic, "offline", qos=1, retain=True)
            client.reconnect_delay_set(min_delay=2, max_delay=60)

            def _on_connect(c, _userdata, _flags, reason_code, _properties):
                if hasattr(reason_code, "is_failure") and reason_code.is_failure:
                    log.warning("MQTT connection rejected: %s", reason_code)
                    with self._state_lock:
                        self._connected = False
                        self._last_error = str(reason_code)
                    return
                log.info("Connected to MQTT broker %s:%d", mqtt_cfg["host"], mqtt_cfg["port"])
                with self._state_lock:
                    self._connected = True
                    self._last_error = None
                    self._discovery_published = False
                c.subscribe(f"{base_topic}/+/set/#", qos=1)
                c.subscribe(f"{mqtt_cfg['discovery_prefix']}/status", qos=0)
                c.publish(avail_topic, "online", qos=1, retain=True)
                self._signal_wakeup()

            def _on_disconnect(_c, _userdata, _flags, _reason_code, _properties):
                with self._state_lock:
                    self._connected = False

            def _on_message(_c, _userdata, msg):
                payload_text = msg.payload.decode("utf-8", errors="ignore").strip()
                if msg.topic == f"{mqtt_cfg['discovery_prefix']}/status":
                    if payload_text.lower() == "online":
                        with self._state_lock:
                            self._discovery_published = False
                        self._signal_wakeup()
                    return
                if not self._stop_event.is_set() and self._loop is not None:
                    asyncio.run_coroutine_threadsafe(
                        self._handle_command_safe(msg.topic, payload_text),
                        self._loop,
                    )

            client.on_connect = _on_connect
            client.on_disconnect = _on_disconnect
            client.on_message = _on_message

            self._mqtt_client = client
            client.connect_async(mqtt_cfg["host"], int(mqtt_cfg["port"]), keepalive=60)
            client.loop_start()

            def _publish(topic: str, payload: str, retain: bool = False) -> None:
                client.publish(topic, payload, qos=1, retain=retain)

            while not self._stop_event.is_set() and not self._async_stop.is_set():
                self._async_wakeup.clear()
                if self._connected:
                    try:
                        await self.poll_and_publish_once(mqtt_publish_fn=_publish)
                    except Exception as exc:
                        log.warning("MQTT poll/publish failed (%s): %s", type(exc).__name__, exc)
                        with self._state_lock:
                            self._last_error = f"{type(exc).__name__}: {exc}"
                        await self._close_persistent_client()
                stop_task = asyncio.create_task(self._async_stop.wait())
                wake_task = asyncio.create_task(self._async_wakeup.wait())
                try:
                    _done, pending = await asyncio.wait(
                        {stop_task, wake_task},
                        timeout=poll_interval,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for t in pending:
                        t.cancel()
                    if pending:
                        await asyncio.gather(*pending, return_exceptions=True)
                except asyncio.CancelledError:
                    for t in (stop_task, wake_task):
                        t.cancel()
                    raise
        except Exception as exc:
            log.warning("MQTT worker exited (%s): %s", type(exc).__name__, exc)
            with self._state_lock:
                self._last_error = f"{type(exc).__name__}: {exc}"
        finally:
            await self._close_persistent_client()
            self._async_stop = None
            self._async_wakeup = None
            self._api_lock = None
            with self._state_lock:
                self._running = False
                self._connected = False

    def _run_worker(self, mqtt_cfg: dict[str, Any]) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            loop.run_until_complete(self._async_worker(mqtt_cfg))
        finally:
            self._loop = None
            loop.close()

    def _publish_with_active_client(self, topic: str, payload: str, retain: bool = False) -> None:
        client = self._mqtt_client
        if client is not None:
            client.publish(topic, payload, qos=1, retain=retain)

    async def poll_and_publish_once(
        self,
        client_cls: Any = None,
        mqtt_publish_fn: Callable[[str, str, bool], None] | None = None,
        force_discovery: bool = False,
    ) -> dict[str, Any]:
        """Fetch live Charge Amps state/settings and publish HA discovery + state JSON."""
        cfg = self._cfg_getter()
        key = self._key_getter()
        conn = cfg.get_connection_config(key)
        mqtt_cfg = cfg.get_mqtt_config(key)
        if not conn.get("is_configured"):
            return {"ok": False, "error": "Charge Amps API not configured."}

        publish = mqtt_publish_fn or self._publish_with_active_client
        base_topic = mqtt_cfg["base_topic"]
        disc_prefix = mqtt_cfg["discovery_prefix"]
        price_kwh = cfg.get_effective_price_kwh()
        price_history = cfg.get_price_history()
        rfid_aliases = cfg.get_rfid_aliases()
        lang_code = normalize_language(cfg.get_language() or DEFAULT_LANGUAGE)
        telemetry_store = self._telemetry_store_getter() if self._telemetry_store_getter else None

        publish_discovery = force_discovery or not self._discovery_published
        total_entities = 0
        published_states: dict[str, dict[str, Any]] = {}

        for attempt in range(2):
            total_entities = 0
            published_states = {}
            try:
                async with self._acquire_client(conn, client_cls=client_cls) as api_client:
                    charge_points = await api_client.get_chargepoints() or []
                    for cp in charge_points:
                        cp_id = str(cp.id)
                        cp_slug = _sanitize_id(cp_id)
                        with self._state_lock:
                            self._slug_to_cp_id[cp_slug] = cp_id
                            self._station_read_only[cp_id] = bool(getattr(cp, "owner_read_only", False))

                        cp_status = None
                        try:
                            cp_status = await api_client.get_chargepoint_status(cp_id)
                            if telemetry_store is not None:
                                telemetry_store.record_chargepoint_status(cp_id, cp.name or cp_id, cp_status)
                        except ClientResponseError as exc:
                            if exc.status == 401 and attempt == 0 and self._using_persistent_loop(client_cls):
                                raise
                            log.debug("MQTT status fetch failed for %s (%s)", cp_id, type(exc).__name__)
                        except Exception as exc:
                            log.debug("MQTT status fetch failed for %s (%s)", cp_id, type(exc).__name__)

                        cp_settings = None
                        c_settings_map: dict[int, Any] = {}
                        used_expand = False
                        with self._state_lock:
                            has_inst_cache = cp_id in self._installation_current_station
                            cached_cp_inst = self._installation_current_station.get(cp_id)
                        get_cp_fn = getattr(api_client, "get_chargepoint", None)
                        if has_inst_cache and inspect.iscoroutinefunction(get_cp_fn):
                            try:
                                expanded_cp = await get_cp_fn(cp_id, expand="settings")
                                exp_settings = getattr(expanded_cp, "settings", None)
                                if isinstance(exp_settings, ChargePointSettings):
                                    cp_settings = ChargePointSettings(
                                        id=exp_settings.id or cp_id,
                                        dimmer=exp_settings.dimmer,
                                        down_light=bool(exp_settings.down_light),
                                        max_current=exp_settings.max_current,
                                        installation_current=cached_cp_inst,
                                    )
                                    d_norm = _normalize_dimmer(getattr(cp_settings, "dimmer", "Off"))
                                    if d_norm != "Off":
                                        with self._state_lock:
                                            self._last_led_level[cp_id] = d_norm
                                    for exp_conn in getattr(expanded_cp, "connectors", None) or []:
                                        exp_cid = int(getattr(exp_conn, "connector_id", 1) or 1)
                                        exp_cs = getattr(exp_conn, "settings", None)
                                        if isinstance(exp_cs, ChargePointConnectorSettings):
                                            with self._state_lock:
                                                cached_c_inst = self._installation_current_connector.get((cp_id, exp_cid))
                                            c_settings_map[exp_cid] = ChargePointConnectorSettings(
                                                charge_point_id=exp_cs.charge_point_id or cp_id,
                                                connector_id=exp_cs.connector_id,
                                                mode=exp_cs.mode,
                                                rfid_lock=exp_cs.rfid_lock,
                                                cable_lock=exp_cs.cable_lock,
                                                max_current=exp_cs.max_current,
                                                installation_current=cached_c_inst,
                                            )
                                    used_expand = True
                            except ClientResponseError as exc:
                                if exc.status == 401 and attempt == 0 and self._using_persistent_loop(client_cls):
                                    raise
                                log.debug(
                                    "MQTT expand=settings fetch failed for %s (%s); falling back to /settings",
                                    cp_id,
                                    type(exc).__name__,
                                )
                            except Exception as exc:
                                log.debug(
                                    "MQTT expand=settings fetch failed for %s (%s); falling back to /settings",
                                    cp_id,
                                    type(exc).__name__,
                                )

                        if not used_expand:
                            try:
                                cp_settings = await api_client.get_chargepoint_settings(cp_id)
                                if cp_settings is not None:
                                    d_norm = _normalize_dimmer(getattr(cp_settings, "dimmer", "Off"))
                                    with self._state_lock:
                                        self._installation_current_station[cp_id] = getattr(
                                            cp_settings, "installation_current", None
                                        )
                                        if d_norm != "Off":
                                            self._last_led_level[cp_id] = d_norm
                            except ClientResponseError as exc:
                                if exc.status == 401 and attempt == 0 and self._using_persistent_loop(client_cls):
                                    raise
                                log.debug("MQTT settings fetch failed for %s (%s)", cp_id, type(exc).__name__)
                            except Exception as exc:
                                log.debug("MQTT settings fetch failed for %s (%s)", cp_id, type(exc).__name__)

                        if cp_settings is None:
                            with self._state_lock:
                                cp_settings = self._cached_station_settings.get(cp_id)

                        for c in getattr(cp, "connectors", None) or []:
                            cid = int(getattr(c, "connector_id", 1) or 1)
                            if cid not in c_settings_map:
                                try:
                                    fetched_cs = await api_client.get_chargepoint_connector_settings(cp_id, cid)
                                    if fetched_cs is not None:
                                        c_settings_map[cid] = fetched_cs
                                        with self._state_lock:
                                            self._installation_current_connector[(cp_id, cid)] = getattr(
                                                fetched_cs, "installation_current", None
                                            )
                                except ClientResponseError as exc:
                                    if exc.status == 401 and attempt == 0 and self._using_persistent_loop(client_cls):
                                        raise
                                    log.debug(
                                        "MQTT connector settings fetch failed for %s/%d (%s)",
                                        cp_id,
                                        cid,
                                        type(exc).__name__,
                                    )
                                except Exception as exc:
                                    log.debug(
                                        "MQTT connector settings fetch failed for %s/%d (%s)",
                                        cp_id,
                                        cid,
                                        type(exc).__name__,
                                    )
                            if cid not in c_settings_map or c_settings_map[cid] is None:
                                with self._state_lock:
                                    cached_cs = self._cached_connector_settings.get((cp_id, cid))
                                if cached_cs is not None:
                                    c_settings_map[cid] = cached_cs

                        override_map: dict[int, bool] = {}
                        try:
                            ovrs = await api_client.get_chargepoint_override_statuses(cp_id)
                            for ov in ovrs or []:
                                override_map[int(ov.connector_id)] = bool(
                                    ov.overridden if hasattr(ov, "overridden") else getattr(ov, "is_overriden", False)
                                )
                        except ClientResponseError as exc:
                            if exc.status == 401 and attempt == 0 and self._using_persistent_loop(client_cls):
                                raise
                            log.debug("MQTT override fetch failed for %s (%s)", cp_id, type(exc).__name__)
                        except Exception as exc:
                            log.debug("MQTT override fetch failed for %s (%s)", cp_id, type(exc).__name__)

                        schedules = []
                        try:
                            schedules = await api_client.get_chargepoint_schedules(cp_id) or []
                        except ClientResponseError as exc:
                            if exc.status == 401 and attempt == 0 and self._using_persistent_loop(client_cls):
                                raise
                            log.debug("MQTT schedules fetch failed for %s (%s)", cp_id, type(exc).__name__)
                        except Exception as exc:
                            log.debug("MQTT schedules fetch failed for %s (%s)", cp_id, type(exc).__name__)

                        # Smart cloud session fetch (on first poll, force_discovery, session change, or >= 5 min)
                        curr_markers: dict[int, tuple[str | None, bool]] = {}
                        for cs_item in (getattr(cp_status, "connector_statuses", None) or []):
                            cid_m = int(getattr(cs_item, "connector_id", 1) or 1)
                            sid_m = getattr(cs_item, "session_id", None)
                            st_m = str(getattr(cs_item, "status", "") or "").strip().lower()
                            curr_markers[cid_m] = (str(sid_m) if sid_m is not None else None, st_m == "charging")

                        with self._state_lock:
                            prev_markers = self._last_seen_session_markers.get(cp_id)
                            last_sess_ts = self._last_sessions_fetch_mono.get(cp_id, 0.0)
                            cloud_sessions = list(self._cached_cloud_sessions.get(cp_id, []))
                            prev_conn_states = {
                                cid_k: dict(val_k)
                                for (cp_k, cid_k), val_k in self._cached_connector_state.items()
                                if cp_k == cp_id
                            }

                        now_mono = time.monotonic()
                        marker_changed = bool(curr_markers) and (prev_markers is None or curr_markers != prev_markers)
                        should_fetch_sessions = (
                            force_discovery
                            or last_sess_ts <= 0.0
                            or marker_changed
                            or (now_mono - last_sess_ts) >= SESSIONS_REFRESH_INTERVAL_S
                        )
                        if should_fetch_sessions:
                            try:
                                now_utc = datetime.now(timezone.utc)
                                fetched_sessions = await api_client.get_chargingsessions(
                                    cp_id,
                                    start_time=now_utc - timedelta(days=90),
                                    end_time=now_utc + timedelta(minutes=5),
                                )
                                if fetched_sessions is not None:
                                    cloud_sessions = list(fetched_sessions)
                                    with self._state_lock:
                                        self._cached_cloud_sessions[cp_id] = cloud_sessions
                                        self._last_sessions_fetch_mono[cp_id] = now_mono
                                        if curr_markers:
                                            self._last_seen_session_markers[cp_id] = curr_markers
                            except ClientResponseError as exc:
                                if exc.status == 401 and attempt == 0 and self._using_persistent_loop(client_cls):
                                    raise
                                log.debug("MQTT sessions fetch failed for %s (%s)", cp_id, type(exc).__name__)
                            except Exception as exc:
                                log.debug("MQTT sessions fetch failed for %s (%s)", cp_id, type(exc).__name__)

                        station_state_candidate, conn_states_candidate = build_state_payloads(
                            cp=cp,
                            cp_status=cp_status,
                            cp_settings=cp_settings,
                            connector_settings_map=c_settings_map,
                            override_map=override_map,
                            schedules=schedules,
                            price_kwh=price_kwh,
                            price_history=price_history,
                            cloud_sessions=cloud_sessions,
                            rfid_aliases=rfid_aliases,
                            previous_connector_states=prev_conn_states,
                            lang=lang_code,
                        )
                        rfid_entries, rfid_states = build_rfid_month_payloads(
                            cloud_sessions=cloud_sessions,
                            rfid_aliases=rfid_aliases,
                            price_kwh=price_kwh,
                            price_history=price_history,
                            connector_states=conn_states_candidate if cp_status is not None else prev_conn_states,
                        )
                        rfid_sig = tuple(rfid_entries)
                        schedule_sig = tuple(
                            sorted(
                                (int(getattr(sc, "id", 0) or 0), str(getattr(sc, "name", "") or ""))
                                for sc in schedules
                            )
                        )
                        with self._state_lock:
                            rfid_changed = rfid_sig != self._known_rfid_signatures.get(cp_id)
                            self._known_rfid_signatures[cp_id] = rfid_sig
                            self._known_rfid_entries[cp_id] = list(rfid_entries)
                            selected_raw = self._selected_remote_start_rfid.get(cp_id)
                            schedule_changed = schedule_sig != self._known_schedule_signatures.get(cp_id)
                            self._known_schedule_signatures[cp_id] = schedule_sig
                            for sc in schedules:
                                self._cached_schedules[(cp_id, int(getattr(sc, "id", 0) or 0))] = sc

                        selected_label = (
                            dict(rfid_entries).get(selected_raw)
                            or _format_rfid_label(selected_raw, rfid_aliases)
                            or "None"
                        )
                        station_state_candidate["remote_start_rfid"] = selected_label

                        disc_msgs = build_discovery_messages(
                            cp=cp,
                            cp_settings=cp_settings,
                            connector_settings_map=c_settings_map,
                            base_topic=base_topic,
                            discovery_prefix=disc_prefix,
                            has_price=True,
                            rfid_entries=rfid_entries,
                            schedules=schedules,
                        )
                        total_entities += len(disc_msgs)
                        if publish_discovery or rfid_changed or schedule_changed:
                            for disc_topic, disc_payload in disc_msgs:
                                publish(disc_topic, json.dumps(disc_payload, separators=(",", ":")), True)

                        if cp_status is None:
                            with self._state_lock:
                                cached_station = self._cached_station_state.get(cp_id)
                            if cached_station is not None:
                                log.warning(
                                    "Skipping MQTT state publish for %s after transient status fetch failure to preserve HA energy statistics",
                                    cp_id,
                                )
                                published_states[cp_id] = dict(cached_station)
                                continue

                        station_state, conn_states = station_state_candidate, conn_states_candidate
                        with self._state_lock:
                            if cp_settings is not None:
                                self._cached_station_settings[cp_id] = cp_settings
                            for cid_key, c_set_val in c_settings_map.items():
                                if c_set_val is not None:
                                    self._cached_connector_settings[(cp_id, cid_key)] = c_set_val
                            self._cached_station_state[cp_id] = dict(station_state)
                            if cp_status is not None:
                                for cid_key, c_state_val in conn_states.items():
                                    self._cached_connector_state[(cp_id, cid_key)] = dict(c_state_val)

                        publish(
                            f"{base_topic}/{cp_slug}/state",
                            json.dumps(station_state, separators=(",", ":")),
                            True,
                        )
                        published_states[cp_id] = station_state
                        if cp_status is not None:
                            for cid, c_state in conn_states.items():
                                publish(
                                    f"{base_topic}/{cp_slug}/connector/{cid}/state",
                                    json.dumps(c_state, separators=(",", ":")),
                                    True,
                                )
                        for rfid_slug, r_state in rfid_states.items():
                            publish(
                                f"{base_topic}/{cp_slug}/rfid/{rfid_slug}/state",
                                json.dumps(r_state, separators=(",", ":")),
                                True,
                            )
                        for sc in schedules:
                            sc_id = int(getattr(sc, "id", 0) or 0)
                            publish(
                                f"{base_topic}/{cp_slug}/schedule/{sc_id}/state",
                                json.dumps(_build_schedule_payload(sc), separators=(",", ":")),
                                True,
                            )
                break
            except ClientResponseError as exc:
                if exc.status == 401 and attempt == 0 and self._using_persistent_loop(client_cls):
                    log.info("Charge Amps session returned HTTP 401 during poll; re-authenticating and retrying once")
                    continue
                raise

        with self._state_lock:
            self._discovery_published = True
            self._chargepoints_count = len(published_states)
            self._entities_count = total_entities
            self._last_sync = datetime.now(timezone.utc).isoformat(timespec="seconds")
            self._last_sync_mono = time.monotonic()
            self._last_error = None

        return {
            "ok": True,
            "chargepoints": len(published_states),
            "entities": total_entities,
            "states": published_states,
        }

    async def handle_command_async(
        self,
        topic: str,
        payload: str,
        client_cls: Any = None,
        mqtt_publish_fn: Callable[[str, str, bool], None] | None = None,
    ) -> bool:
        """Handle an incoming Home Assistant MQTT command and refresh state."""
        cfg = self._cfg_getter()
        key = self._key_getter()
        conn = cfg.get_connection_config(key)
        mqtt_cfg = cfg.get_mqtt_config(key)
        if not conn.get("is_configured"):
            return False

        base_topic = mqtt_cfg["base_topic"].strip("/")
        if not topic.startswith(base_topic + "/"):
            return False
        suffix = topic[len(base_topic):]

        station_match = _CMD_STATION_RE.match(suffix)
        conn_match = _CMD_CONNECTOR_RE.match(suffix)
        sched_match = _CMD_SCHEDULE_RE.match(suffix)
        if not station_match and not conn_match and not sched_match:
            return False

        publish = mqtt_publish_fn or self._publish_with_active_client
        if station_match:
            cp_slug = station_match.group(1)
        elif conn_match:
            cp_slug = conn_match.group(1)
        else:
            assert sched_match is not None
            cp_slug = sched_match.group(1)

        with self._state_lock:
            cp_id = self._slug_to_cp_id.get(cp_slug)

        def _resolve_rfid_tag(raw_value: str, target_cp_id: str) -> tuple[str | None, str]:
            val = str(raw_value or "").strip()
            if not val or val.lower() in ("none", "-"):
                return None, "None"
            aliases_cfg = cfg.get_rfid_aliases() or {}
            with self._state_lock:
                known_entries = list(self._known_rfid_entries.get(target_cp_id, []))
            for tag_u, label in known_entries:
                if val.lower() == label.lower() or val.upper() == tag_u.upper():
                    return tag_u.upper(), label
            for tag_k, alias_v in aliases_cfg.items():
                if val.lower() == str(alias_v).strip().lower() or val.upper() == str(tag_k).strip().upper():
                    clean_k = str(tag_k).strip().upper()
                    return clean_k, str(alias_v).strip()
            return val.upper(), val.upper()

        handled = False
        immediate_published = False
        needs_followup_poll = False

        for attempt in range(2):
            handled = False
            immediate_published = False
            needs_followup_poll = False
            try:
                async with self._acquire_client(conn, client_cls=client_cls) as api_client:
                    if not cp_id:
                        for cp in await api_client.get_chargepoints() or []:
                            slug = _sanitize_id(cp.id)
                            with self._state_lock:
                                self._slug_to_cp_id[slug] = str(cp.id)
                                self._station_read_only[str(cp.id)] = bool(getattr(cp, "owner_read_only", False))
                            if slug == cp_slug:
                                cp_id = str(cp.id)
                    if not cp_id:
                        log.warning("MQTT command ignored: unknown chargepoint slug=%s", cp_slug)
                        return False
                    with self._state_lock:
                        is_ro = self._station_read_only.get(cp_id, False)
                    if is_ro:
                        log.warning("MQTT command ignored: chargepoint=%s is owner_read_only", cp_id)
                        return False

                    if station_match:
                        action = station_match.group(2)
                        if action == "remote_start_rfid":
                            tag_raw, display_label = _resolve_rfid_tag(payload, cp_id)
                            with self._state_lock:
                                self._selected_remote_start_rfid[cp_id] = tag_raw
                                cached_state = self._cached_station_state.get(cp_id)
                                patched_state = dict(cached_state) if cached_state is not None else None
                                if patched_state is not None:
                                    patched_state["remote_start_rfid"] = display_label
                                    self._cached_station_state[cp_id] = dict(patched_state)
                            if patched_state is not None:
                                publish(
                                    f"{base_topic}/{cp_slug}/state",
                                    json.dumps(patched_state, separators=(",", ":")),
                                    True,
                                )
                            immediate_published = True
                            handled = True
                            log.info(
                                "MQTT command executed: remote_start_rfid=%s on chargepoint=%s",
                                display_label,
                                cp_id,
                            )
                        elif action == "reboot":
                            await api_client.reboot(cp_id)
                            log.info("MQTT command executed: reboot chargepoint=%s", cp_id)
                            handled = True
                            needs_followup_poll = True
                        elif action in ("downlight", "dimmer", "led_ring/state", "led_ring/brightness", "max_current"):
                            with self._state_lock:
                                current = self._cached_station_settings.get(cp_id)
                            if current is None:
                                current = await api_client.get_chargepoint_settings(cp_id)
                                if current is not None:
                                    with self._state_lock:
                                        self._cached_station_settings[cp_id] = current
                            dimmer = _normalize_dimmer(getattr(current, "dimmer", "Off"))
                            down_light = bool(getattr(current, "down_light", False))
                            max_cur = getattr(current, "max_current", None)
                            inst_cur = getattr(current, "installation_current", None)

                            if action == "downlight":
                                parsed = _parse_bool_payload(payload)
                                if parsed is not None:
                                    down_light = parsed
                                    handled = True
                            elif action == "dimmer":
                                cand = _normalize_dimmer(payload)
                                if payload.strip().lower() in {d.lower() for d in DIMMER_VALUES}:
                                    dimmer = cand
                                    if dimmer != "Off":
                                        with self._state_lock:
                                            self._last_led_level[cp_id] = dimmer
                                    handled = True
                            elif action == "led_ring/state":
                                parsed = _parse_bool_payload(payload)
                                if parsed is False:
                                    if dimmer != "Off":
                                        with self._state_lock:
                                            self._last_led_level[cp_id] = dimmer
                                    dimmer = "Off"
                                    handled = True
                                elif parsed is True:
                                    with self._state_lock:
                                        dimmer = self._last_led_level.get(cp_id, "Medium")
                                    handled = True
                            elif action == "led_ring/brightness":
                                try:
                                    level = max(0, min(3, int(round(float(payload)))))
                                    dimmer = BRIGHTNESS_TO_DIMMER[level]
                                    if dimmer != "Off":
                                        with self._state_lock:
                                            self._last_led_level[cp_id] = dimmer
                                    handled = True
                                except (TypeError, ValueError):
                                    handled = False
                            elif action == "max_current":
                                try:
                                    val = float(payload.replace(",", "."))
                                    max_limit = float(inst_cur or 32)
                                    max_cur = round(max(6.0, min(max_limit, val)), 1)
                                    handled = True
                                except (TypeError, ValueError):
                                    handled = False

                            if handled:
                                updated = ChargePointSettings(
                                    id=cp_id,
                                    dimmer=dimmer,
                                    down_light=down_light,
                                    max_current=max_cur,
                                )
                                await api_client.set_chargepoint_settings(updated)
                                brightness = DIMMER_TO_BRIGHTNESS.get(dimmer, 0)
                                with self._state_lock:
                                    self._cached_station_settings[cp_id] = ChargePointSettings(
                                        id=cp_id,
                                        dimmer=dimmer,
                                        down_light=down_light,
                                        max_current=max_cur,
                                        installation_current=inst_cur,
                                    )
                                    cached_state = self._cached_station_state.get(cp_id)
                                    patched_state = dict(cached_state) if cached_state is not None else None
                                    if patched_state is not None:
                                        patched_state["down_light"] = "ON" if down_light else "OFF"
                                        patched_state["dimmer"] = dimmer
                                        patched_state["led_ring_brightness"] = brightness
                                        patched_state["led_ring_state"] = "ON" if brightness > 0 else "OFF"
                                        patched_state["max_current"] = (
                                            round(float(max_cur), 1) if max_cur is not None else None
                                        )
                                        self._cached_station_state[cp_id] = dict(patched_state)
                                if patched_state is not None:
                                    publish(
                                        f"{base_topic}/{cp_slug}/state",
                                        json.dumps(patched_state, separators=(",", ":")),
                                        True,
                                    )
                                    immediate_published = True
                                log.info(
                                    "MQTT command executed: %s=%s on chargepoint=%s",
                                    action,
                                    payload,
                                    cp_id,
                                )
                    elif sched_match:
                        sched_id = int(sched_match.group(2))
                        parsed = _parse_bool_payload(payload)
                        if parsed is None:
                            return False
                        with self._state_lock:
                            current_sc = self._cached_schedules.get((cp_id, sched_id))
                        if current_sc is None:
                            current_sc = await api_client.get_chargepoint_schedule(cp_id, sched_id)
                        if current_sc is None:
                            return False
                        updated_sc = ChargePointSchedule(
                            id=int(getattr(current_sc, "id", sched_id)),
                            chargePointId=str(getattr(current_sc, "chargePointId", cp_id) or cp_id),
                            name=str(getattr(current_sc, "name", "") or f"Schedule {sched_id}"),
                            active=parsed,
                            startHours=int(getattr(current_sc, "startHours", 0) or 0),
                            startMinutes=int(getattr(current_sc, "startMinutes", 0) or 0),
                            endHours=int(getattr(current_sc, "endHours", 0) or 0),
                            endMinutes=int(getattr(current_sc, "endMinutes", 0) or 0),
                            timeZone=str(getattr(current_sc, "timeZone", "") or "UTC"),
                            monday=bool(getattr(current_sc, "monday", False)),
                            tuesday=bool(getattr(current_sc, "tuesday", False)),
                            wednesday=bool(getattr(current_sc, "wednesday", False)),
                            thursday=bool(getattr(current_sc, "thursday", False)),
                            friday=bool(getattr(current_sc, "friday", False)),
                            saturday=bool(getattr(current_sc, "saturday", False)),
                            sunday=bool(getattr(current_sc, "sunday", False)),
                            connectorIdList=str(getattr(current_sc, "connectorIdList", "") or ""),
                        )
                        await api_client.update_schedule(cp_id, updated_sc)
                        with self._state_lock:
                            self._cached_schedules[(cp_id, sched_id)] = updated_sc
                        publish(
                            f"{base_topic}/{cp_slug}/schedule/{sched_id}/state",
                            json.dumps(_build_schedule_payload(updated_sc), separators=(",", ":")),
                            True,
                        )
                        immediate_published = True
                        handled = True
                        log.info(
                            "MQTT command executed: schedule %s/%d active=%s",
                            cp_id,
                            sched_id,
                            parsed,
                        )
                    elif conn_match:
                        cid = int(conn_match.group(2))
                        action = conn_match.group(3)
                        if action == "remote_start":
                            payload_clean = str(payload or "").strip()
                            if payload_clean and payload_clean.upper() != "PRESS":
                                chosen_rfid, _ = _resolve_rfid_tag(payload_clean, cp_id)
                            else:
                                with self._state_lock:
                                    chosen_rfid = self._selected_remote_start_rfid.get(cp_id)
                            auth = _build_start_auth(
                                chosen_rfid,
                                f"ha-mqtt-{int(datetime.now(timezone.utc).timestamp())}",
                            )
                            await api_client.remote_start(cp_id, cid, auth)
                            log.info("MQTT command executed: remote_start %s/%d", cp_id, cid)
                            handled = True
                            needs_followup_poll = True
                        elif action == "remote_stop":
                            await api_client.remote_stop(cp_id, cid)
                            log.info("MQTT command executed: remote_stop %s/%d", cp_id, cid)
                            handled = True
                            needs_followup_poll = True
                        elif action == "schedule_override":
                            await api_client.set_chargepoint_schedule_override(cp_id, cid)
                            with self._state_lock:
                                cached_c = self._cached_connector_state.get((cp_id, cid))
                                patched_c = dict(cached_c) if cached_c is not None else None
                                if patched_c is not None:
                                    patched_c["schedule_overridden"] = "ON"
                                    self._cached_connector_state[(cp_id, cid)] = dict(patched_c)
                            if patched_c is not None:
                                publish(
                                    f"{base_topic}/{cp_slug}/connector/{cid}/state",
                                    json.dumps(patched_c, separators=(",", ":")),
                                    True,
                                )
                                immediate_published = True
                            log.info("MQTT command executed: schedule_override %s/%d", cp_id, cid)
                            handled = True
                        elif action in ("mode", "enabled", "rfid_lock", "cable_lock", "max_current"):
                            with self._state_lock:
                                current = self._cached_connector_settings.get((cp_id, cid))
                            if current is None:
                                current = await api_client.get_chargepoint_connector_settings(cp_id, cid)
                                if current is not None:
                                    with self._state_lock:
                                        self._cached_connector_settings[(cp_id, cid)] = current
                            mode = _normalize_mode(getattr(current, "mode", "Off"))
                            rfid_lock = bool(getattr(current, "rfid_lock", False))
                            cable_lock = bool(getattr(current, "cable_lock", False))
                            max_cur = getattr(current, "max_current", None)
                            inst_cur = getattr(current, "installation_current", None)

                            if action == "mode":
                                if payload.strip().lower() in ("off", "on", "schedule", "scheduled"):
                                    mode = _normalize_mode(payload)
                                    handled = True
                            elif action == "enabled":
                                parsed = _parse_bool_payload(payload)
                                if parsed is not None:
                                    mode = "On" if parsed else "Off"
                                    handled = True
                            elif action == "rfid_lock":
                                parsed = _parse_bool_payload(payload)
                                if parsed is not None:
                                    rfid_lock = parsed
                                    handled = True
                            elif action == "cable_lock":
                                parsed = _parse_bool_payload(payload)
                                if parsed is not None:
                                    cable_lock = parsed
                                    handled = True
                            elif action == "max_current":
                                try:
                                    val = float(payload.replace(",", "."))
                                    max_limit = float(inst_cur or 32)
                                    max_cur = round(max(6.0, min(max_limit, val)), 1)
                                    handled = True
                                except (TypeError, ValueError):
                                    handled = False

                            if handled:
                                updated = ChargePointConnectorSettings(
                                    charge_point_id=cp_id,
                                    connector_id=cid,
                                    mode=mode,
                                    rfid_lock=rfid_lock,
                                    cable_lock=cable_lock,
                                    max_current=max_cur,
                                )
                                await api_client.set_chargepoint_connector_settings(updated)
                                with self._state_lock:
                                    self._cached_connector_settings[(cp_id, cid)] = ChargePointConnectorSettings(
                                        charge_point_id=cp_id,
                                        connector_id=cid,
                                        mode=mode,
                                        rfid_lock=rfid_lock,
                                        cable_lock=cable_lock,
                                        max_current=max_cur,
                                        installation_current=inst_cur,
                                    )
                                    cached_c = self._cached_connector_state.get((cp_id, cid))
                                    patched_c = dict(cached_c) if cached_c is not None else None
                                    if patched_c is not None:
                                        patched_c["mode"] = mode
                                        patched_c["enabled"] = "ON" if mode == "On" else "OFF"
                                        patched_c["rfid_lock"] = "ON" if rfid_lock else "OFF"
                                        patched_c["cable_lock"] = "ON" if cable_lock else "OFF"
                                        patched_c["max_current"] = (
                                            round(float(max_cur), 1) if max_cur is not None else None
                                        )
                                        self._cached_connector_state[(cp_id, cid)] = dict(patched_c)
                                if patched_c is not None:
                                    publish(
                                        f"{base_topic}/{cp_slug}/connector/{cid}/state",
                                        json.dumps(patched_c, separators=(",", ":")),
                                        True,
                                    )
                                    immediate_published = True
                                log.info(
                                    "MQTT command executed: %s=%s on %s/%d",
                                    action,
                                    payload,
                                    cp_id,
                                    cid,
                                )
                break
            except ClientResponseError as exc:
                if exc.status == 401 and attempt == 0 and self._using_persistent_loop(client_cls):
                    log.info("Charge Amps session returned HTTP 401 during command; re-authenticating and retrying once")
                    continue
                raise

        if handled and not immediate_published:
            on_worker_loop = (
                self._loop is not None
                and asyncio.get_running_loop() is self._loop
                and client_cls is None
                and mqtt_publish_fn is None
            )
            if needs_followup_poll and on_worker_loop:
                self._signal_wakeup()
            else:
                await self.poll_and_publish_once(
                    client_cls=client_cls,
                    mqtt_publish_fn=mqtt_publish_fn,
                )
        return handled
