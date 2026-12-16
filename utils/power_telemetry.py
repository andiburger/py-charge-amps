"""Charging session power curve telemetry recorder and cloud-session merger.

Captures real-time kW (and per-phase L1/L2/L3) measurements from Charge Amps
connector status updates while a charging session is active, persists bounded
time-series curves atomically alongside `cfg.ini` (`power_telemetry.json`),
and merges them with Charge Amps Cloud `ChargingSession` history.
"""

import asyncio
from datetime import datetime, timezone
import json
import os
import sys
import threading
from typing import Any

from ciso8601 import parse_datetime

from utils.logging_setup import get_logger
from utils.utils import atomic_write_text, resolve_config_paths

log = get_logger("telemetry")

ACTIVE_CONNECTOR_STATES = frozenset({
    "charging",
    "suspendedev",
    "suspendedevse",
    "preparing",
    "finishing",
})
MIN_SAMPLE_INTERVAL_S = 10
MAX_POINTS_PER_SESSION = 720
MAX_STORED_SESSIONS = 40
ACTIVE_POLL_INTERVAL_S = 45
IDLE_POLL_INTERVAL_S = 180

_TELEMETRY_LOCK = threading.RLock()
_POLLER_STARTED = False
_POLLER_LOCK = threading.Lock()


def resolve_telemetry_path(cfg_path: str | None = None) -> str:
    """Resolve persistent path for `power_telemetry.json` alongside `cfg.ini`."""
    explicit = (os.getenv("TELEMETRY_PATH") or "").strip()
    if explicit:
        return explicit
    if not cfg_path:
        _, cfg_path = resolve_config_paths()
    return os.path.join(os.path.dirname(os.path.abspath(cfg_path)), "power_telemetry.json")


def _ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _to_utc_iso(dt: datetime | None) -> str | None:
    aware = _ensure_utc(dt)
    return aware.isoformat(timespec="seconds") if aware is not None else None


def _parse_utc_ts(iso_str: str | None) -> float | None:
    if not iso_str:
        return None
    try:
        dt = parse_datetime(str(iso_str))
    except ValueError:
        return None
    if dt is None:
        return None
    return _ensure_utc(dt).timestamp()


def extract_connector_power_metrics(connector_status: Any) -> dict[str, Any]:
    """Extract total & per-phase power (kW), active phases, and session kWh from a connector status."""
    status_raw = str(getattr(connector_status, "status", None) or "Unknown").strip()
    measurements = getattr(connector_status, "measurements", None) or []

    phase_kw = {"L1": 0.0, "L2": 0.0, "L3": 0.0}
    total_w = 0.0
    phases_active = 0

    for idx, m in enumerate(measurements):
        current = max(0.0, float(getattr(m, "current", 0.0) or 0.0))
        voltage = max(0.0, float(getattr(m, "voltage", 0.0) or 0.0))
        watts = current * voltage
        total_w += watts
        if current > 0.1:
            phases_active += 1

        raw_phase = str(getattr(m, "phase", "") or "").strip().upper()
        if raw_phase in ("L1", "1", "L1-N"):
            phase_kw["L1"] += watts / 1000.0
        elif raw_phase in ("L2", "2", "L2-N"):
            phase_kw["L2"] += watts / 1000.0
        elif raw_phase in ("L3", "3", "L3-N"):
            phase_kw["L3"] += watts / 1000.0
        elif idx < 3:
            phase_kw[f"L{idx + 1}"] += watts / 1000.0

    power_kw = round(total_w / 1000.0, 3)
    session_kwh = round(
        max(0.0, float(getattr(connector_status, "total_consumption_kwh", 0.0) or 0.0)),
        3,
    )
    status_norm = status_raw.lower()
    is_active = status_norm in ACTIVE_CONNECTOR_STATES or power_kw > 0.05

    raw_sid = getattr(connector_status, "session_id", None)
    session_id = str(raw_sid).strip() if raw_sid is not None and str(raw_sid).strip() else None

    return {
        "connector_id": int(getattr(connector_status, "connector_id", 1) or 1),
        "status": status_raw,
        "power_kw": power_kw,
        "l1_kw": round(phase_kw["L1"], 3),
        "l2_kw": round(phase_kw["L2"], 3),
        "l3_kw": round(phase_kw["L3"], 3),
        "phases": phases_active,
        "session_kwh": session_kwh,
        "is_active": is_active,
        "session_id": session_id,
        "start_time": _ensure_utc(getattr(connector_status, "start_time", None)),
        "end_time": _ensure_utc(getattr(connector_status, "end_time", None)),
    }


