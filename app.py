from datetime import datetime
import os
from aiohttp import ClientError, ClientResponseError
from dotenv import load_dotenv
from flask import Flask, jsonify, render_template, request, send_file

from chargeampscfgparser import ChargeAmpsCfgParser, DEFAULT_BASE_URL
from chargeampsclient import Client, UNUSED_RFID_SLOT
from utils.utils import (
    get_or_create_encryption_key,
    parse_price_value,
    resolve_config_paths,
)
from xlsxresultwriter import XlsxResult

ENV_PATH, CFG_PATH = resolve_config_paths()
load_dotenv(ENV_PATH)

app = Flask(__name__)
app.config["TEMPLATES_AUTO_RELOAD"] = True


def _get_cfg() -> ChargeAmpsCfgParser:
    _, cfg_path = resolve_config_paths()
    return ChargeAmpsCfgParser(cfg_path)


def _safe_connection_payload(conn: dict) -> dict:
    return {
        "email": conn["email"],
        "base_url": conn["base_url"],
        "has_password": conn["has_password"],
        "has_api_key": conn["has_api_key"],
        "masked_api_key": conn["masked_api_key"],
        "is_configured": conn["is_configured"],
    }


def _format_api_error(exc: Exception) -> tuple[str, int]:
    if isinstance(exc, ClientResponseError):
        if exc.status in (401, 403):
            return (
                f"Authentifizierung fehlgeschlagen (HTTP {exc.status}). Bitte E-Mail, Passwort und API-Key prüfen.",
                401,
            )
        if exc.status == 404:
            return (
                f"API-Endpunkt nicht gefunden (HTTP 404). Bitte die Base URL prüfen.",
                400,
            )
        return (f"Charge Amps API-Fehler (HTTP {exc.status}): {exc.message}", 502)
    if isinstance(exc, ClientError):
        return (f"Verbindungsfehler zur Charge Amps API: {exc}", 502)
    return (f"Unerwarteter Fehler: {exc}", 500)


def _parse_date_range(start_str: str, end_str: str) -> tuple[datetime, datetime]:
    start_dt = datetime.strptime(start_str.strip(), "%Y-%m-%d").replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    end_dt = datetime.strptime(end_str.strip(), "%Y-%m-%d").replace(
        hour=23, minute=59, second=59, microsecond=999999
    )
    if end_dt < start_dt:
        raise ValueError("Das Enddatum darf nicht vor dem Startdatum liegen.")
    return start_dt, end_dt


async def _fetch_filtered_sessions(
    conn: dict,
    start_dt: datetime,
    end_dt: datetime,
    rfid: str | None = None,
    charge_point_id: str | None = None,
    connector_id: str | int | None = None,
):
    async with Client(
        conn["email"], conn["password"], conn["api_key"], conn["base_url"]
    ) as client:
        charge_points = await client.get_chargepoints()
        if not charge_points:
            raise LookupError("Keine Ladestationen (ChargePoints) im Account gefunden.")

        target_cp = charge_points[0]
        if charge_point_id:
            for cp in charge_points:
                if str(cp.id) == str(charge_point_id):
                    target_cp = cp
                    break

        conn_str = str(connector_id).strip().lower() if connector_id is not None else "all"
        if conn_str and conn_str not in ("all", "", "none"):
            sessions = await client.get_connector_chargingsessions(
                charge_point_id=target_cp.id,
                connector_id=int(conn_str),
                start_time=start_dt,
                end_time=end_dt,
            )
        else:
            sessions = await client.get_chargingsessions(
                charge_point_id=target_cp.id,
                start_time=start_dt,
                end_time=end_dt,
            )

        rfid_clean = (rfid or "").strip()
        if rfid_clean and rfid_clean.lower() != "all":
            sessions = [
                s
                for s in sessions
                if (s.rfid or "").strip().lower() == rfid_clean.lower()
            ]

        sessions.sort(
            key=lambda s: s.start_time.timestamp() if s.start_time else 0.0
        )
        return sessions, target_cp


