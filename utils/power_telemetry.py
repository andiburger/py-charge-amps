"""Charging session power curve telemetry recorder and cloud-session merger.

Captures real-time kW (and per-phase L1/L2/L3) measurements from Charge Amps
connector status updates while a charging session is active, persists time-series
curves in an embedded SQLite WAL database alongside `cfg.ini` (`power_telemetry.db`)
with automatic one-time migration from legacy `power_telemetry.json`, and merges
them with Charge Amps Cloud `ChargingSession` history.
"""

import asyncio
from datetime import datetime, timezone
import json
import os
import sqlite3
import sys
import threading
from typing import Any

from aiohttp import ClientResponseError
from ciso8601 import parse_datetime

from utils.logging_setup import get_logger
from utils.utils import resolve_config_paths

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
MAX_STORED_SESSIONS = 2000
STALE_ACTIVE_SESSION_SECONDS = 72 * 3600
ACTIVE_POLL_INTERVAL_S = 45
IDLE_POLL_INTERVAL_S = 180
DEFAULT_WALLBOX_NOMINAL_KW = 11.0
MIN_IDLE_TAIL_SECONDS = 300

_TELEMETRY_LOCK = threading.RLock()
_POLLER_STARTED = False
_POLLER_LOCK = threading.Lock()


def resolve_telemetry_path(cfg_path: str | None = None) -> str:
    """Resolve persistent path for `power_telemetry.db` alongside `cfg.ini`."""
    explicit = (os.getenv("TELEMETRY_PATH") or "").strip()
    if explicit:
        return explicit
    if not cfg_path:
        _, cfg_path = resolve_config_paths()
    return os.path.join(os.path.dirname(os.path.abspath(cfg_path)), "power_telemetry.db")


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
    """Thread-safe SQLite (WAL) persistent store for charging session power curves."""

    def __init__(self, path: str | None = None, max_sessions: int | None = None):
        raw_path = path or resolve_telemetry_path()
        if raw_path.lower().endswith(".json"):
            self.legacy_json_path = raw_path
            self.path = raw_path[:-5] + ".db"
        else:
            self.path = raw_path
            self.legacy_json_path = os.path.join(
                os.path.dirname(os.path.abspath(raw_path)), "power_telemetry.json"
            )
        if max_sessions is None:
            raw_max = (os.getenv("TELEMETRY_MAX_SESSIONS") or "").strip()
            try:
                resolved_max = int(raw_max) if raw_max else MAX_STORED_SESSIONS
            except ValueError:
                resolved_max = MAX_STORED_SESSIONS
        else:
            resolved_max = int(max_sessions)
        self.max_sessions = max(10, resolved_max)

    def _connect(self) -> sqlite3.Connection:
        parent = os.path.dirname(os.path.abspath(self.path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA temp_store=MEMORY;")
        conn.execute("PRAGMA wal_autocheckpoint=200;")
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass
        return conn

    @staticmethod
    def _init_schema(conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS telemetry_sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_key TEXT NOT NULL UNIQUE,
                charge_point_id TEXT NOT NULL,
                charge_point_name TEXT NOT NULL,
                connector_id INTEGER NOT NULL,
                session_id TEXT,
                rfid TEXT,
                active INTEGER NOT NULL DEFAULT 1,
                start_time TEXT NOT NULL,
                start_ts REAL NOT NULL,
                end_time TEXT,
                updated_at TEXT NOT NULL,
                updated_ts REAL NOT NULL,
                peak_kw REAL NOT NULL DEFAULT 0.0,
                max_kwh REAL NOT NULL DEFAULT 0.0,
                phases INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_sessions_cp_conn_active
            ON telemetry_sessions (charge_point_id, connector_id, active, start_ts DESC)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_sessions_cp_start
            ON telemetry_sessions (charge_point_id, start_ts DESC)
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS telemetry_samples (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_row_id INTEGER NOT NULL REFERENCES telemetry_sessions(id) ON DELETE CASCADE,
                ts TEXT NOT NULL,
                ts_epoch REAL NOT NULL,
                kw REAL NOT NULL,
                l1 REAL NOT NULL DEFAULT 0.0,
                l2 REAL NOT NULL DEFAULT 0.0,
                l3 REAL NOT NULL DEFAULT 0.0,
                kwh REAL NOT NULL DEFAULT 0.0,
                status TEXT NOT NULL DEFAULT ''
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_samples_session_id
            ON telemetry_samples (session_row_id, id)
            """
        )
        conn.execute("PRAGMA user_version = 1;")

    def _recover_corrupted_db(self, exc: Exception) -> None:
        log.warning(
            "Telemetry DB %s unreadable (%s); resetting database",
            self.path,
            type(exc).__name__,
        )
        for candidate in (self.path, f"{self.path}-wal", f"{self.path}-shm"):
            try:
                if os.path.exists(candidate):
                    os.remove(candidate)
            except OSError:
                pass

    def _maybe_migrate_legacy_json(self, conn: sqlite3.Connection) -> None:
        legacy_path = self.legacy_json_path
        if not legacy_path or not os.path.isfile(legacy_path):
            return
        try:
            with open(legacy_path, "r", encoding="utf-8") as fh:
                payload = json.load(fh)
            raw_sessions = payload.get("sessions", []) if isinstance(payload, dict) else []
            if not isinstance(raw_sessions, list):
                raise ValueError("Invalid legacy sessions list")
        except (OSError, ValueError, TypeError) as exc:
            log.warning(
                "Legacy telemetry JSON %s unreadable (%s); moving aside",
                legacy_path,
                type(exc).__name__,
            )
            try:
                os.replace(legacy_path, f"{legacy_path}.corrupt")
            except OSError:
                pass
            return

        migrated = 0
        for item in raw_sessions:
            if not isinstance(item, dict):
                continue
            cp_id = str(item.get("charge_point_id") or "").strip()
            start_time = str(item.get("start_time") or "").strip()
            if not cp_id or not start_time:
                continue
            conn_id = int(item.get("connector_id", 1) or 1)
            sess_key = str(item.get("key") or f"{cp_id}:{conn_id}:legacy:{start_time}")
            start_ts = _parse_utc_ts(start_time) or 0.0
            updated_at = str(item.get("updated_at") or item.get("end_time") or start_time)
            updated_ts = _parse_utc_ts(updated_at) or start_ts
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO telemetry_sessions (
                    session_key, charge_point_id, charge_point_name, connector_id,
                    session_id, rfid, active, start_time, start_ts, end_time,
                    updated_at, updated_ts, peak_kw, max_kwh, phases
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sess_key,
                    cp_id,
                    str(item.get("charge_point_name") or cp_id),
                    conn_id,
                    str(item["session_id"]).strip() if item.get("session_id") else None,
                    str(item["rfid"]).strip() if item.get("rfid") else None,
                    1 if item.get("active") else 0,
                    start_time,
                    start_ts,
                    str(item["end_time"]) if item.get("end_time") else None,
                    updated_at,
                    updated_ts,
                    float(item.get("peak_kw", 0.0) or 0.0),
                    float(item.get("max_kwh", 0.0) or 0.0),
                    int(item.get("phases", 0) or 0),
                ),
            )
            if cur.rowcount == 1 and cur.lastrowid is not None:
                row_id = int(cur.lastrowid)
                pts = item.get("points") or []
                sample_rows = [
                    (
                        row_id,
                        str(p.get("ts") or start_time),
                        _parse_utc_ts(p.get("ts")) or start_ts,
                        float(p.get("kw", 0.0) or 0.0),
                        float(p.get("l1", 0.0) or 0.0),
                        float(p.get("l2", 0.0) or 0.0),
                        float(p.get("l3", 0.0) or 0.0),
                        float(p.get("kwh", 0.0) or 0.0),
                        str(p.get("st") or ""),
                    )
                    for p in pts
                    if isinstance(p, dict)
                ]
                if sample_rows:
                    conn.executemany(
                        """
                        INSERT INTO telemetry_samples (
                            session_row_id, ts, ts_epoch, kw, l1, l2, l3, kwh, status
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        sample_rows,
                    )
                migrated += 1

        conn.commit()
        try:
            os.replace(legacy_path, f"{legacy_path}.migrated")
        except OSError:
            pass
        log.info("Migrated %d session(s) from legacy %s to SQLite %s", migrated, legacy_path, self.path)

    def _ensure_db(self, create_if_missing: bool) -> sqlite3.Connection | None:
        has_legacy = bool(self.legacy_json_path and os.path.isfile(self.legacy_json_path))
        if not create_if_missing and not os.path.exists(self.path) and not has_legacy:
            return None

        for attempt in range(2):
            conn: sqlite3.Connection | None = None
            try:
                conn = self._connect()
                self._init_schema(conn)
                if has_legacy:
                    self._maybe_migrate_legacy_json(conn)
                return conn
            except sqlite3.DatabaseError as exc:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                self._recover_corrupted_db(exc)
                has_legacy = bool(self.legacy_json_path and os.path.isfile(self.legacy_json_path))
                if not create_if_missing or attempt == 1:
                    return None
        return None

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
        metrics_list = [
            extract_connector_power_metrics(cs)
            for cs in (getattr(cp_status, "connector_statuses", None) or [])
        ]
        any_active = any(m["is_active"] for m in metrics_list)

        with _TELEMETRY_LOCK:
            conn = self._ensure_db(create_if_missing=any_active)
            if conn is None:
                return False

            dirty = False
            try:
                # Auto-close stale zombie active sessions (> 72h without updates)
                stale_cutoff = now_ts - STALE_ACTIVE_SESSION_SECONDS
                stale_cur = conn.execute(
                    """
                    UPDATE telemetry_sessions
                    SET active = 0, end_time = COALESCE(end_time, updated_at)
                    WHERE active = 1 AND updated_ts < ?
                    """,
                    (stale_cutoff,),
                )
                if stale_cur.rowcount > 0:
                    dirty = True

                for m in metrics_list:
                    conn_id = m["connector_id"]
                    existing = conn.execute(
                        """
                        SELECT * FROM telemetry_sessions
                        WHERE charge_point_id = ? AND connector_id = ? AND active = 1
                        ORDER BY start_ts DESC, id DESC
                        LIMIT 1
                        """,
                        (cp_id, conn_id),
                    ).fetchone()

                    if m["is_active"]:
                        st_iso = _to_utc_iso(m["start_time"])
                        sid = m["session_id"]

                        if existing is not None:
                            ex_sid = existing["session_id"]
                            ex_st_ts = float(existing["start_ts"] or 0.0)
                            cur_st_ts = _parse_utc_ts(st_iso)
                            ex_max_kwh = float(existing["max_kwh"] or 0.0)

                            need_new = False
                            if sid and ex_sid and sid != ex_sid:
                                need_new = True
                            elif cur_st_ts and ex_st_ts and abs(cur_st_ts - ex_st_ts) > 300:
                                need_new = True
                            elif not sid and ex_max_kwh > 0.5 and (m["session_kwh"] + 0.25) < ex_max_kwh:
                                need_new = True

                            if need_new:
                                conn.execute(
                                    """
                                    UPDATE telemetry_sessions
                                    SET active = 0, end_time = COALESCE(updated_at, ?)
                                    WHERE id = ?
                                    """,
                                    (now_iso, existing["id"]),
                                )
                                dirty = True
                                existing = None

                        if existing is None:
                            start_iso = st_iso or now_iso
                            start_ts = _parse_utc_ts(start_iso) or now_ts
                            base_suffix = f"sid:{sid}" if sid else f"ts:{int(start_ts)}"
                            sess_key = f"{cp_id}:{conn_id}:{base_suffix}"
                            if conn.execute(
                                "SELECT 1 FROM telemetry_sessions WHERE session_key = ?",
                                (sess_key,),
                            ).fetchone():
                                sess_key = f"{sess_key}:{int(now_ts)}"
                            cur = conn.execute(
                                """
                                INSERT INTO telemetry_sessions (
                                    session_key, charge_point_id, charge_point_name, connector_id,
                                    session_id, rfid, active, start_time, start_ts, end_time,
                                    updated_at, updated_ts, peak_kw, max_kwh, phases
                                ) VALUES (?, ?, ?, ?, ?, NULL, 1, ?, ?, NULL, ?, ?, 0.0, 0.0, ?)
                                """,
                                (
                                    sess_key,
                                    cp_id,
                                    charge_point_name or cp_id,
                                    conn_id,
                                    sid,
                                    start_iso,
                                    start_ts,
                                    now_iso,
                                    now_ts,
                                    m["phases"],
                                ),
                            )
                            sess_row_id = int(cur.lastrowid)
                            if (now_ts - start_ts) >= 30:
                                conn.execute(
                                    """
                                    INSERT INTO telemetry_samples (
                                        session_row_id, ts, ts_epoch, kw, l1, l2, l3, kwh, status
                                    ) VALUES (?, ?, ?, 0.0, 0.0, 0.0, 0.0, 0.0, 'Preparing')
                                    """,
                                    (sess_row_id, start_iso, start_ts),
                                )
                            existing = conn.execute(
                                "SELECT * FROM telemetry_sessions WHERE id = ?",
                                (sess_row_id,),
                            ).fetchone()
                            dirty = True

                        sess_row_id = int(existing["id"])
                        last_sample = conn.execute(
                            """
                            SELECT id, ts, ts_epoch, kw, kwh, status
                            FROM telemetry_samples
                            WHERE session_row_id = ?
                            ORDER BY id DESC
                            LIMIT 1
                            """,
                            (sess_row_id,),
                        ).fetchone()

                        power_kw = m["power_kw"]
                        if power_kw == 0.0 and m["status"].lower() == "charging" and last_sample is not None:
                            prev_ts = float(last_sample["ts_epoch"] or 0.0)
                            if prev_ts and 0 < (now_ts - prev_ts) <= 900:
                                delta_kwh = m["session_kwh"] - float(last_sample["kwh"] or 0.0)
                                if delta_kwh > 0:
                                    power_kw = min(50.0, round(delta_kwh / ((now_ts - prev_ts) / 3600.0), 3))

                        should_append = True
                        if last_sample is not None:
                            last_ts = float(last_sample["ts_epoch"] or 0.0)
                            if (
                                (now_ts - last_ts) < MIN_SAMPLE_INTERVAL_S
                                and abs(power_kw - float(last_sample["kw"] or 0.0)) < 0.1
                                and last_sample["status"] == m["status"]
                            ):
                                should_append = False
                                if m["session_kwh"] > float(last_sample["kwh"] or 0.0):
                                    new_max_kwh = max(float(existing["max_kwh"] or 0.0), m["session_kwh"])
                                    conn.execute(
                                        "UPDATE telemetry_samples SET kwh = ? WHERE id = ?",
                                        (m["session_kwh"], int(last_sample["id"])),
                                    )
                                    conn.execute(
                                        """
                                        UPDATE telemetry_sessions
                                        SET max_kwh = ?, updated_at = ?, updated_ts = ?,
                                            session_id = COALESCE(session_id, ?)
                                        WHERE id = ?
                                        """,
                                        (new_max_kwh, now_iso, now_ts, sid, sess_row_id),
                                    )
                                    dirty = True
                                elif sid and not existing["session_id"]:
                                    conn.execute(
                                        "UPDATE telemetry_sessions SET session_id = ? WHERE id = ?",
                                        (sid, sess_row_id),
                                    )
                                    dirty = True

                        if should_append:
                            conn.execute(
                                """
                                INSERT INTO telemetry_samples (
                                    session_row_id, ts, ts_epoch, kw, l1, l2, l3, kwh, status
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                                """,
                                (
                                    sess_row_id,
                                    now_iso,
                                    now_ts,
                                    power_kw,
                                    m["l1_kw"],
                                    m["l2_kw"],
                                    m["l3_kw"],
                                    m["session_kwh"],
                                    m["status"],
                                ),
                            )
                            sample_count = int(
                                conn.execute(
                                    "SELECT COUNT(*) FROM telemetry_samples WHERE session_row_id = ?",
                                    (sess_row_id,),
                                ).fetchone()[0]
                            )
                            if sample_count > MAX_POINTS_PER_SESSION:
                                raw_rows = conn.execute(
                                    """
                                    SELECT ts, ts_epoch, kw, l1, l2, l3, kwh, status
                                    FROM telemetry_samples
                                    WHERE session_row_id = ?
                                    ORDER BY id ASC
                                    """,
                                    (sess_row_id,),
                                ).fetchall()
                                pts = [
                                    {
                                        "ts": r["ts"],
                                        "ts_epoch": float(r["ts_epoch"]),
                                        "kw": float(r["kw"]),
                                        "l1": float(r["l1"]),
                                        "l2": float(r["l2"]),
                                        "l3": float(r["l3"]),
                                        "kwh": float(r["kwh"]),
                                        "st": r["status"],
                                    }
                                    for r in raw_rows
                                ]
                                compacted = _downsample_points(pts, MAX_POINTS_PER_SESSION)
                                conn.execute(
                                    "DELETE FROM telemetry_samples WHERE session_row_id = ?",
                                    (sess_row_id,),
                                )
                                conn.executemany(
                                    """
                                    INSERT INTO telemetry_samples (
                                        session_row_id, ts, ts_epoch, kw, l1, l2, l3, kwh, status
                                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                                    """,
                                    [
                                        (
                                            sess_row_id,
                                            p["ts"],
                                            p.get("ts_epoch") if p.get("ts_epoch") is not None else (_parse_utc_ts(p["ts"]) or now_ts),
                                            p["kw"],
                                            p.get("l1", 0.0),
                                            p.get("l2", 0.0),
                                            p.get("l3", 0.0),
                                            p.get("kwh", 0.0),
                                            p.get("st", ""),
                                        )
                                        for p in compacted
                                    ],
                                )
                            new_peak = round(max(float(existing["peak_kw"] or 0.0), power_kw), 3)
                            new_max_kwh = round(max(float(existing["max_kwh"] or 0.0), m["session_kwh"]), 3)
                            new_phases = max(int(existing["phases"] or 0), m["phases"])
                            conn.execute(
                                """
                                UPDATE telemetry_sessions
                                SET peak_kw = ?, max_kwh = ?, phases = ?,
                                    session_id = COALESCE(session_id, ?),
                                    updated_at = ?, updated_ts = ?
                                WHERE id = ?
                                """,
                                (new_peak, new_max_kwh, new_phases, sid, now_iso, now_ts, sess_row_id),
                            )
                            dirty = True

                    elif existing is not None:
                        sess_row_id = int(existing["id"])
                        end_iso = _to_utc_iso(m["end_time"]) or now_iso
                        end_ts = _parse_utc_ts(end_iso) or now_ts
                        last_sample = conn.execute(
                            "SELECT ts_epoch FROM telemetry_samples WHERE session_row_id = ? ORDER BY id DESC LIMIT 1",
                            (sess_row_id,),
                        ).fetchone()
                        last_ts = float(last_sample["ts_epoch"]) if last_sample is not None else None
                        new_max_kwh = round(max(float(existing["max_kwh"] or 0.0), m["session_kwh"]), 3)
                        if last_ts is None or end_ts >= last_ts:
                            conn.execute(
                                """
                                INSERT INTO telemetry_samples (
                                    session_row_id, ts, ts_epoch, kw, l1, l2, l3, kwh, status
                                ) VALUES (?, ?, ?, 0.0, 0.0, 0.0, 0.0, ?, ?)
                                """,
                                (sess_row_id, end_iso, end_ts, new_max_kwh, m["status"]),
                            )
                        conn.execute(
                            """
                            UPDATE telemetry_sessions
                            SET active = 0, end_time = ?, max_kwh = ?, updated_at = ?, updated_ts = ?
                            WHERE id = ?
                            """,
                            (end_iso, new_max_kwh, now_iso, now_ts, sess_row_id),
                        )
                        dirty = True

                # Bounded completed-session pruning (active sessions are kept until closed/stale)
                prune_cur = conn.execute(
                    """
                    DELETE FROM telemetry_sessions
                    WHERE id IN (
                        SELECT id FROM telemetry_sessions
                        WHERE active = 0
                        ORDER BY start_ts DESC, id DESC
                        LIMIT -1 OFFSET ?
                    )
                    """,
                    (self.max_sessions,),
                )
                if prune_cur.rowcount > 0:
                    dirty = True

                if dirty:
                    conn.commit()
            finally:
                conn.close()

        return any_active

    def build_sessions_payload(
        self,
        charge_point_id: str,
        connector_id: int | None = None,
        cloud_sessions: list[Any] | None = None,
        connector_max_kw: dict[int, float] | None = None,
        limit: int = 25,
    ) -> list[dict[str, Any]]:
        """Return merged power-curve sessions (live + recorded + cloud fallback) newest first."""
        cp_id = str(charge_point_id)
        all_cloud = list(cloud_sessions or [])
        max_fetch = max(int(limit) * 4, 100)
        all_recorded: list[dict[str, Any]] = []

        with _TELEMETRY_LOCK:
            conn = self._ensure_db(create_if_missing=False)
            if conn is not None:
                try:
                    sess_rows = conn.execute(
                        """
                        SELECT * FROM telemetry_sessions
                        WHERE charge_point_id = ?
                        ORDER BY active DESC, start_ts DESC, id DESC
                        LIMIT ?
                        """,
                        (cp_id, max_fetch),
                    ).fetchall()
                    if sess_rows:
                        row_ids = [int(r["id"]) for r in sess_rows]
                        placeholders = ",".join("?" for _ in row_ids)
                        sample_rows = conn.execute(
                            f"""
                            SELECT session_row_id, ts, kw, l1, l2, l3, kwh, status
                            FROM telemetry_samples
                            WHERE session_row_id IN ({placeholders})
                            ORDER BY session_row_id ASC, id ASC
                            """,
                            row_ids,
                        ).fetchall()
                        samples_by_id: dict[int, list[dict[str, Any]]] = {}
                        for sr in sample_rows:
                            samples_by_id.setdefault(int(sr["session_row_id"]), []).append(
                                {
                                    "ts": sr["ts"],
                                    "kw": float(sr["kw"]),
                                    "l1": float(sr["l1"]),
                                    "l2": float(sr["l2"]),
                                    "l3": float(sr["l3"]),
                                    "kwh": float(sr["kwh"]),
                                    "st": sr["status"],
                                }
                            )
                        for r in sess_rows:
                            all_recorded.append(
                                {
                                    "key": r["session_key"],
                                    "charge_point_id": r["charge_point_id"],
                                    "charge_point_name": r["charge_point_name"],
                                    "connector_id": int(r["connector_id"]),
                                    "session_id": r["session_id"],
                                    "rfid": r["rfid"],
                                    "active": bool(r["active"]),
                                    "start_time": r["start_time"],
                                    "end_time": r["end_time"],
                                    "updated_at": r["updated_at"],
                                    "peak_kw": float(r["peak_kw"] or 0.0),
                                    "max_kwh": float(r["max_kwh"] or 0.0),
                                    "phases": int(r["phases"] or 0),
                                    "points": samples_by_id.get(int(r["id"]), []),
                                }
                            )
                except sqlite3.DatabaseError as exc:
                    self._recover_corrupted_db(exc)
                    all_recorded = []
                finally:
                    conn.close()

        recorded = [
            s for s in all_recorded
            if connector_id is None or int(s.get("connector_id", 0)) == int(connector_id)
        ]
        cloud_list = [
            cs for cs in all_cloud
            if connector_id is None or int(getattr(cs, "connector_id", 0) or 0) == int(connector_id)
        ]

        # Collect observed peak charging rates per RFID and per connector across all station sessions
        rfid_recorded_kw: dict[str, float] = {}
        conn_recorded_kw: dict[int, float] = {}
        for rec_item in all_recorded:
            r_conn = int(rec_item.get("connector_id", 1) or 1)
            r_peak = max(
                [float(rec_item.get("peak_kw", 0.0) or 0.0)]
                + [float(p.get("kw", 0.0) or 0.0) for p in (rec_item.get("points") or [])]
            )
            if r_peak >= 1.38:
                conn_recorded_kw[r_conn] = max(conn_recorded_kw.get(r_conn, 0.0), r_peak)
                r_tag = str(rec_item.get("rfid") or "").strip()
                if r_tag and r_tag not in ("-", "00000000000000"):
                    rfid_recorded_kw[r_tag] = max(rfid_recorded_kw.get(r_tag, 0.0), r_peak)

        rfid_cloud_max_kw: dict[str, float] = {}
        conn_cloud_max_kw: dict[int, float] = {}
        for cs_item in all_cloud:
            c_start = _ensure_utc(getattr(cs_item, "start_time", None))
            c_end = _ensure_utc(getattr(cs_item, "end_time", None)) or datetime.now(timezone.utc)
            if c_start is None:
                continue
            dur_s = (c_end - c_start).total_seconds()
            c_kwh = float(getattr(cs_item, "total_consumption_kwh", 0.0) or 0.0)
            if dur_s >= 180 and c_kwh >= 0.5:
                obs_kw = min(50.0, c_kwh / (dur_s / 3600.0))
                c_conn = int(getattr(cs_item, "connector_id", 1) or 1)
                conn_cloud_max_kw[c_conn] = max(conn_cloud_max_kw.get(c_conn, 0.0), obs_kw)
                c_rfid = str(getattr(cs_item, "rfid", "") or "").strip()
                if c_rfid and c_rfid != "00000000000000":
                    rfid_cloud_max_kw[c_rfid] = max(rfid_cloud_max_kw.get(c_rfid, 0.0), obs_kw)

        matched_cloud_ids: set[str] = set()
        results: list[dict[str, Any]] = []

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

            formatted_rec = _format_recorded_session(rec, session_id, rfid, kwh, end_iso)
            if rfid and rfid != "-" and formatted_rec["peak_kw"] >= 1.38:
                rfid_recorded_kw[rfid] = max(rfid_recorded_kw.get(rfid, 0.0), formatted_rec["peak_kw"])
            results.append(formatted_rec)

        # Include unmatched historical Cloud sessions separating active charging phase vs idle parked time
        settings_kw_map = connector_max_kw or {}
        for cs in cloud_list:
            cs_id_str = str(getattr(cs, "id", "")).strip()
            if cs_id_str and cs_id_str in matched_cloud_ids:
                continue
            c_conn = int(getattr(cs, "connector_id", 1) or 1)
            raw_rfid = str(getattr(cs, "rfid", "") or "").strip()
            clean_rfid = raw_rfid if (raw_rfid and raw_rfid != "00000000000000") else "-"
            nominal_kw = _resolve_session_nominal_kw(
                cs=cs,
                rfid=clean_rfid,
                conn_id=c_conn,
                rfid_recorded_kw=rfid_recorded_kw,
                rfid_cloud_max_kw=rfid_cloud_max_kw,
                conn_recorded_kw=conn_recorded_kw,
                conn_cloud_max_kw=conn_cloud_max_kw,
                connector_settings_kw=settings_kw_map,
            )
            fallback = _format_cloud_fallback_session(cp_id, cs, nominal_kw=nominal_kw)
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


def _snap_nominal_kw(raw_kw: float) -> float:
    """Snap observed uninterrupted average kW to standard European AC wallbox tiers when close."""
    if 9.8 <= raw_kw <= 11.4:
        return 11.0
    if 3.3 <= raw_kw <= 3.85:
        return 3.7
    if 6.8 <= raw_kw <= 7.6:
        return 7.4
    if 19.8 <= raw_kw <= 22.5:
        return 22.0
    return round(raw_kw, 2)


def _resolve_session_nominal_kw(
    cs: Any,
    rfid: str,
    conn_id: int,
    rfid_recorded_kw: dict[str, float],
    rfid_cloud_max_kw: dict[str, float],
    conn_recorded_kw: dict[int, float],
    conn_cloud_max_kw: dict[int, float],
    connector_settings_kw: dict[int, float],
) -> float:
    """Estimate nominal charging power (kW) of a historical session so overnight idle time is separated."""
    sess_type = str(getattr(cs, "session_type", "") or "").strip().lower()
    is_single_phase = "singlephase" in sess_type
    phase_cap = 7.4 if is_single_phase else 50.0

    if rfid != "-" and rfid_recorded_kw.get(rfid, 0.0) >= 1.38:
        return round(min(phase_cap, rfid_recorded_kw[rfid]), 2)

    if rfid != "-" and rfid_cloud_max_kw.get(rfid, 0.0) >= 3.2:
        return round(min(phase_cap, _snap_nominal_kw(rfid_cloud_max_kw[rfid])), 2)

    if conn_recorded_kw.get(conn_id, 0.0) >= 3.2:
        base_kw = _snap_nominal_kw(conn_recorded_kw[conn_id])
        if is_single_phase and base_kw > 7.5:
            base_kw = _snap_nominal_kw(base_kw / 3.0)
        return round(min(phase_cap, base_kw), 2)

    if conn_cloud_max_kw.get(conn_id, 0.0) >= 3.2:
        base_kw = _snap_nominal_kw(conn_cloud_max_kw[conn_id])
        if is_single_phase and base_kw > 7.5:
            base_kw = _snap_nominal_kw(base_kw / 3.0)
        return round(min(phase_cap, base_kw), 2)

    cfg_kw = connector_settings_kw.get(conn_id, 0.0)
    if cfg_kw >= 1.38:
        if is_single_phase:
            return round(min(phase_cap, cfg_kw / 3.0 if cfg_kw > 7.5 else cfg_kw), 2)
        # Default vehicle OBC on 22 kW wallboxes is typically 11 kW unless higher rate was observed
        return round(min(cfg_kw, DEFAULT_WALLBOX_NOMINAL_KW), 2)

    return 3.7 if is_single_phase else DEFAULT_WALLBOX_NOMINAL_KW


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

    # Integrate active power-transfer time (excluding 0 kW SuspendedEV / overnight parked intervals)
    active_s = 0.0
    for idx in range(1, len(points)):
        t_prev = _parse_utc_ts(points[idx - 1].get("ts"))
        t_cur = _parse_utc_ts(points[idx].get("ts"))
        if t_prev and t_cur and t_cur > t_prev:
            p_prev = float(points[idx - 1].get("kw", 0.0) or 0.0)
            p_cur = float(points[idx].get("kw", 0.0) or 0.0)
            if max(p_prev, p_cur) > 0.2:
                active_s += t_cur - t_prev
    if len(points) <= 1 and peak_kw > 0.2:
        active_s = float(duration_s)

    charging_duration_s = min(duration_s, max(0, int(round(active_s))))
    if charging_duration_s == 0 and kwh > 0 and duration_s > 0:
        charging_duration_s = duration_s
    idle_s = max(0, duration_s - charging_duration_s)

    if charging_duration_s >= 30 and kwh > 0:
        raw_avg = min(50.0, kwh / (charging_duration_s / 3600.0))
        avg_kw = round(min(peak_kw, raw_avg) if peak_kw > 0 else raw_avg, 2)
    elif points:
        non_zero = [float(p.get("kw", 0.0) or 0.0) for p in points if float(p.get("kw", 0.0) or 0.0) > 0.2]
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
        "charging_duration_seconds": charging_duration_s,
        "idle_seconds": idle_s,
        "kwh": round(kwh, 3),
        "current_kw": current_kw,
        "peak_kw": peak_kw,
        "avg_kw": avg_kw,
        "phases": int(rec.get("phases", 0) or 0),
        "points_count": len(points),
        "points": points,
    }


def _format_cloud_fallback_session(
    cp_id: str,
    cs: Any,
    nominal_kw: float = DEFAULT_WALLBOX_NOMINAL_KW,
) -> dict[str, Any] | None:
    start_dt = _ensure_utc(getattr(cs, "start_time", None))
    if start_dt is None:
        return None
    end_dt = _ensure_utc(getattr(cs, "end_time", None))
    active = end_dt is None
    end_ref = end_dt or datetime.now(timezone.utc)
    duration_s = max(0, int(round((end_ref - start_dt).total_seconds())))
    kwh = round(max(0.0, float(getattr(cs, "total_consumption_kwh", 0.0) or 0.0)), 3)

    start_iso = start_dt.isoformat(timespec="seconds")
    end_iso = end_ref.isoformat(timespec="seconds")
    eff_nom_kw = max(1.38, float(nominal_kw or DEFAULT_WALLBOX_NOMINAL_KW))

    if kwh <= 0 or duration_s <= 0:
        charge_kw = 0.0
        charging_duration_s = 0
        idle_s = duration_s
        points = [
            {"ts": start_iso, "kw": 0.0, "l1": 0.0, "l2": 0.0, "l3": 0.0, "kwh": 0.0, "st": "Preparing"},
            {"ts": end_iso, "kw": 0.0, "l1": 0.0, "l2": 0.0, "l3": 0.0, "kwh": 0.0, "st": "Finishing"},
        ]
    else:
        raw_conn_kw = min(50.0, kwh / max(duration_s / 3600.0, 1.0 / 3600.0))
        est_charge_s = min(duration_s, max(1, int(round((kwh / eff_nom_kw) * 3600.0))))
        has_idle_tail = (duration_s - est_charge_s) >= MIN_IDLE_TAIL_SECONDS and raw_conn_kw < (eff_nom_kw * 0.92)

        if has_idle_tail:
            # Separate active charging block (at nominal kW) from subsequent 0 kW parked/idle duration
            charge_kw = round(eff_nom_kw, 2)
            charging_duration_s = est_charge_s
            idle_s = max(0, duration_s - charging_duration_s)
            charge_end_ts = start_dt.timestamp() + charging_duration_s
            charge_end_iso = datetime.fromtimestamp(charge_end_ts, tz=timezone.utc).isoformat(timespec="seconds")
            taper_ts = min(end_ref.timestamp() - 1, charge_end_ts + min(60.0, max(1.0, idle_s * 0.05)))
            taper_iso = datetime.fromtimestamp(max(charge_end_ts, taper_ts), tz=timezone.utc).isoformat(timespec="seconds")

            points = [
                {"ts": start_iso, "kw": charge_kw, "l1": 0.0, "l2": 0.0, "l3": 0.0, "kwh": 0.0, "st": "Charging"},
                {"ts": charge_end_iso, "kw": charge_kw, "l1": 0.0, "l2": 0.0, "l3": 0.0, "kwh": kwh, "st": "Charging"},
                {"ts": taper_iso, "kw": 0.0, "l1": 0.0, "l2": 0.0, "l3": 0.0, "kwh": kwh, "st": "SuspendedEV"},
                {
                    "ts": end_iso,
                    "kw": 0.0,
                    "l1": 0.0,
                    "l2": 0.0,
                    "l3": 0.0,
                    "kwh": kwh,
                    "st": "SuspendedEV" if active else "Finishing",
                },
            ]
        else:
            # Uninterrupted charging session (unplugged right after or during charging)
            charge_kw = round(raw_conn_kw, 2)
            charging_duration_s = duration_s
            idle_s = 0
            points = [
                {"ts": start_iso, "kw": charge_kw, "l1": 0.0, "l2": 0.0, "l3": 0.0, "kwh": 0.0, "st": "Charging"},
                {
                    "ts": end_iso,
                    "kw": charge_kw if active else 0.0,
                    "l1": 0.0,
                    "l2": 0.0,
                    "l3": 0.0,
                    "kwh": kwh,
                    "st": "Charging" if active else "Finishing",
                },
            ]
            if not active and duration_s > 120 and charge_kw > 0:
                plateau_end = datetime.fromtimestamp(end_ref.timestamp() - 1, tz=timezone.utc).isoformat(timespec="seconds")
                points.insert(
                    1,
                    {"ts": plateau_end, "kw": charge_kw, "l1": 0.0, "l2": 0.0, "l3": 0.0, "kwh": kwh, "st": "Charging"},
                )

    raw_rfid = str(getattr(cs, "rfid", "") or "").strip()
    rfid = raw_rfid if (raw_rfid and raw_rfid != "00000000000000") else "-"
    sid = str(getattr(cs, "id", "")).strip() or None
    conn_id = int(getattr(cs, "connector_id", 1) or 1)
    current_kw = (0.0 if idle_s >= MIN_IDLE_TAIL_SECONDS else charge_kw) if active else 0.0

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
        "charging_duration_seconds": charging_duration_s,
        "idle_seconds": idle_s,
        "kwh": kwh,
        "current_kw": current_kw,
        "peak_kw": charge_kw,
        "avg_kw": charge_kw,
        "phases": 0,
        "points_count": 0,
        "points": points,
    }


async def poll_telemetry_once(
    cfg_getter,
    key_getter,
    store_getter,
    client_cls,
    skip_when_fn=None,
    api_client: Any = None,
) -> bool:
    """Poll owned chargepoint statuses once and record active charging power samples."""
    if skip_when_fn is not None and skip_when_fn():
        log.debug("Background power telemetry poll skipped because MQTT bridge is actively polling")
        return False

    cfg = cfg_getter()
    key = key_getter()
    conn = cfg.get_connection_config(key)
    if not conn.get("is_configured"):
        return False

    any_active = False
    store = store_getter()
    if api_client is not None:
        charge_points = await api_client.get_chargepoints()
        for cp in charge_points or []:
            cp_status = await api_client.get_chargepoint_status(cp.id)
            if store.record_chargepoint_status(cp.id, cp.name or cp.id, cp_status):
                any_active = True
        return any_active

    async with client_cls(
        conn["email"], conn["password"], conn["api_key"], conn["base_url"]
    ) as client:
        charge_points = await client.get_chargepoints()
        for cp in charge_points or []:
            cp_status = await client.get_chargepoint_status(cp.id)
            if store.record_chargepoint_status(cp.id, cp.name or cp.id, cp_status):
                any_active = True
    return any_active


class _BackgroundTelemetryPoller:
    """Maintains a single persistent Charge Amps API session for background telemetry polling."""

    def __init__(
        self,
        cfg_getter,
        key_getter,
        store_getter,
        client_cls,
        skip_when_fn=None,
    ):
        self._cfg_getter = cfg_getter
        self._key_getter = key_getter
        self._store_getter = store_getter
        self._client_cls = client_cls
        self._skip_when_fn = skip_when_fn
        self._client: Any = None
        self._cred_key: tuple[str, str, str, str] | None = None
        self._stop_event = threading.Event()

    async def close_client(self) -> None:
        client = self._client
        self._client = None
        self._cred_key = None
        if client is not None:
            try:
                await client.close_session()
            except Exception:
                pass

    async def poll_step(self) -> bool:
        if self._skip_when_fn is not None and self._skip_when_fn():
            await self.close_client()
            log.debug("Background power telemetry poll skipped because MQTT bridge is actively polling")
            return False

        cfg = self._cfg_getter()
        key = self._key_getter()
        conn = cfg.get_connection_config(key)
        if not conn.get("is_configured"):
            await self.close_client()
            return False

        cred_key = (conn["email"], conn["password"], conn["api_key"], conn["base_url"])
        for attempt in range(2):
            if self._client is None or self._cred_key != cred_key:
                await self.close_client()
                client = self._client_cls(*cred_key)
                await client.init_session()
                self._client = client
                self._cred_key = cred_key
            try:
                return await poll_telemetry_once(
                    self._cfg_getter,
                    self._key_getter,
                    self._store_getter,
                    self._client_cls,
                    skip_when_fn=self._skip_when_fn,
                    api_client=self._client,
                )
            except ClientResponseError as exc:
                await self.close_client()
                if exc.status == 401 and attempt == 0:
                    log.info("Telemetry poller received HTTP 401; re-authenticating and retrying once")
                    continue
                raise
            except Exception:
                await self.close_client()
                raise
        return False


def start_background_telemetry_poller(
    cfg_getter,
    key_getter,
    store_getter,
    client_cls,
    skip_when_fn=None,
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
        poller = _BackgroundTelemetryPoller(
            cfg_getter,
            key_getter,
            store_getter,
            client_cls,
            skip_when_fn=skip_when_fn,
        )
        while not poller._stop_event.is_set():
            is_active = False
            try:
                is_active = loop.run_until_complete(poller.poll_step())
            except Exception as exc:
                log.debug("Background power telemetry poll skipped (%s): %s", type(exc).__name__, exc)
            poller._stop_event.wait(active_sleep if is_active else idle_sleep)

    thread = threading.Thread(target=_runner, name="chargeamps-power-telemetry", daemon=True)
    thread.start()
    log.info(
        "Background power telemetry sampler started (active=%ds, idle=%ds)",
        active_sleep,
        idle_sleep,
    )
    return True