def _downsample_points(points: list[dict[str, Any]], max_points: int = MAX_POINTS_PER_SESSION) -> list[dict[str, Any]]:
    """Compact an oversized point buffer while preserving start, global peak, and latest readings."""
    if len(points) <= max_points:
        return points
    peak_idx = max(range(len(points)), key=lambda i: float(points[i].get("kw", 0.0)))
    keep: list[dict[str, Any]] = [points[0]]
    for i in range(1, len(points) - 1):
        if i == peak_idx or i % 2 == 1:
            keep.append(points[i])
    keep.append(points[-1])
    return keep[-max_points:]


class PowerTelemetryStore:
    """Thread-safe persistent store for charging session power curves."""

    def __init__(self, path: str | None = None):
        self.path = path or resolve_telemetry_path()

    def _load(self) -> list[dict[str, Any]]:
        if not os.path.exists(self.path):
            return []
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            sessions = data.get("sessions", []) if isinstance(data, dict) else []
            return sessions if isinstance(sessions, list) else []
        except (OSError, ValueError, TypeError) as exc:
            log.warning("Telemetry file %s unreadable (%s); starting fresh", self.path, type(exc).__name__)
            return []

    def _save(self, sessions: list[dict[str, Any]]) -> None:
        # Keep all active sessions plus newest completed sessions up to MAX_STORED_SESSIONS
        active = [s for s in sessions if s.get("active")]
        completed = [s for s in sessions if not s.get("active")]
        completed.sort(key=lambda s: _parse_utc_ts(s.get("start_time")) or 0.0, reverse=True)
        budget = max(0, MAX_STORED_SESSIONS - len(active))
        trimmed = active + completed[:budget]
        trimmed.sort(key=lambda s: _parse_utc_ts(s.get("start_time")) or 0.0)
        payload = json.dumps({"version": 1, "sessions": trimmed}, separators=(",", ":"))
        atomic_write_text(self.path, payload, mode=0o600)

    def record_chargepoint_status(
        self,
        charge_point_id: str,
        charge_point_name: str,
        cp_status: Any,
        now: datetime | None = None,
    ) -> bool:
        """Record a live `ChargePointStatus` snapshot. Returns True if any connector is active."""
        sample_dt = _ensure_utc(now) or datetime.now(timezone.utc)
        now_iso = sample_dt.isoformat(timespec="seconds")
        now_ts = sample_dt.timestamp()
        cp_id = str(charge_point_id)
        any_active = False

        with _TELEMETRY_LOCK:
            sessions = self._load()
            dirty = False

            for cs in getattr(cp_status, "connector_statuses", None) or []:
                m = extract_connector_power_metrics(cs)
                conn_id = m["connector_id"]

                existing = next(
                    (
                        s for s in reversed(sessions)
                        if s.get("active")
                        and str(s.get("charge_point_id")) == cp_id
                        and int(s.get("connector_id", 0)) == conn_id
                    ),
                    None,
                )

                if m["is_active"]:
                    any_active = True
                    st_iso = _to_utc_iso(m["start_time"])
                    sid = m["session_id"]

                    need_new = existing is None
                    if existing is not None:
                        ex_sid = existing.get("session_id")
                        ex_st_ts = _parse_utc_ts(existing.get("start_time"))
                        cur_st_ts = _parse_utc_ts(st_iso)
                        ex_max_kwh = float(existing.get("max_kwh", 0.0) or 0.0)

                        if sid and ex_sid and sid != ex_sid:
                            need_new = True
                        elif cur_st_ts and ex_st_ts and abs(cur_st_ts - ex_st_ts) > 300:
                            need_new = True
                        elif not sid and ex_max_kwh > 0.5 and (m["session_kwh"] + 0.25) < ex_max_kwh:
                            need_new = True

                        if need_new:
                            existing["active"] = False
                            existing["end_time"] = existing.get("updated_at") or now_iso
                            dirty = True
                            existing = None

                    if existing is None:
                        start_iso = st_iso or now_iso
                        key_suffix = f"sid:{sid}" if sid else f"ts:{int(_parse_utc_ts(start_iso) or now_ts)}"
                        initial_points: list[dict[str, Any]] = []
                        start_ts = _parse_utc_ts(start_iso)
                        if start_ts and (now_ts - start_ts) >= 30:
                            initial_points.append({
                                "ts": start_iso,
                                "kw": 0.0,
                                "l1": 0.0,
                                "l2": 0.0,
                                "l3": 0.0,
                                "kwh": 0.0,
                                "st": "Preparing",
                            })
                        existing = {
                            "key": f"{cp_id}:{conn_id}:{key_suffix}",
                            "charge_point_id": cp_id,
                            "charge_point_name": charge_point_name or cp_id,
                            "connector_id": conn_id,
                            "session_id": sid,
                            "rfid": None,
                            "active": True,
                            "start_time": start_iso,
                            "end_time": None,
                            "updated_at": now_iso,
                            "peak_kw": 0.0,
                            "max_kwh": 0.0,
                            "phases": m["phases"],
                            "points": initial_points,
                        }
                        sessions.append(existing)
                        dirty = True

                    if sid and not existing.get("session_id"):
                        existing["session_id"] = sid
                        dirty = True

                    points: list[dict[str, Any]] = existing.setdefault("points", [])
                    power_kw = m["power_kw"]

                    # Fallback power derivation from kWh delta if charger omits V/A measurements
                    if power_kw == 0.0 and m["status"].lower() == "charging" and points:
                        prev = points[-1]
                        prev_ts = _parse_utc_ts(prev.get("ts"))
                        if prev_ts and 0 < (now_ts - prev_ts) <= 900:
                            delta_kwh = m["session_kwh"] - float(prev.get("kwh", 0.0) or 0.0)
                            if delta_kwh > 0:
                                power_kw = min(50.0, round(delta_kwh / ((now_ts - prev_ts) / 3600.0), 3))

                    should_append = True
                    if points:
                        last = points[-1]
                        last_ts = _parse_utc_ts(last.get("ts")) or 0.0
                        if (
                            (now_ts - last_ts) < MIN_SAMPLE_INTERVAL_S
                            and abs(power_kw - float(last.get("kw", 0.0) or 0.0)) < 0.1
                            and last.get("st") == m["status"]
                        ):
                            should_append = False
                            if m["session_kwh"] > float(last.get("kwh", 0.0) or 0.0):
                                last["kwh"] = m["session_kwh"]
                                existing["max_kwh"] = max(float(existing.get("max_kwh", 0.0) or 0.0), m["session_kwh"])
                                existing["updated_at"] = now_iso
                                dirty = True

                    if should_append:
                        points.append({
                            "ts": now_iso,
                            "kw": power_kw,
                            "l1": m["l1_kw"],
                            "l2": m["l2_kw"],
                            "l3": m["l3_kw"],
                            "kwh": m["session_kwh"],
                            "st": m["status"],
                        })
                        if len(points) > MAX_POINTS_PER_SESSION:
                            existing["points"] = _downsample_points(points, MAX_POINTS_PER_SESSION)
                        existing["peak_kw"] = round(
                            max(float(existing.get("peak_kw", 0.0) or 0.0), power_kw), 3
                        )
                        existing["max_kwh"] = round(
                            max(float(existing.get("max_kwh", 0.0) or 0.0), m["session_kwh"]), 3
                        )
                        existing["phases"] = max(int(existing.get("phases", 0) or 0), m["phases"])
                        existing["updated_at"] = now_iso
                        dirty = True

                elif existing is not None:
                    # Transition from active -> idle: close session cleanly with a 0 kW end point
                    end_iso = _to_utc_iso(m["end_time"]) or now_iso
                    points = existing.setdefault("points", [])
                    last_ts = _parse_utc_ts(points[-1].get("ts")) if points else None
                    end_ts = _parse_utc_ts(end_iso) or now_ts
                    if last_ts is None or end_ts >= last_ts:
                        points.append({
                            "ts": end_iso if (last_ts is None or end_ts >= last_ts) else now_iso,
                            "kw": 0.0,
                            "l1": 0.0,
                            "l2": 0.0,
                            "l3": 0.0,
                            "kwh": round(
                                max(float(existing.get("max_kwh", 0.0) or 0.0), m["session_kwh"]), 3
                            ),
                            "st": m["status"],
                        })
                    existing["active"] = False
                    existing["end_time"] = end_iso
                    existing["updated_at"] = now_iso
                    dirty = True

            if dirty:
                self._save(sessions)

        return any_active

    def build_sessions_payload(
        self,
        charge_point_id: str,
        connector_id: int | None = None,
        cloud_sessions: list[Any] | None = None,
        limit: int = 25,
    ) -> list[dict[str, Any]]:
        """Return merged power-curve sessions (live + recorded + cloud fallback) newest first."""
        cp_id = str(charge_point_id)
        with _TELEMETRY_LOCK:
            recorded = [
                s for s in self._load()
                if str(s.get("charge_point_id")) == cp_id
                and (connector_id is None or int(s.get("connector_id", 0)) == int(connector_id))
            ]

        matched_cloud_ids: set[str] = set()
        results: list[dict[str, Any]] = []

        cloud_list = [
            cs for cs in (cloud_sessions or [])
            if connector_id is None or int(getattr(cs, "connector_id", 0) or 0) == int(connector_id)
        ]

        for rec in recorded:
            rec_sid = str(rec.get("session_id") or "").strip()
            rec_conn = int(rec.get("connector_id", 1) or 1)
            rec_start_ts = _parse_utc_ts(rec.get("start_time"))

            matched_cs = None
            for cs in cloud_list:
                cs_id_str = str(getattr(cs, "id", "")).strip()
                if cs_id_str in matched_cloud_ids:
                    continue
                if rec_sid and cs_id_str and rec_sid == cs_id_str:
                    matched_cs = cs
                    break
                cs_start_ts = _parse_utc_ts(_to_utc_iso(getattr(cs, "start_time", None)))
                if (
                    int(getattr(cs, "connector_id", 0) or 0) == rec_conn
                    and rec_start_ts
                    and cs_start_ts
                    and abs(rec_start_ts - cs_start_ts) <= 900
                ):
                    matched_cs = cs
                    break

            rfid = rec.get("rfid")
            kwh = float(rec.get("max_kwh", 0.0) or 0.0)
            end_iso = rec.get("end_time")
            session_id = rec_sid or None

            if matched_cs is not None:
                cs_id_str = str(getattr(matched_cs, "id", "")).strip()
                if cs_id_str:
                    matched_cloud_ids.add(cs_id_str)
                    session_id = session_id or cs_id_str
                cs_rfid = str(getattr(matched_cs, "rfid", "") or "").strip()
                if cs_rfid and cs_rfid != "00000000000000":
                    rfid = cs_rfid
                kwh = max(kwh, float(getattr(matched_cs, "total_consumption_kwh", 0.0) or 0.0))
                if not rec.get("active") and getattr(matched_cs, "end_time", None):
                    end_iso = _to_utc_iso(matched_cs.end_time) or end_iso

            results.append(_format_recorded_session(rec, session_id, rfid, kwh, end_iso))

        # Include unmatched historical Cloud sessions with synthesized average power profile
        for cs in cloud_list:
            cs_id_str = str(getattr(cs, "id", "")).strip()
            if cs_id_str and cs_id_str in matched_cloud_ids:
                continue
            fallback = _format_cloud_fallback_session(cp_id, cs)
            if fallback is not None:
                results.append(fallback)

        results.sort(
            key=lambda item: (
                1 if item.get("active") else 0,
                _parse_utc_ts(item.get("start_time")) or 0.0,
            ),
            reverse=True,
        )
        return results[: max(1, limit)]