@app.route("/", methods=["GET", "POST"])
async def index():
    cfg = _get_cfg()
    key = get_or_create_encryption_key()
    conn = cfg.get_connection_config(key)
    saved_price = cfg.get_price_kwh()

    if request.method == "POST":
        if not conn["is_configured"]:
            return (
                jsonify({"error": "Bitte zuerst die API-Verbindung konfigurieren."}),
                400,
            )
        try:
            rfid = request.form.get("rfid", "")
            start_dt, end_dt = _parse_date_range(
                request.form["start_date"], request.form["end_date"]
            )
            raw_price = request.form.get("price_kwh")
            price_kwh = (
                parse_price_value(raw_price)
                if (raw_price is not None and raw_price.strip() != "")
                else saved_price
            )
            if price_kwh is None:
                price_kwh = 0.0

            sessions, _ = await _fetch_filtered_sessions(
                conn=conn,
                start_dt=start_dt,
                end_dt=end_dt,
                rfid=rfid,
                charge_point_id=request.form.get("charge_point_id"),
                connector_id=request.form.get("connector_id"),
            )
            output = XlsxResult().gen_output_file(sessions, price_kwh)
            return send_file(
                output,
                as_attachment=True,
                download_name=(
                    f"charging_sessions_{start_dt.strftime('%Y-%m-%d')}_to_{end_dt.strftime('%Y-%m-%d')}.xlsx"
                ),
                mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        except LookupError as exc:
            return jsonify({"error": str(exc)}), 404
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except Exception as exc:
            msg, status = _format_api_error(exc)
            return jsonify({"error": msg}), status

    return render_template(
        "index.html",
        connection=_safe_connection_payload(conn),
        price_kwh=saved_price,
        default_base_url=DEFAULT_BASE_URL,
    )


@app.route("/api/config", methods=["GET"])
def api_get_config():
    cfg = _get_cfg()
    key = get_or_create_encryption_key()
    conn = cfg.get_connection_config(key)
    price_kwh = cfg.get_price_kwh()
    return jsonify({
        "connection": _safe_connection_payload(conn),
        "pricing": {
            "price_kwh": price_kwh,
            "is_configured": price_kwh is not None,
        },
    })


@app.route("/api/config/price", methods=["POST"])
def api_save_price():
    data = request.get_json(silent=True) or request.form
    raw_price = data.get("price_kwh")
    try:
        saved = _get_cfg().save_price_kwh(raw_price)
        return jsonify({
            "ok": True,
            "price_kwh": saved,
            "message": "Strompreis erfolgreich gespeichert.",
        })
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


@app.route("/api/config/connection", methods=["POST"])
def api_save_connection():
    data = request.get_json(silent=True) or request.form
    cfg = _get_cfg()
    key = get_or_create_encryption_key()
    current = cfg.get_connection_config(key)

    email = (data.get("email") if "email" in data else current["email"]) or ""
    email = email.strip()
    password = data.get("password") or ""
    api_key = (data.get("api_key") or "").strip()
    base_url = (data.get("base_url") or DEFAULT_BASE_URL).strip()

    if not email:
        return jsonify({"ok": False, "error": "Bitte eine E-Mail-Adresse eingeben."}), 400
    if not password and not current["has_password"]:
        return jsonify({"ok": False, "error": "Bitte ein Passwort eingeben."}), 400
    if not api_key and not current["has_api_key"]:
        return jsonify({"ok": False, "error": "Bitte einen API-Key eingeben."}), 400
    if not base_url.startswith(("http://", "https://")):
        return (
            jsonify({
                "ok": False,
                "error": "Die Base URL muss mit http:// oder https:// beginnen.",
            }),
            400,
        )

    updated = cfg.save_connection_config(
        email=email,
        password=password,
        api_key=api_key,
        base_url=base_url,
        key=key,
    )
    return jsonify({
        "ok": True,
        "connection": _safe_connection_payload(updated),
        "message": "Verbindungs- und API-Einstellungen gespeichert.",
    })


@app.route("/api/config/test", methods=["POST"])
async def api_test_connection():
    data = request.get_json(silent=True) or request.form or {}
    cfg = _get_cfg()
    key = get_or_create_encryption_key()
    current = cfg.get_connection_config(key)

    email = (data.get("email") or current["email"] or "").strip()
    password = data.get("password") or current["password"] or ""
    api_key = (data.get("api_key") or current["api_key"] or "").strip()
    base_url = (data.get("base_url") or current["base_url"] or DEFAULT_BASE_URL).strip()

    if not (email and password and api_key):
        return (
            jsonify({
                "ok": False,
                "error": "Für den Verbindungstest werden E-Mail, Passwort und API-Key benötigt.",
            }),
            400,
        )
    if not base_url.startswith(("http://", "https://")):
        return (
            jsonify({
                "ok": False,
                "error": "Die Base URL muss mit http:// oder https:// beginnen.",
            }),
            400,
        )

    try:
        async with Client(email, password, api_key, base_url) as client:
            charge_points = await client.get_chargepoints()
            cp_list = [
                {
                    "id": cp.id,
                    "name": cp.name,
                    "type": cp.type,
                    "connectors": [c.connector_id for c in (cp.connectors or [])],
                }
                for cp in charge_points
            ]
            return jsonify({
                "ok": True,
                "email": email,
                "chargepoints": cp_list,
                "message": f"Verbindung erfolgreich! {len(cp_list)} Ladestation(en) gefunden.",
            })
    except Exception as exc:
        msg, status = _format_api_error(exc)
        return jsonify({"ok": False, "error": msg}), status


@app.route("/api/metadata", methods=["POST", "GET"])
async def api_metadata():
    """Fetch chargepoints, connectors, and known RFID tags in one request."""
    cfg = _get_cfg()
    key = get_or_create_encryption_key()
    conn = cfg.get_connection_config(key)
    if not conn["is_configured"]:
        return (
            jsonify({"error": "Bitte zuerst die API-Verbindung konfigurieren."}),
            400,
        )

    try:
        async with Client(
            conn["email"], conn["password"], conn["api_key"], conn["base_url"]
        ) as client:
            charge_points = await client.get_chargepoints()
            if not charge_points:
                return jsonify({"chargepoints": [], "tags": []})

            cp_payload = []
            all_tags = []
            for cp in charge_points:
                cp_payload.append({
                    "id": cp.id,
                    "name": cp.name or cp.id,
                    "type": cp.type,
                    "connectors": [c.connector_id for c in (cp.connectors or [])],
                })
                tags = await client.get_registered_rfid_tags(cp.id)
                for tag in tags:
                    if tag and tag != UNUSED_RFID_SLOT and tag not in all_tags:
                        all_tags.append(tag)

            return jsonify({"chargepoints": cp_payload, "tags": all_tags})
    except Exception as exc:
        msg, status = _format_api_error(exc)
        return jsonify({"error": msg}), status


@app.route("/get_rfid_tags", methods=["POST"])
async def get_rfid_tags():
    """Backwards-compatible endpoint returning RFID tags."""
    cfg = _get_cfg()
    key = get_or_create_encryption_key()
    conn = cfg.get_connection_config(key)
    if not conn["is_configured"]:
        return jsonify({"error": "Bitte zuerst die API-Verbindung konfigurieren."}), 400

    try:
        async with Client(
            conn["email"], conn["password"], conn["api_key"], conn["base_url"]
        ) as client:
            charge_points = await client.get_chargepoints()
            if charge_points:
                rfid_tags = await client.get_registered_rfid_tags(charge_points[0].id)
                return jsonify({"tags": rfid_tags})
            return jsonify({"error": "Keine Ladestationen gefunden."}), 404
    except Exception as exc:
        msg, status = _format_api_error(exc)
        return jsonify({"error": msg}), status


@app.route("/api/sessions", methods=["POST"])
async def api_sessions():
    """Fetch charging sessions as JSON for instant preview and dynamic price calculation."""
    data = request.get_json(silent=True) or request.form or {}
    cfg = _get_cfg()
    key = get_or_create_encryption_key()
    conn = cfg.get_connection_config(key)
    if not conn["is_configured"]:
        return (
            jsonify({"error": "Bitte zuerst die API-Verbindung konfigurieren."}),
            400,
        )

    try:
        start_dt, end_dt = _parse_date_range(
            data.get("start_date", ""), data.get("end_date", "")
        )
        sessions, cp = await _fetch_filtered_sessions(
            conn=conn,
            start_dt=start_dt,
            end_dt=end_dt,
            rfid=data.get("rfid"),
            charge_point_id=data.get("charge_point_id"),
            connector_id=data.get("connector_id"),
        )
        items = []
        total_kwh = 0.0
        for s in sessions:
            kwh = float(s.total_consumption_kwh or 0.0)
            total_kwh += kwh
            items.append({
                "id": s.id,
                "connector_id": s.connector_id,
                "rfid": s.rfid or "-",
                "kwh": round(kwh, 3),
                "start_time": s.start_time.isoformat() if s.start_time else None,
                "end_time": s.end_time.isoformat() if s.end_time else None,
            })
        return jsonify({
            "ok": True,
            "chargepoint": {"id": cp.id, "name": cp.name},
            "count": len(items),
            "total_kwh": round(total_kwh, 3),
            "sessions": items,
        })
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        msg, status = _format_api_error(exc)
        return jsonify({"error": msg}), status


@app.route("/api/export", methods=["POST"])
async def api_export():
    """Export filtered charging sessions to Excel (.xlsx) with independent price."""
    data = request.get_json(silent=True) or request.form or {}
    cfg = _get_cfg()
    key = get_or_create_encryption_key()
    conn = cfg.get_connection_config(key)
    if not conn["is_configured"]:
        return (
            jsonify({"error": "Bitte zuerst die API-Verbindung konfigurieren."}),
            400,
        )

    try:
        start_dt, end_dt = _parse_date_range(
            data.get("start_date", ""), data.get("end_date", "")
        )
        raw_price = data.get("price_kwh")
        price_kwh = (
            parse_price_value(raw_price)
            if (raw_price is not None and str(raw_price).strip() != "")
            else cfg.get_price_kwh()
        )
        if price_kwh is None or price_kwh < 0:
            return (
                jsonify({
                    "error": "Bitte einen gültigen Strompreis (ct/kWh) eingeben."
                }),
                400,
            )

        sessions, _ = await _fetch_filtered_sessions(
            conn=conn,
            start_dt=start_dt,
            end_dt=end_dt,
            rfid=data.get("rfid"),
            charge_point_id=data.get("charge_point_id"),
            connector_id=data.get("connector_id"),
        )
        output = XlsxResult().gen_output_file(sessions, price_kwh)
        rfid_suffix = (data.get("rfid") or "alle").strip() or "alle"
        filename = (
            f"ladevorgaenge_{rfid_suffix}_{start_dt.strftime('%Y-%m-%d')}_bis_{end_dt.strftime('%Y-%m-%d')}.xlsx"
        )
        return send_file(
            output,
            as_attachment=True,
            download_name=filename,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        msg, status = _format_api_error(exc)
        return jsonify({"error": msg}), status


@app.route("/config", methods=["GET"])
def show_config_form():
    cfg = _get_cfg()
    key = get_or_create_encryption_key()
    conn = cfg.get_connection_config(key)
    price_kwh = cfg.get_price_kwh()
    return render_template(
        "config.html",
        connection=_safe_connection_payload(conn),
        price_kwh=price_kwh,
        default_base_url=DEFAULT_BASE_URL,
    )


@app.route("/generate_cfg", methods=["POST"])
def generate_cfg():
    """Backwards-compatible form handler that respects decoupled fields."""
    cfg = _get_cfg()
    key = get_or_create_encryption_key()
    email = request.form.get("email", "").strip()
    password = request.form.get("password", "")
    api_key = request.form.get("api_key", "").strip()
    base_url = request.form.get("base_url", DEFAULT_BASE_URL).strip() or DEFAULT_BASE_URL
    price_raw = request.form.get("price_kwh", "").strip()

    conn = cfg.save_connection_config(
        email=email,
        password=password,
        api_key=api_key,
        base_url=base_url,
        key=key,
    )
    if price_raw:
        cfg.save_price_kwh(price_raw)

    return render_template(
        "config.html",
        success=True,
        connection=_safe_connection_payload(conn),
        price_kwh=cfg.get_price_kwh(),
        default_base_url=DEFAULT_BASE_URL,
    )


if __name__ == "__main__":
    host = os.getenv("HOST", "127.0.0.1")
    port = int(os.getenv("PORT", "5000"))
    app.run(host=host, port=port, debug=False)