def _format_recorded_session(
    rec: dict[str, Any],
    session_id: str | None,
    rfid: str | None,
    kwh: float,
    end_iso: str | None,
) -> dict[str, Any]:
    points = list(rec.get("points") or [])
    active = bool(rec.get("active"))
    start_iso = rec.get("start_time") or (points[0]["ts"] if points else None)
    last_point_iso = points[-1]["ts"] if points else start_iso
    effective_end_iso = None if active else (end_iso or last_point_iso)

    start_ts = _parse_utc_ts(start_iso) or 0.0
    end_ref_ts = _parse_utc_ts(last_point_iso if active else (effective_end_iso or last_point_iso)) or start_ts
    if active:
        end_ref_ts = max(end_ref_ts, datetime.now(timezone.utc).timestamp())
    duration_s = max(0, int(round(end_ref_ts - start_ts))) if start_ts else 0

    peak_kw = round(
        max(
            [float(rec.get("peak_kw", 0.0) or 0.0)]
            + [float(p.get("kw", 0.0) or 0.0) for p in points]
        ),
        2,
    )
    current_kw = round(float(points[-1].get("kw", 0.0) or 0.0), 2) if (active and points) else 0.0

    if duration_s >= 30 and kwh > 0:
        avg_kw = round(min(max(peak_kw, kwh / (duration_s / 3600.0)) if peak_kw == 0 else (kwh / (duration_s / 3600.0)), 50.0), 2)
    elif points:
        non_zero = [float(p.get("kw", 0.0) or 0.0) for p in points if float(p.get("kw", 0.0) or 0.0) > 0]
        avg_kw = round(sum(non_zero) / len(non_zero), 2) if non_zero else 0.0
    else:
        avg_kw = 0.0

    has_phase_data = any(
        (float(p.get("l1", 0.0) or 0.0) + float(p.get("l2", 0.0) or 0.0) + float(p.get("l3", 0.0) or 0.0)) > 0.05
        for p in points
    )

    return {
        "key": rec.get("key") or f"{rec.get('charge_point_id')}:{rec.get('connector_id')}:{start_iso}",
        "session_id": session_id,
        "connector_id": int(rec.get("connector_id", 1) or 1),
        "rfid": rfid or "-",
        "active": active,
        "has_telemetry": True,
        "has_phase_data": has_phase_data,
        "start_time": start_iso,
        "end_time": effective_end_iso,
        "duration_seconds": duration_s,
        "kwh": round(kwh, 3),
        "current_kw": current_kw,
        "peak_kw": peak_kw,
        "avg_kw": avg_kw,
        "phases": int(rec.get("phases", 0) or 0),
        "points_count": len(points),
        "points": points,
    }


def _format_cloud_fallback_session(cp_id: str, cs: Any) -> dict[str, Any] | None:
    start_dt = _ensure_utc(getattr(cs, "start_time", None))
    if start_dt is None:
        return None
    end_dt = _ensure_utc(getattr(cs, "end_time", None))
    active = end_dt is None
    end_ref = end_dt or datetime.now(timezone.utc)
    duration_s = max(0, int(round((end_ref - start_dt).total_seconds())))
    kwh = round(max(0.0, float(getattr(cs, "total_consumption_kwh", 0.0) or 0.0)), 3)

    if duration_s >= 60 and kwh > 0:
        avg_kw = round(min(50.0, kwh / (duration_s / 3600.0)), 2)
    else:
        avg_kw = 0.0

    start_iso = start_dt.isoformat(timespec="seconds")
    end_iso = end_ref.isoformat(timespec="seconds")

    # Synthesize clean plateau profile from session summary when live telemetry predates recording
    points = [
        {"ts": start_iso, "kw": avg_kw, "l1": 0.0, "l2": 0.0, "l3": 0.0, "kwh": 0.0, "st": "Charging"},
        {
            "ts": end_iso,
            "kw": avg_kw if active else 0.0,
            "l1": 0.0,
            "l2": 0.0,
            "l3": 0.0,
            "kwh": kwh,
            "st": "Charging" if active else "Finishing",
        },
    ]
    if not active and duration_s > 120 and avg_kw > 0:
        plateau_end = datetime.fromtimestamp(end_ref.timestamp() - 1, tz=timezone.utc).isoformat(timespec="seconds")
        points.insert(
            1,
            {"ts": plateau_end, "kw": avg_kw, "l1": 0.0, "l2": 0.0, "l3": 0.0, "kwh": kwh, "st": "Charging"},
        )

    raw_rfid = str(getattr(cs, "rfid", "") or "").strip()
    rfid = raw_rfid if (raw_rfid and raw_rfid != "00000000000000") else "-"
    sid = str(getattr(cs, "id", "")).strip() or None
    conn_id = int(getattr(cs, "connector_id", 1) or 1)

    return {
        "key": f"{cp_id}:{conn_id}:cloud:{sid or start_iso}",
        "session_id": sid,
        "connector_id": conn_id,
        "rfid": rfid,
        "active": active,
        "has_telemetry": False,
        "has_phase_data": False,
        "start_time": start_iso,
        "end_time": None if active else end_iso,
        "duration_seconds": duration_s,
        "kwh": kwh,
        "current_kw": avg_kw if active else 0.0,
        "peak_kw": avg_kw,
        "avg_kw": avg_kw,
        "phases": 0,
        "points_count": 0,
        "points": points,
    }


async def poll_telemetry_once(
    cfg_getter,
    key_getter,
    store_getter,
    client_cls,
) -> bool:
    """Poll owned chargepoint statuses once and record active charging power samples."""
    cfg = cfg_getter()
    key = key_getter()
    conn = cfg.get_connection_config(key)
    if not conn.get("is_configured"):
        return False

    any_active = False
    store = store_getter()
    async with client_cls(
        conn["email"], conn["password"], conn["api_key"], conn["base_url"]
    ) as client:
        charge_points = await client.get_chargepoints()
        for cp in charge_points or []:
            cp_status = await client.get_chargepoint_status(cp.id)
            if store.record_chargepoint_status(cp.id, cp.name or cp.id, cp_status):
                any_active = True
    return any_active


def start_background_telemetry_poller(
    cfg_getter,
    key_getter,
    store_getter,
    client_cls,
) -> bool:
    """Start daemon background sampler thread once in production processes."""
    global _POLLER_STARTED
    if os.getenv("TELEMETRY_POLLER_ENABLED", "true").lower() in ("0", "false", "no"):
        return False
    if "unittest" in sys.modules or os.getenv("PYTEST_CURRENT_TEST"):
        return False

    with _POLLER_LOCK:
        if _POLLER_STARTED:
            return False
        _POLLER_STARTED = True

    active_sleep = max(15, int(os.getenv("TELEMETRY_ACTIVE_INTERVAL_S", str(ACTIVE_POLL_INTERVAL_S))))
    idle_sleep = max(30, int(os.getenv("TELEMETRY_IDLE_INTERVAL_S", str(IDLE_POLL_INTERVAL_S))))

    def _runner():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        while True:
            is_active = False
            try:
                is_active = loop.run_until_complete(
                    poll_telemetry_once(cfg_getter, key_getter, store_getter, client_cls)
                )
            except Exception as exc:
                log.debug("Background power telemetry poll skipped (%s): %s", type(exc).__name__, exc)
            threading.Event().wait(active_sleep if is_active else idle_sleep)

    thread = threading.Thread(target=_runner, name="chargeamps-power-telemetry", daemon=True)
    thread.start()
    log.info(
        "Background power telemetry sampler started (active=%ds, idle=%ds)",
        active_sleep,
        idle_sleep,
    )
    return True
