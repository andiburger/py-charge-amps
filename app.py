from datetime import datetime, timedelta, timezone
import hmac
import os
import re
import secrets
import time
from types import SimpleNamespace
from urllib.parse import urlparse
from aiohttp import ClientError, ClientResponseError
from dotenv import load_dotenv
from flask import (
    Flask,
    Response,
    g,
    has_request_context,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    session,
)
from flask.sessions import SecureCookieSessionInterface
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix

from chargeampscfgparser import ChargeAmpsCfgParser, DEFAULT_BASE_URL
from chargeampsclient import Client, UNUSED_RFID_SLOT
from chargeampsdata import RfidTagCreate, UserCreate
from exportwriters import CsvResult, PdfResult
from utils.auth import (
    LoginRateLimiter,
    UserStore,
    b64url_encode,
    get_or_create_flask_secret_key,
    password_version,
    resolve_users_path,
    verify_password,
    verify_webauthn_assertion,
    verify_webauthn_registration,
)
from utils.i18n import (
    DEFAULT_LANGUAGE,
    SUPPORTED_LANGUAGES,
    TRANSLATIONS,
    normalize_language,
    translate,
)
from utils.logging_setup import get_logger, setup_logging
from utils.oidc import (
    build_authorization_url,
    build_discovery_url,
    exchange_code_and_verify,
    fetch_oidc_discovery,
    generate_pkce_pair,
)
from utils.mqtt_ha import ChargeAmpsMqttBridge, test_mqtt_connection
from utils.power_telemetry import (
    PowerTelemetryStore,
    extract_connector_power_metrics,
    resolve_telemetry_path,
    start_background_telemetry_poller,
)
from utils.utils import (
    build_export_filename,
    get_app_timezone,
    get_or_create_encryption_key,
    parse_price_value,
    resolve_config_paths,
    resolve_price_for_date,
    sanitize_filename_token,
    validate_base_url,
)
from xlsxresultwriter import XlsxResult

ENV_PATH, CFG_PATH = resolve_config_paths()
load_dotenv(ENV_PATH)

setup_logging()
log = get_logger("app")
APP_VERSION = os.getenv("APP_VERSION", "dev")
log.info(
    "Starting py-charge-amps version=%s env_file=%s cfg_file=%s user_auth=enabled basic_auth=%s",
    APP_VERSION,
    ENV_PATH,
    CFG_PATH,
    "enabled" if os.getenv("APP_PASSWORD") else "disabled",
)

class _HttpsAwareSessionInterface(SecureCookieSessionInterface):
    """Automatically mark session cookies `Secure` whenever the request arrives over HTTPS."""

    def get_cookie_secure(self, app: Flask) -> bool:
        return bool(super().get_cookie_secure(app) or (has_request_context() and request.is_secure))


app = Flask(__name__)
app.session_interface = _HttpsAwareSessionInterface()
app.secret_key = get_or_create_flask_secret_key(ENV_PATH)
app.config["TEMPLATES_AUTO_RELOAD"] = True
app.config["MAX_CONTENT_LENGTH"] = 64 * 1024  # 64 KiB max request payload
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = bool(
    os.getenv("TLS_CERT_FILE") and os.getenv("TLS_KEY_FILE")
)
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=30)

if os.getenv("TRUST_PROXY", "").lower() in ("1", "true", "yes"):
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)  # type: ignore[assignment]

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
ORG_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
RFID_TAG_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_VALID_RFID_FORMATS = ("Hex", "Dec", "ReverseDec")
login_limiter = LoginRateLimiter(max_failures=8, window_seconds=300)

PUBLIC_AUTH_PATHS = {
    "/login",
    "/setup",
    "/api/auth/setup",
    "/api/auth/login",
    "/api/auth/logout",
    "/api/auth/passkey/login/options",
    "/api/auth/passkey/login/verify",
    "/api/auth/oidc/login",
    "/api/auth/oidc/callback",
    "/api/config/language",
}
ADMIN_ONLY_PREFIXES = (
    "/config",
    "/generate_cfg",
    "/api/config/connection",
    "/api/config/oidc",
    "/api/config/mqtt",
    "/api/config/organisations",
    "/api/config/test",
    "/api/config/price",
    "/api/config/rfid_alias",
    "/api/users",
)


def _get_cfg() -> ChargeAmpsCfgParser:
    _, cfg_path = resolve_config_paths()
    return ChargeAmpsCfgParser(cfg_path)


def _get_user_store() -> UserStore:
    return UserStore(resolve_users_path())


def _get_telemetry_store() -> PowerTelemetryStore:
    return PowerTelemetryStore(resolve_telemetry_path())


mqtt_bridge = ChargeAmpsMqttBridge(
    _get_cfg,
    get_or_create_encryption_key,
    _get_telemetry_store,
    Client,
)
mqtt_bridge.start_if_enabled()

start_background_telemetry_poller(
    _get_cfg,
    get_or_create_encryption_key,
    _get_telemetry_store,
    Client,
    skip_when_fn=mqtt_bridge.is_actively_polling,
)


def _request_data() -> dict:
    """Safely extract a dictionary payload from JSON object, form data, or query args."""
    parsed = request.get_json(silent=True)
    if isinstance(parsed, dict):
        return parsed
    if request.form:
        return dict(request.form)
    if request.args:
        return dict(request.args)
    return {}


def _webauthn_rp_and_origin() -> tuple[str, str]:
    rp_id = os.getenv("WEBAUTHN_RP_ID") or request.host.split(":")[0].strip("[]")
    origin = os.getenv("WEBAUTHN_ORIGIN") or f"{request.scheme}://{request.host}"
    return rp_id, origin


def _resolve_request_lang(cfg: ChargeAmpsCfgParser | None = None, payload: dict | None = None) -> str:
    """Resolve UI/API language from explicit payload, query, header, saved config, or Accept-Language."""
    if payload and payload.get("lang"):
        return normalize_language(payload.get("lang"))
    if request.args.get("lang"):
        return normalize_language(request.args.get("lang"))
    header_lang = request.headers.get("X-Language")
    if header_lang:
        return normalize_language(header_lang)
    sess_lang = session.get("ui_lang")
    if sess_lang:
        return normalize_language(sess_lang)
    active_cfg = cfg or _get_cfg()
    saved_lang = active_cfg.get_language()
    if saved_lang:
        return saved_lang
    best_match = request.accept_languages.best_match(SUPPORTED_LANGUAGES)
    return normalize_language(best_match or DEFAULT_LANGUAGE)


def _establish_user_session(store: UserStore, user_id: str) -> None:
    """Bind authenticated session to user ID and current password hash version."""
    raw = store.get_by_id(user_id)
    session.clear()
    session["user_id"] = user_id
    if raw:
        session["pwd_ver"] = password_version(raw.get("password_hash"))
    session.permanent = True


def _check_same_origin_csrf() -> bool:
    """Verify Origin/Referer on state-changing requests when provided by the browser."""
    if request.method not in ("POST", "PUT", "DELETE", "PATCH"):
        return True
    expected_origins = {f"{request.scheme}://{request.host}"}
    explicit_origin = os.getenv("WEBAUTHN_ORIGIN")
    if explicit_origin:
        expected_origins.add(explicit_origin.rstrip("/"))

    origin = (request.headers.get("Origin") or "").strip()
    if origin and origin != "null":
        return origin.rstrip("/") in expected_origins
    if origin == "null":
        return False

    referer = (request.headers.get("Referer") or "").strip()
    if referer:
        parsed = urlparse(referer)
        if parsed.scheme and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}" in expected_origins
    return True


@app.before_request
def _enforce_authentication() -> Response | None:
    if request.path == "/healthz" or request.path.startswith("/static/"):
        return None

    if not _check_same_origin_csrf():
        log.warning("CSRF origin check failed: ip=%s path=%s", request.remote_addr, request.path)
        return jsonify({"ok": False, "error": "Cross-origin request rejected."}), 403

    # Optional extra HTTP Basic Auth wall if APP_PASSWORD is set
    expected_password = os.getenv("APP_PASSWORD", "")
    if expected_password:
        expected_username = os.getenv("APP_USERNAME", "")
        auth = request.authorization
        basic_ok = False
        if auth is not None:
            user_ok = (
                hmac.compare_digest(auth.username or "", expected_username)
                if expected_username
                else True
            )
            pass_ok = hmac.compare_digest(auth.password or "", expected_password)
            basic_ok = user_ok and pass_ok
        if not basic_ok:
            if auth is not None:
                log.warning(
                    "Basic auth rejected: ip=%s path=%s", request.remote_addr, request.path
                )
            else:
                log.debug(
                    "Basic auth challenge: ip=%s path=%s", request.remote_addr, request.path
                )
            return Response(
                translate("err_auth_required", DEFAULT_LANGUAGE),
                401,
                {"WWW-Authenticate": 'Basic realm="Charge Amps Extractor"'},
            )

    store = _get_user_store()
    lang = _resolve_request_lang()
    is_api = request.path.startswith("/api/") or request.path == "/get_rfid_tags" or request.method != "GET"

    if not store.has_users():
        g.current_user = None
        if request.path in (
            "/setup",
            "/api/auth/setup",
            "/api/auth/oidc/login",
            "/api/auth/oidc/callback",
            "/api/config/language",
        ):
            return None
        if is_api:
            return (
                jsonify({"ok": False, "error": translate("err_setup_required", lang), "setup_required": True}),
                401,
            )
        return redirect("/setup")

    session_uid = session.get("user_id")
    raw_user = store.get_by_id(session_uid) if session_uid else None
    if raw_user is not None:
        expected_ver = password_version(raw_user.get("password_hash"))
        sess_ver = session.get("pwd_ver")
        if sess_ver is not None and not hmac.compare_digest(str(sess_ver), expected_ver):
            raw_user = None
    if raw_user is None:
        session.pop("user_id", None)
        session.pop("pwd_ver", None)
        g.current_user = None
        if request.path == "/setup":
            return redirect("/login")
        if request.path == "/api/auth/setup":
            return jsonify({"ok": False, "error": translate("err_forbidden_admin", lang)}), 403
        if request.path in PUBLIC_AUTH_PATHS:
            return None
        if is_api:
            return (
                jsonify({"ok": False, "error": translate("err_auth_required", lang), "auth_required": True}),
                401,
            )
        return redirect("/login")

    g.current_user = UserStore._to_safe_user(raw_user)
    if request.path in ("/login", "/setup") and request.method == "GET":
        return redirect("/")
    if request.path == "/api/auth/setup":
        return jsonify({"ok": False, "error": translate("err_forbidden_admin", lang)}), 403

    if g.current_user["role"] != "admin":
        if request.path == "/api/config" or any(
            request.path.startswith(p) for p in ADMIN_ONLY_PREFIXES
        ):
            if request.path == "/config" and request.method == "GET":
                return redirect("/")
            return jsonify({"ok": False, "error": translate("err_forbidden_admin", lang)}), 403
    return None


@app.after_request
def _apply_security_headers(response: Response) -> Response:
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("X-Permitted-Cross-Domain-Policies", "none")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault(
        "Permissions-Policy",
        "camera=(), microphone=(), geolocation=(), payment=(), publickey-credentials-get=(self)",
    )
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; form-action 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'self'",
    )
    if request.is_secure:
        response.headers.setdefault(
            "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
        )
    if not request.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.errorhandler(HTTPException)
def _handle_http_exception(exc: HTTPException):
    if request.path.startswith("/api/"):
        return jsonify({"ok": False, "error": exc.description}), exc.code or 500
    return exc


@app.route("/healthz", methods=["GET"])
def healthz():
    return jsonify({"status": "ok"}), 200


def _safe_connection_payload(conn: dict, include_admin_details: bool = True) -> dict:
    if not include_admin_details:
        return {
            "email": "",
            "base_url": DEFAULT_BASE_URL,
            "has_password": False,
            "has_api_key": False,
            "masked_api_key": "",
            "is_configured": conn["is_configured"],
        }
    return {
        "email": conn["email"],
        "base_url": conn["base_url"],
        "has_password": conn["has_password"],
        "has_api_key": conn["has_api_key"],
        "masked_api_key": conn["masked_api_key"],
        "is_configured": conn["is_configured"],
    }


def _oidc_redirect_uri() -> str:
    explicit = (os.getenv("OIDC_REDIRECT_URI") or "").strip()
    if explicit:
        return explicit
    return f"{request.scheme}://{request.host}/api/auth/oidc/callback"


def _safe_oidc_payload(oidc_cfg: dict, include_admin_details: bool = True) -> dict:
    if not include_admin_details:
        return {
            "is_active": oidc_cfg["is_active"],
            "provider_name": oidc_cfg["provider_name"],
        }
    return {
        "enabled": oidc_cfg["enabled"],
        "env_forced_off": oidc_cfg["env_forced_off"],
        "provider_name": oidc_cfg["provider_name"],
        "issuer_url": oidc_cfg["issuer_url"],
        "client_id": oidc_cfg["client_id"],
        "has_client_secret": oidc_cfg["has_client_secret"],
        "masked_client_secret": oidc_cfg["masked_client_secret"],
        "admin_group": oidc_cfg["admin_group"],
        "auto_create_users": oidc_cfg["auto_create_users"],
        "is_configured": oidc_cfg["is_configured"],
        "is_active": oidc_cfg["is_active"],
        "redirect_uri": _oidc_redirect_uri(),
    }


def _safe_mqtt_payload(mqtt_cfg: dict, include_admin_details: bool = True) -> dict:
    runtime = mqtt_bridge.get_status()
    if not include_admin_details:
        return {
            "is_active": mqtt_cfg["is_active"],
        }
    return {
        "enabled": mqtt_cfg["enabled"],
        "env_forced_off": mqtt_cfg["env_forced_off"],
        "host": mqtt_cfg["host"],
        "port": mqtt_cfg["port"],
        "username": mqtt_cfg["username"],
        "has_password": mqtt_cfg["has_password"],
        "masked_password": mqtt_cfg["masked_password"],
        "use_tls": mqtt_cfg["use_tls"],
        "discovery_prefix": mqtt_cfg["discovery_prefix"],
        "base_topic": mqtt_cfg["base_topic"],
        "poll_interval": mqtt_cfg["poll_interval"],
        "client_id": mqtt_cfg["client_id"],
        "is_configured": mqtt_cfg["is_configured"],
        "is_active": mqtt_cfg["is_active"],
        "runtime": runtime,
    }


def _format_api_error(exc: Exception, lang: str) -> tuple[str, int]:
    where = request.path if has_request_context() else "-"
    if isinstance(exc, ClientResponseError):
        log.warning(
            "Upstream API error on %s: HTTP %s (%s)", where, exc.status, type(exc).__name__
        )
        if exc.status in (401, 403):
            return translate("err_auth_failed", lang, status=exc.status), 401
        if exc.status == 404:
            return translate("err_endpoint_not_found", lang), 400
        return translate("err_upstream_api", lang, status=exc.status), 502
    if isinstance(exc, ClientError):
        log.warning("Upstream connection error on %s: %s: %s", where, type(exc).__name__, exc)
        return translate("err_upstream_connect", lang), 502
    log.exception("Unhandled error on %s", where)
    return translate("err_unexpected", lang), 500


def _parse_date_range(start_str: str | None, end_str: str | None, lang: str) -> tuple[datetime, datetime]:
    if not start_str or not end_str:
        raise ValueError(translate("err_date_format", lang))
    local_tz = get_app_timezone()
    try:
        start_dt = datetime.strptime(start_str.strip(), "%Y-%m-%d").replace(
            hour=0, minute=0, second=0, microsecond=0, tzinfo=local_tz
        )
        end_dt = datetime.strptime(end_str.strip(), "%Y-%m-%d").replace(
            hour=23, minute=59, second=59, microsecond=999999, tzinfo=local_tz
        )
    except ValueError as exc:
        raise ValueError(translate("err_date_format", lang)) from exc

    if end_dt < start_dt:
        raise ValueError(translate("err_end_before_start", lang))
    return start_dt, end_dt


def _is_admin() -> bool:
    return bool(getattr(g, "current_user", None) and g.current_user.get("role") == "admin")


def _validate_org_scope(
    cfg: ChargeAmpsCfgParser, raw_org_id: str | None, lang: str
) -> str | None:
    """Validate optional organisation scope; returns None for private wallboxes."""
    org_id = str(raw_org_id or "").strip()
    if not org_id:
        return None
    if not cfg.get_organisations_config().get("enabled"):
        raise PermissionError(translate("err_org_disabled", lang))
    if not ORG_ID_RE.match(org_id):
        raise ValueError(translate("err_invalid_org_id", lang))
    return org_id


async def _fetch_filtered_sessions(
    conn: dict,
    start_dt: datetime,
    end_dt: datetime,
    lang: str,
    rfid: str | None = None,
    charge_point_id: str | None = None,
    connector_id: str | int | None = None,
    organisation_id: str | None = None,
):
    async with Client(
        conn["email"], conn["password"], conn["api_key"], conn["base_url"]
    ) as client:
        rfid_clean = (rfid or "").strip()
        if organisation_id:
            org_cps = await client.get_organisation_chargepoints(organisation_id) or []
            org_name = organisation_id
            try:
                org_obj = await client.get_organisation(organisation_id)
                if getattr(org_obj, "name", None):
                    org_name = str(org_obj.name)
            except Exception:
                pass

            sessions = await client.get_organisation_chargingsessions(
                organisation_id,
                start_time=start_dt,
                end_time=end_dt,
                rfid=rfid_clean if (rfid_clean and rfid_clean.lower() != "all") else None,
            ) or []

            cp_str = str(charge_point_id or "").strip()
            if cp_str and cp_str.lower() not in ("all", "none"):
                sessions = [s for s in sessions if str(s.charge_point_id) == cp_str]
                target_cp = next(
                    (cp for cp in org_cps if str(cp.id) == cp_str),
                    SimpleNamespace(id=cp_str, name=cp_str),
                )
            else:
                target_cp = SimpleNamespace(id=organisation_id, name=org_name)

            conn_str = str(connector_id).strip().lower() if connector_id is not None else "all"
            if conn_str and conn_str not in ("all", "", "none"):
                try:
                    parsed_connector = int(conn_str)
                except ValueError as exc:
                    raise ValueError(translate("err_invalid_connector", lang)) from exc
                if parsed_connector < 1:
                    raise ValueError(translate("err_invalid_connector", lang))
                sessions = [s for s in sessions if int(s.connector_id) == parsed_connector]

            if rfid_clean and rfid_clean.lower() != "all":
                sessions = [
                    s
                    for s in sessions
                    if (s.rfid or "").strip().lower() == rfid_clean.lower()
                ]

            sessions.sort(key=lambda s: s.start_time.timestamp() if s.start_time else 0.0)
            return sessions, target_cp

        charge_points = await client.get_chargepoints()
        if not charge_points:
            raise LookupError(translate("err_no_chargepoints", lang))

        target_cp = charge_points[0]
        if charge_point_id:
            for cp in charge_points:
                if str(cp.id) == str(charge_point_id):
                    target_cp = cp
                    break

        conn_str = str(connector_id).strip().lower() if connector_id is not None else "all"
        if conn_str and conn_str not in ("all", "", "none"):
            try:
                parsed_connector = int(conn_str)
            except ValueError as exc:
                raise ValueError(translate("err_invalid_connector", lang)) from exc
            if parsed_connector < 1:
                raise ValueError(translate("err_invalid_connector", lang))
            sessions = await client.get_connector_chargingsessions(
                charge_point_id=target_cp.id,
                connector_id=parsed_connector,
                start_time=start_dt,
                end_time=end_dt,
            )
        else:
            sessions = await client.get_chargingsessions(
                charge_point_id=target_cp.id,
                start_time=start_dt,
                end_time=end_dt,
            )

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
    lang = _resolve_request_lang(cfg)

    if request.method == "POST":
        if not conn["is_configured"]:
            return jsonify({"error": translate("err_not_configured", lang)}), 400
        try:
            rfid = request.form.get("rfid", "")
            start_dt, end_dt = _parse_date_range(
                request.form.get("start_date"), request.form.get("end_date"), lang
            )
            raw_price = request.form.get("price_kwh")
            price_kwh = (
                parse_price_value(raw_price)
                if (raw_price is not None and raw_price.strip() != "")
                else saved_price
            )
            if price_kwh is None:
                price_kwh = 0.0
            if price_kwh < 0:
                return jsonify({"error": translate("err_invalid_price", lang)}), 400

            org_id = _validate_org_scope(cfg, request.form.get("organisation_id"), lang)
            sessions, _ = await _fetch_filtered_sessions(
                conn=conn,
                start_dt=start_dt,
                end_dt=end_dt,
                lang=lang,
                rfid=rfid,
                charge_point_id=request.form.get("charge_point_id"),
                connector_id=request.form.get("connector_id"),
                organisation_id=org_id,
            )
            raw_use_history = request.form.get("use_price_history")
            use_history = (
                True
                if raw_use_history is None
                else str(raw_use_history).strip().lower() not in ("0", "false", "no")
            )
            active_history = cfg.get_price_history() if use_history else None
            output = XlsxResult().gen_output_file(
                sessions,
                price_kwh,
                lang=lang,
                rfid_aliases=cfg.get_rfid_aliases(),
                price_history=active_history,
            )
            rfid_tok = sanitize_filename_token(rfid, fallback=translate("xlsx_filename_all", lang))
            dl_name = build_export_filename(
                translate("xlsx_filename_prefix", lang), start_dt, end_dt, "xlsx", rfid_tok
            )
            return send_file(
                output,
                as_attachment=True,
                download_name=dl_name,
                mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        except PermissionError as exc:
            return jsonify({"error": str(exc)}), 403
        except LookupError as exc:
            return jsonify({"error": str(exc)}), 404
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except Exception as exc:
            msg, status = _format_api_error(exc, lang)
            return jsonify({"error": msg}), status

    is_admin = bool(g.current_user and g.current_user.get("role") == "admin")
    oidc_cfg = cfg.get_oidc_config(key)
    mqtt_cfg = cfg.get_mqtt_config(key)
    org_cfg = cfg.get_organisations_config()
    return render_template(
        "index.html",
        current_user=g.current_user,
        connection=_safe_connection_payload(conn, include_admin_details=is_admin),
        oidc=_safe_oidc_payload(oidc_cfg, include_admin_details=is_admin),
        mqtt=_safe_mqtt_payload(mqtt_cfg, include_admin_details=is_admin),
        organisations=org_cfg,
        price_kwh=saved_price,
        price_history=cfg.get_price_history(),
        rfid_aliases=cfg.get_rfid_aliases(),
        default_base_url=DEFAULT_BASE_URL,
        current_lang=lang,
        t=TRANSLATIONS[lang],
        translations=TRANSLATIONS,
    )


_ALLOWED_OIDC_ERROR_KEYS = {
    "err_oidc_disabled",
    "err_oidc_failed",
    "err_oidc_user_not_allowed",
    "err_too_many_attempts",
}


def _resolve_oidc_error_msg(lang: str) -> str:
    err_key = (request.args.get("oidc_error") or "").strip()
    if err_key in _ALLOWED_OIDC_ERROR_KEYS:
        return translate(err_key, lang)
    return ""


@app.route("/setup", methods=["GET"])
def show_setup_page():
    cfg = _get_cfg()
    lang = _resolve_request_lang(cfg)
    oidc_cfg = cfg.get_oidc_config()
    return render_template(
        "login.html",
        mode="setup",
        has_passkeys=False,
        oidc=_safe_oidc_payload(oidc_cfg, include_admin_details=False),
        initial_error=_resolve_oidc_error_msg(lang),
        current_lang=lang,
        t=TRANSLATIONS[lang],
        translations=TRANSLATIONS,
    )


@app.route("/login", methods=["GET"])
def show_login_page():
    store = _get_user_store()
    cfg = _get_cfg()
    lang = _resolve_request_lang(cfg)
    oidc_cfg = cfg.get_oidc_config()
    return render_template(
        "login.html",
        mode="login",
        has_passkeys=store.has_any_passkeys(),
        oidc=_safe_oidc_payload(oidc_cfg, include_admin_details=False),
        initial_error=_resolve_oidc_error_msg(lang),
        current_lang=lang,
        t=TRANSLATIONS[lang],
        translations=TRANSLATIONS,
    )


@app.route("/api/auth/setup", methods=["POST"])
def api_auth_setup():
    store = _get_user_store()
    data = _request_data()
    lang = _resolve_request_lang(payload=data)
    if store.has_users():
        return jsonify({"ok": False, "error": translate("err_forbidden_admin", lang)}), 403

    try:
        user = store.create_user(
            username=data.get("username", ""),
            password=data.get("password", ""),
            role="admin",
        )
        _establish_user_session(store, user["id"])
        log.info("Initial administrator account created: username=%s", user["username"])
        return jsonify({"ok": True, "user": user})
    except ValueError as exc:
        return jsonify({"ok": False, "error": translate(str(exc), lang)}), 400


@app.route("/api/auth/login", methods=["POST"])
def api_auth_login():
    data = _request_data()
    lang = _resolve_request_lang(payload=data)
    client_ip = request.remote_addr or "unknown"

    if login_limiter.is_limited(client_ip):
        log.warning("Rate-limited login attempt from ip=%s", client_ip)
        return jsonify({"ok": False, "error": translate("err_too_many_attempts", lang)}), 429

    store = _get_user_store()
    user = store.authenticate_password(
        username=data.get("username", ""),
        password=data.get("password", ""),
    )
    if not user:
        login_limiter.record_failure(client_ip)
        log.warning("Failed password login from ip=%s", client_ip)
        return jsonify({"ok": False, "error": translate("err_invalid_credentials", lang)}), 401

    login_limiter.reset(client_ip)
    _establish_user_session(store, user["id"])
    log.info("Password sign-in succeeded: user=%s role=%s", user["username"], user["role"])
    return jsonify({"ok": True, "user": user})


@app.route("/api/auth/logout", methods=["POST"])
def api_auth_logout():
    session.clear()
    return jsonify({"ok": True})


@app.route("/api/auth/oidc/login", methods=["GET"])
async def api_oidc_login():
    cfg = _get_cfg()
    oidc_cfg = cfg.get_oidc_config()
    store = _get_user_store()
    fallback_page = "/login" if store.has_users() else "/setup"

    if not oidc_cfg["is_active"]:
        return redirect(f"{fallback_page}?oidc_error=err_oidc_disabled")

    client_ip = request.remote_addr or "unknown"
    if login_limiter.is_limited(client_ip):
        return redirect(f"{fallback_page}?oidc_error=err_too_many_attempts")

    try:
        discovery = await fetch_oidc_discovery(oidc_cfg["issuer_url"])
        state = b64url_encode(secrets.token_bytes(32))
        nonce = b64url_encode(secrets.token_bytes(32))
        code_verifier, code_challenge = generate_pkce_pair()
        redirect_uri = _oidc_redirect_uri()

        session["oidc_auth"] = {
            "state": state,
            "nonce": nonce,
            "code_verifier": code_verifier,
            "redirect_uri": redirect_uri,
            "ts": time.time(),
        }
        auth_url = build_authorization_url(
            discovery=discovery,
            client_id=oidc_cfg["client_id"],
            redirect_uri=redirect_uri,
            state=state,
            nonce=nonce,
            code_challenge=code_challenge,
        )
        return redirect(auth_url)
    except Exception as exc:
        log.warning("OIDC login initiation failed (%s): %s", type(exc).__name__, exc)
        return redirect(f"{fallback_page}?oidc_error=err_oidc_failed")


@app.route("/api/auth/oidc/callback", methods=["GET"])
async def api_oidc_callback():
    cfg = _get_cfg()
    oidc_cfg = cfg.get_oidc_config()
    store = _get_user_store()
    fallback_page = "/login" if store.has_users() else "/setup"
    client_ip = request.remote_addr or "unknown"

    if not oidc_cfg["is_active"]:
        return redirect(f"{fallback_page}?oidc_error=err_oidc_disabled")

    if login_limiter.is_limited(client_ip):
        return redirect(f"{fallback_page}?oidc_error=err_too_many_attempts")

    oidc_ctx = session.pop("oidc_auth", None)
    if request.args.get("error"):
        log.warning("OIDC provider returned error=%s", request.args.get("error"))
        return redirect(f"{fallback_page}?oidc_error=err_oidc_failed")

    if not oidc_ctx or (time.time() - float(oidc_ctx.get("ts", 0))) > 300:
        return redirect(f"{fallback_page}?oidc_error=err_oidc_failed")

    returned_state = (request.args.get("state") or "").strip()
    code = (request.args.get("code") or "").strip()
    if not code or not returned_state or not hmac.compare_digest(returned_state, oidc_ctx["state"]):
        login_limiter.record_failure(client_ip)
        return redirect(f"{fallback_page}?oidc_error=err_oidc_failed")

    try:
        discovery = await fetch_oidc_discovery(oidc_cfg["issuer_url"])
        identity = await exchange_code_and_verify(
            discovery=discovery,
            client_id=oidc_cfg["client_id"],
            client_secret=oidc_cfg["client_secret"],
            code=code,
            redirect_uri=oidc_ctx["redirect_uri"],
            code_verifier=oidc_ctx["code_verifier"],
            expected_nonce=oidc_ctx["nonce"],
        )
        user = store.find_or_provision_oidc_user(
            sub=identity["sub"],
            issuer=identity["issuer"],
            username_hint=identity["username"],
            email=identity["email"],
            groups=identity["groups"],
            admin_group_spec=oidc_cfg["admin_group"],
            auto_create=oidc_cfg["auto_create_users"],
        )
        login_limiter.reset(client_ip)
        _establish_user_session(store, user["id"])
        log.info(
            "OIDC sign-in succeeded: user=%s role=%s provider=%s",
            user["username"],
            user["role"],
            oidc_cfg["provider_name"],
        )
        return redirect("/")
    except PermissionError:
        log.warning("OIDC sign-in rejected (auto_create_users=false) from ip=%s", client_ip)
        return redirect(f"{fallback_page}?oidc_error=err_oidc_user_not_allowed")
    except Exception as exc:
        login_limiter.record_failure(client_ip)
        log.warning("OIDC callback verification failed from ip=%s (%s): %s", client_ip, type(exc).__name__, exc)
        return redirect(f"{fallback_page}?oidc_error=err_oidc_failed")


@app.route("/api/auth/me", methods=["GET"])
def api_auth_me():
    return jsonify({"ok": True, "user": g.current_user})


@app.route("/api/auth/password", methods=["POST"])
def api_auth_change_password():
    data = _request_data()
    lang = _resolve_request_lang(payload=data)
    store = _get_user_store()
    raw_user = store.get_by_id(g.current_user["id"])
    if not raw_user or not verify_password(
        data.get("current_password", ""), raw_user.get("password_hash", "")
    ):
        return jsonify({"ok": False, "error": translate("err_wrong_current_password", lang)}), 400

    try:
        store.update_password(g.current_user["id"], data.get("new_password", ""))
        updated_raw = store.get_by_id(g.current_user["id"])
        if updated_raw:
            session["pwd_ver"] = password_version(updated_raw.get("password_hash"))
        log.info("Password changed by user=%s", g.current_user["username"])
        return jsonify({"ok": True, "message": translate("ok_password_updated", lang)})
    except ValueError as exc:
        return jsonify({"ok": False, "error": translate(str(exc), lang)}), 400


@app.route("/api/auth/passkey/register/options", methods=["POST"])
def api_passkey_register_options():
    store = _get_user_store()
    raw_user = store.get_by_id(g.current_user["id"])
    rp_id, origin = _webauthn_rp_and_origin()
    challenge = b64url_encode(secrets.token_bytes(32))
    session["webauthn_reg"] = {
        "challenge": challenge,
        "rp_id": rp_id,
        "origin": origin,
        "ts": time.time(),
    }
    exclude_creds = [
        {"type": "public-key", "id": pk["credential_id"]}
        for pk in (raw_user.get("passkeys", []) if raw_user else [])
    ]
    return jsonify({
        "ok": True,
        "publicKey": {
            "challenge": challenge,
            "rp": {"name": "Charge Amps Extractor", "id": rp_id},
            "user": {
                "id": b64url_encode(g.current_user["id"].encode("utf-8")),
                "name": g.current_user["username"],
                "displayName": g.current_user["username"],
            },
            "pubKeyCredParams": [
                {"type": "public-key", "alg": -7},    # ES256 (Face ID / Touch ID)
                {"type": "public-key", "alg": -257},  # RS256 (Windows Hello / Security Keys)
            ],
            "timeout": 60000,
            "attestation": "none",
            "authenticatorSelection": {
                "residentKey": "preferred",
                "userVerification": "required",
            },
            "excludeCredentials": exclude_creds,
        },
    })


@app.route("/api/auth/passkey/register/verify", methods=["POST"])
def api_passkey_register_verify():
    data = _request_data()
    lang = _resolve_request_lang(payload=data)
    reg_ctx = session.pop("webauthn_reg", None)
    if not reg_ctx or (time.time() - float(reg_ctx.get("ts", 0))) > 300:
        return jsonify({"ok": False, "error": translate("err_passkey_failed", lang)}), 400

    try:
        verified = verify_webauthn_registration(
            client_data_b64=data.get("clientDataJSON", ""),
            attestation_b64=data.get("attestationObject", ""),
            expected_challenge=reg_ctx["challenge"],
            expected_origin=reg_ctx["origin"],
            expected_rp_id=reg_ctx["rp_id"],
        )
        store = _get_user_store()
        updated_user = store.add_passkey(
            user_id=g.current_user["id"],
            credential_id=verified["credential_id"],
            public_key_pem=verified["public_key_pem"],
            alg=verified["alg"],
            sign_count=verified["sign_count"],
            label=data.get("label") or "Passkey",
        )
        log.info("Passkey registered for user=%s", g.current_user["username"])
        return jsonify({
            "ok": True,
            "user": updated_user,
            "message": translate("ok_passkey_registered", lang),
        })
    except ValueError as exc:
        err_key = str(exc) if str(exc).startswith("err_") else "err_passkey_failed"
        log.warning("Passkey registration failed for user=%s: %s", g.current_user["username"], exc)
        return jsonify({"ok": False, "error": translate(err_key, lang)}), 400


@app.route("/api/auth/passkey/<credential_id>", methods=["DELETE"])
def api_passkey_delete(credential_id: str):
    lang = _resolve_request_lang()
    store = _get_user_store()
    try:
        updated_user = store.remove_passkey(g.current_user["id"], credential_id)
        log.info("Passkey removed by user=%s", g.current_user["username"])
        return jsonify({
            "ok": True,
            "user": updated_user,
            "message": translate("ok_passkey_removed", lang),
        })
    except LookupError as exc:
        return jsonify({"ok": False, "error": translate(str(exc), lang)}), 404


@app.route("/api/auth/passkey/login/options", methods=["POST"])
def api_passkey_login_options():
    data = _request_data()
    store = _get_user_store()
    rp_id, origin = _webauthn_rp_and_origin()
    challenge = b64url_encode(secrets.token_bytes(32))
    session["webauthn_auth"] = {
        "challenge": challenge,
        "rp_id": rp_id,
        "origin": origin,
        "ts": time.time(),
    }

    username = (data.get("username") or "").strip()
    allow_creds = []
    if username:
        u = store.get_by_username(username)
        if u:
            allow_creds = [
                {
                    "type": "public-key",
                    "id": pk["credential_id"],
                }
                for pk in u.get("passkeys", [])
            ]
    else:
        for u in store.list_users_safe():
            for pk in u.get("passkeys", []):
                allow_creds.append({
                    "type": "public-key",
                    "id": pk["credential_id"],
                })

    return jsonify({
        "ok": True,
        "publicKey": {
            "challenge": challenge,
            "rpId": rp_id,
            "timeout": 60000,
            "userVerification": "required",
            "allowCredentials": allow_creds,
        },
    })


@app.route("/api/auth/passkey/login/verify", methods=["POST"])
def api_passkey_login_verify():
    data = _request_data()
    lang = _resolve_request_lang(payload=data)
    client_ip = request.remote_addr or "unknown"

    if login_limiter.is_limited(client_ip):
        return jsonify({"ok": False, "error": translate("err_too_many_attempts", lang)}), 429

    auth_ctx = session.pop("webauthn_auth", None)
    if not auth_ctx or (time.time() - float(auth_ctx.get("ts", 0))) > 300:
        return jsonify({"ok": False, "error": translate("err_passkey_failed", lang)}), 400

    store = _get_user_store()
    cred_id = (data.get("credentialId") or "").strip()
    found = store.find_by_credential_id(cred_id)
    if not found:
        login_limiter.record_failure(client_ip)
        return jsonify({"ok": False, "error": translate("err_passkey_failed", lang)}), 401

    raw_user, pk = found
    try:
        updated_count = verify_webauthn_assertion(
            client_data_b64=data.get("clientDataJSON", ""),
            authenticator_data_b64=data.get("authenticatorData", ""),
            signature_b64=data.get("signature", ""),
            expected_challenge=auth_ctx["challenge"],
            expected_origin=auth_ctx["origin"],
            expected_rp_id=auth_ctx["rp_id"],
            stored_public_key_pem=pk["public_key_pem"],
            stored_alg=int(pk["alg"]),
            stored_sign_count=int(pk.get("sign_count", 0)),
        )
        store.update_passkey_sign_count(raw_user["id"], cred_id, updated_count)
        login_limiter.reset(client_ip)
        safe_user = UserStore._to_safe_user(raw_user)
        _establish_user_session(store, safe_user["id"])
        log.info("User signed in via passkey: username=%s", safe_user["username"])
        return jsonify({"ok": True, "user": safe_user})
    except ValueError as exc:
        login_limiter.record_failure(client_ip)
        log.warning("Passkey assertion failed from ip=%s: %s", client_ip, exc)
        return jsonify({"ok": False, "error": translate("err_passkey_failed", lang)}), 401


# --- Admin User Management CRUD ---

@app.route("/api/users", methods=["GET"])
def api_list_users():
    return jsonify({"ok": True, "users": _get_user_store().list_users_safe()})


@app.route("/api/users", methods=["POST"])
def api_create_user():
    data = _request_data()
    lang = _resolve_request_lang(payload=data)
    try:
        created = _get_user_store().create_user(
            username=data.get("username", ""),
            password=data.get("password", ""),
            role=data.get("role", "user"),
        )
        log.info(
            "Admin %s created user=%s role=%s",
            g.current_user["username"],
            created["username"],
            created["role"],
        )
        return jsonify({
            "ok": True,
            "user": created,
            "users": _get_user_store().list_users_safe(),
            "message": translate("ok_user_created", lang),
        })
    except ValueError as exc:
        return jsonify({"ok": False, "error": translate(str(exc), lang)}), 400


@app.route("/api/users/<target_id>/password", methods=["POST"])
def api_admin_reset_user_password(target_id: str):
    data = _request_data()
    lang = _resolve_request_lang(payload=data)
    try:
        _get_user_store().update_password(target_id, data.get("password", ""))
        log.info("Admin %s reset password for user_id=%s", g.current_user["username"], target_id)
        return jsonify({"ok": True, "message": translate("ok_password_updated", lang)})
    except LookupError as exc:
        return jsonify({"ok": False, "error": translate(str(exc), lang)}), 404
    except ValueError as exc:
        return jsonify({"ok": False, "error": translate(str(exc), lang)}), 400


@app.route("/api/users/<target_id>/role", methods=["POST"])
def api_admin_update_user_role(target_id: str):
    data = _request_data()
    lang = _resolve_request_lang(payload=data)
    try:
        updated = _get_user_store().update_role(target_id, data.get("role", ""))
        log.info(
            "Admin %s updated role for user=%s to %s",
            g.current_user["username"],
            updated["username"],
            updated["role"],
        )
        return jsonify({
            "ok": True,
            "user": updated,
            "users": _get_user_store().list_users_safe(),
            "message": translate("ok_role_updated", lang),
        })
    except LookupError as exc:
        return jsonify({"ok": False, "error": translate(str(exc), lang)}), 404
    except ValueError as exc:
        return jsonify({"ok": False, "error": translate(str(exc), lang)}), 400


@app.route("/api/users/<target_id>", methods=["DELETE"])
def api_admin_delete_user(target_id: str):
    lang = _resolve_request_lang()
    try:
        _get_user_store().delete_user(target_id, acting_user_id=g.current_user["id"])
        log.info("Admin %s deleted user_id=%s", g.current_user["username"], target_id)
        return jsonify({
            "ok": True,
            "users": _get_user_store().list_users_safe(),
            "message": translate("ok_user_deleted", lang),
        })
    except LookupError as exc:
        return jsonify({"ok": False, "error": translate(str(exc), lang)}), 404
    except ValueError as exc:
        return jsonify({"ok": False, "error": translate(str(exc), lang)}), 400


@app.route("/api/config", methods=["GET"])
def api_get_config():
    cfg = _get_cfg()
    key = get_or_create_encryption_key()
    conn = cfg.get_connection_config(key)
    oidc_cfg = cfg.get_oidc_config(key)
    mqtt_cfg = cfg.get_mqtt_config(key)
    price_kwh = cfg.get_price_kwh()
    lang = _resolve_request_lang(cfg)
    return jsonify({
        "connection": _safe_connection_payload(conn),
        "oidc": _safe_oidc_payload(oidc_cfg),
        "mqtt": _safe_mqtt_payload(mqtt_cfg),
        "pricing": {
            "price_kwh": price_kwh,
            "effective_price_kwh": cfg.get_effective_price_kwh(),
            "history": cfg.get_price_history(),
            "is_configured": price_kwh is not None,
        },
        "rfid_aliases": cfg.get_rfid_aliases(),
        "language": lang,
    })


@app.route("/api/config/mqtt", methods=["POST"])
def api_save_mqtt_config():
    data = _request_data()
    cfg = _get_cfg()
    lang = _resolve_request_lang(cfg, data)
    key = get_or_create_encryption_key()
    current = cfg.get_mqtt_config(key)

    raw_enabled = data.get("enabled", False)
    enabled = (
        raw_enabled
        if isinstance(raw_enabled, bool)
        else str(raw_enabled).strip().lower() in ("1", "true", "yes", "on")
    )
    host = (data.get("host") if "host" in data else current["host"]) or ""
    host = str(host).strip()
    port = data.get("port") if "port" in data else current["port"]
    username = (data.get("username") if "username" in data else current["username"]) or ""
    password = data.get("password") or ""
    raw_tls = data.get("use_tls", current["use_tls"])
    use_tls = (
        raw_tls
        if isinstance(raw_tls, bool)
        else str(raw_tls).strip().lower() in ("1", "true", "yes", "on")
    )
    discovery_prefix = (
        data.get("discovery_prefix") if "discovery_prefix" in data else current["discovery_prefix"]
    )
    base_topic = data.get("base_topic") if "base_topic" in data else current["base_topic"]
    poll_interval = data.get("poll_interval") if "poll_interval" in data else current["poll_interval"]
    client_id = data.get("client_id") if "client_id" in data else current["client_id"]

    if enabled:
        if current["env_forced_off"]:
            return jsonify({"ok": False, "error": translate("err_mqtt_env_disabled", lang)}), 400
        if not host:
            return jsonify({"ok": False, "error": translate("err_mqtt_missing_host", lang)}), 400

    try:
        updated = cfg.save_mqtt_config(
            enabled=enabled,
            host=host,
            port=port,
            username=str(username),
            password=str(password),
            use_tls=use_tls,
            discovery_prefix=str(discovery_prefix or ""),
            base_topic=str(base_topic or ""),
            poll_interval=poll_interval,
            client_id=str(client_id or ""),
            key=key,
        )
    except ValueError:
        return jsonify({"ok": False, "error": translate("err_mqtt_invalid_port", lang)}), 400

    mqtt_bridge.reconfigure()
    log.info(
        "Admin %s updated MQTT settings: enabled=%s active=%s host=%s:%d tls=%s",
        g.current_user["username"],
        updated["enabled"],
        updated["is_active"],
        updated["host"],
        updated["port"],
        updated["use_tls"],
    )
    return jsonify({
        "ok": True,
        "mqtt": _safe_mqtt_payload(updated),
        "message": translate("ok_mqtt_saved", lang),
    })


@app.route("/api/config/mqtt/test", methods=["POST"])
def api_test_mqtt_connection():
    data = _request_data()
    cfg = _get_cfg()
    lang = _resolve_request_lang(cfg, data)
    key = get_or_create_encryption_key()
    current = cfg.get_mqtt_config(key)

    host = str((data.get("host") if "host" in data else current["host"]) or "").strip()
    if not host:
        return jsonify({"ok": False, "error": translate("err_mqtt_missing_host", lang)}), 400

    raw_port = data.get("port") if "port" in data and data.get("port") not in (None, "") else current["port"]
    try:
        port = int(raw_port)
        if not (1 <= port <= 65535):
            raise ValueError("port out of range")
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": translate("err_mqtt_invalid_port", lang)}), 400

    username = str((data.get("username") if "username" in data else current["username"]) or "").strip()
    password = str(data.get("password") or "") or current["password"]
    raw_tls = data.get("use_tls", current["use_tls"])
    use_tls = (
        raw_tls
        if isinstance(raw_tls, bool)
        else str(raw_tls).strip().lower() in ("1", "true", "yes", "on")
    )

    ok, err_detail = test_mqtt_connection(
        host=host,
        port=port,
        username=username,
        password=password,
        use_tls=use_tls,
    )
    if ok:
        log.info("MQTT broker test succeeded: %s:%d (tls=%s)", host, port, use_tls)
        return jsonify({
            "ok": True,
            "message": translate("ok_mqtt_test", lang, host=host, port=port),
        })
    log.warning("MQTT broker test failed (%s:%d): %s", host, port, err_detail)
    return jsonify({"ok": False, "error": translate("err_mqtt_connect_failed", lang)}), 502


@app.route("/api/config/oidc", methods=["POST"])
def api_save_oidc_config():
    data = _request_data()
    cfg = _get_cfg()
    lang = _resolve_request_lang(cfg, data)
    key = get_or_create_encryption_key()
    current = cfg.get_oidc_config(key)

    raw_enabled = data.get("enabled", False)
    enabled = (
        raw_enabled
        if isinstance(raw_enabled, bool)
        else str(raw_enabled).strip().lower() in ("1", "true", "yes", "on")
    )
    provider_name = (data.get("provider_name") or current["provider_name"] or "authentik").strip()
    issuer_url = (data.get("issuer_url") if "issuer_url" in data else current["issuer_url"]) or ""
    issuer_url = issuer_url.strip()
    client_id = (data.get("client_id") if "client_id" in data else current["client_id"]) or ""
    client_id = client_id.strip()
    client_secret = (data.get("client_secret") or "").strip()
    admin_group = (data.get("admin_group") if "admin_group" in data else current["admin_group"]) or ""
    raw_auto = data.get("auto_create_users", current["auto_create_users"])
    auto_create_users = (
        raw_auto
        if isinstance(raw_auto, bool)
        else str(raw_auto).strip().lower() not in ("0", "false", "no")
    )

    if issuer_url:
        try:
            build_discovery_url(issuer_url)
        except ValueError:
            return jsonify({"ok": False, "error": translate("err_oidc_invalid_issuer", lang)}), 400

    if enabled:
        if current["env_forced_off"]:
            return jsonify({"ok": False, "error": translate("err_oidc_env_disabled", lang)}), 400
        if not issuer_url or not client_id or not (client_secret or current["has_client_secret"]):
            return jsonify({"ok": False, "error": translate("err_oidc_missing_fields", lang)}), 400

    updated = cfg.save_oidc_config(
        enabled=enabled,
        provider_name=provider_name,
        issuer_url=issuer_url,
        client_id=client_id,
        client_secret=client_secret,
        admin_group=admin_group,
        auto_create_users=auto_create_users,
        key=key,
    )
    log.info(
        "Admin %s updated OIDC settings: enabled=%s active=%s provider=%s",
        g.current_user["username"],
        updated["enabled"],
        updated["is_active"],
        updated["provider_name"],
    )
    return jsonify({
        "ok": True,
        "oidc": _safe_oidc_payload(updated),
        "message": translate("ok_oidc_saved", lang),
    })


@app.route("/api/config/oidc/test", methods=["POST"])
async def api_test_oidc_discovery():
    data = _request_data()
    cfg = _get_cfg()
    lang = _resolve_request_lang(cfg, data)
    current = cfg.get_oidc_config()
    issuer_url = (data.get("issuer_url") or current["issuer_url"] or "").strip()

    if not issuer_url:
        return jsonify({"ok": False, "error": translate("err_oidc_invalid_issuer", lang)}), 400

    try:
        build_discovery_url(issuer_url)
    except ValueError:
        return jsonify({"ok": False, "error": translate("err_oidc_invalid_issuer", lang)}), 400

    try:
        doc = await fetch_oidc_discovery(issuer_url)
        return jsonify({
            "ok": True,
            "issuer": doc["issuer"],
            "message": translate("ok_oidc_test", lang, issuer=doc["issuer"]),
        })
    except Exception as exc:
        log.warning("OIDC discovery test failed (%s): %s", type(exc).__name__, exc)
        return jsonify({"ok": False, "error": translate("err_oidc_discovery_failed", lang)}), 502


@app.route("/api/config/organisations", methods=["GET", "POST"])
def api_config_organisations():
    """Get or update opt-in Enterprise Organisations mode (admin-only)."""
    cfg = _get_cfg()
    lang = _resolve_request_lang(cfg)
    if request.method == "GET":
        return jsonify({"ok": True, "organisations": cfg.get_organisations_config()})
    data = _request_data()
    enabled = bool(data.get("enabled"))
    updated = cfg.save_organisations_config(enabled)
    log.info("Organisations mode updated: enabled=%s", updated["enabled"])
    return jsonify({
        "ok": True,
        "organisations": updated,
        "message": translate("ok_org_saved", lang),
    })


@app.route("/api/organisations", methods=["GET"])
async def api_list_organisations():
    """List Charge Amps organisations (requires opt-in Organisations mode)."""
    cfg = _get_cfg()
    lang = _resolve_request_lang(cfg)
    if not cfg.get_organisations_config().get("enabled"):
        return jsonify({"ok": False, "error": translate("err_org_disabled", lang)}), 403
    key = get_or_create_encryption_key()
    conn = cfg.get_connection_config(key)
    if not conn["is_configured"]:
        return jsonify({"ok": False, "error": translate("err_not_configured", lang)}), 400
    try:
        async with Client(
            conn["email"], conn["password"], conn["api_key"], conn["base_url"]
        ) as client:
            orgs = await client.get_organisations() or []
            return jsonify({
                "ok": True,
                "organisations": [
                    {
                        "id": str(o.id),
                        "name": str(o.name or o.id),
                        "description": str(o.description or ""),
                    }
                    for o in orgs
                ],
            })
    except Exception as exc:
        msg, status = _format_api_error(exc, lang)
        return jsonify({"ok": False, "error": msg}), status


@app.route("/api/organisations/<org_id>/overview", methods=["GET"])
async def api_organisation_overview(org_id: str):
    """Fetch stations, statuses, users, RFIDs and partner info for an organisation (admin-only)."""
    cfg = _get_cfg()
    lang = _resolve_request_lang(cfg)
    if not _is_admin():
        return jsonify({"ok": False, "error": translate("err_forbidden_admin", lang)}), 403
    try:
        valid_org_id = _validate_org_scope(cfg, org_id, lang)
        if not valid_org_id:
            raise ValueError(translate("err_invalid_org_id", lang))
    except PermissionError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 403
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400

    key = get_or_create_encryption_key()
    conn = cfg.get_connection_config(key)
    if not conn["is_configured"]:
        return jsonify({"ok": False, "error": translate("err_not_configured", lang)}), 400
    try:
        async with Client(
            conn["email"], conn["password"], conn["api_key"], conn["base_url"]
        ) as client:
            org = await client.get_organisation(valid_org_id)
            org_cps = await client.get_organisation_chargepoints(valid_org_id) or []
            org_statuses = await client.get_organisation_chargepoint_statuses(valid_org_id) or []
            org_users = await client.get_organisation_users(valid_org_id) or []
            org_rfids = await client.get_organisation_rfids(valid_org_id) or []
            partner_out = None
            try:
                partner = await client.get_organisation_partner(valid_org_id)
                if partner is not None:
                    partner_out = {
                        "id": partner.id,
                        "name": partner.name or "",
                        "email": partner.email or "",
                        "phone": partner.phone or "",
                    }
            except Exception:
                partner_out = None

            status_by_id = {str(st.id): st for st in org_statuses}
            stations_out = []
            online_cnt = 0
            for cp in org_cps:
                st = status_by_id.get(str(cp.id))
                st_label = str(st.status or "Unknown") if st else "Unknown"
                if st_label.lower() == "online":
                    online_cnt += 1
                stations_out.append({
                    "id": str(cp.id),
                    "name": str(cp.name or cp.id),
                    "type": str(cp.type or ""),
                    "status": st_label,
                    "connectors_count": len(cp.connectors or []),
                    "firmware_version": str(cp.firmware_version or ""),
                })

            rfids_out = [
                {
                    "rfid": str(r.rfid or ""),
                    "active": bool(r.active),
                    "rfid_dec": str(r.rfidDec or ""),
                }
                for r in org_rfids
                if getattr(r, "rfid", None) and r.rfid != UNUSED_RFID_SLOT
            ]
            users_out = [
                {
                    "id": str(u.id),
                    "first_name": str(u.firstName or ""),
                    "last_name": str(u.lastName or ""),
                    "email": str(u.email or ""),
                    "user_status": str(u.userStatus or "Valid"),
                    "rfid_count": len(u.rfidTags or []),
                }
                for u in org_users
            ]
            return jsonify({
                "ok": True,
                "organisation": {
                    "id": str(org.id),
                    "name": str(org.name or org.id),
                    "description": str(org.description or ""),
                },
                "partner": partner_out,
                "counts": {
                    "stations": len(stations_out),
                    "online": online_cnt,
                    "users": len(users_out),
                    "active_rfids": sum(1 for r in rfids_out if r["active"]),
                    "total_rfids": len(rfids_out),
                },
                "stations": stations_out,
                "users": users_out,
                "rfids": rfids_out,
            })
    except Exception as exc:
        msg, status = _format_api_error(exc, lang)
        return jsonify({"ok": False, "error": msg}), status


@app.route("/api/organisations/<org_id>/rfids", methods=["POST"])
async def api_organisation_create_rfid(org_id: str):
    """Create an RFID tag in an organisation (admin-only)."""
    cfg = _get_cfg()
    lang = _resolve_request_lang(cfg)
    if not _is_admin():
        return jsonify({"ok": False, "error": translate("err_forbidden_admin", lang)}), 403
    try:
        valid_org_id = _validate_org_scope(cfg, org_id, lang)
        if not valid_org_id:
            raise ValueError(translate("err_invalid_org_id", lang))
    except PermissionError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 403
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400

    data = _request_data()
    rfid_val = str(data.get("rfid") or "").strip().upper()
    rfid_format = str(data.get("rfid_format") or "Hex").strip()
    if not rfid_val or not RFID_TAG_RE.match(rfid_val):
        return jsonify({"ok": False, "error": translate("err_invalid_rfid", lang)}), 400
    if rfid_format not in _VALID_RFID_FORMATS:
        return jsonify({"ok": False, "error": translate("err_invalid_rfid_format", lang)}), 400
    rfid_length = (len(rfid_val) // 2) if (rfid_format == "Hex" and len(rfid_val) % 2 == 0) else len(rfid_val)

    key = get_or_create_encryption_key()
    conn = cfg.get_connection_config(key)
    if not conn["is_configured"]:
        return jsonify({"ok": False, "error": translate("err_not_configured", lang)}), 400
    try:
        async with Client(
            conn["email"], conn["password"], conn["api_key"], conn["base_url"]
        ) as client:
            created = await client.create_organisation_rfid(
                valid_org_id,
                RfidTagCreate(rfid_length=rfid_length, rfid_format=rfid_format, rfid=rfid_val),
            )
            log.info("Organisation RFID created: org=%s", valid_org_id)
            return jsonify({
                "ok": True,
                "tag": {
                    "rfid": str(created.rfid or rfid_val),
                    "active": bool(created.active),
                    "rfid_dec": str(created.rfidDec or ""),
                },
                "message": translate("ok_org_rfid_created", lang),
            }), 201
    except Exception as exc:
        msg, status = _format_api_error(exc, lang)
        return jsonify({"ok": False, "error": msg}), status


@app.route("/api/organisations/<org_id>/rfids/<rfid>/revoke", methods=["PUT"])
async def api_organisation_revoke_rfid(org_id: str, rfid: str):
    """Revoke an RFID tag in an organisation (admin-only)."""
    cfg = _get_cfg()
    lang = _resolve_request_lang(cfg)
    if not _is_admin():
        return jsonify({"ok": False, "error": translate("err_forbidden_admin", lang)}), 403
    try:
        valid_org_id = _validate_org_scope(cfg, org_id, lang)
        if not valid_org_id:
            raise ValueError(translate("err_invalid_org_id", lang))
    except PermissionError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 403
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400

    clean_rfid = str(rfid or "").strip().upper()
    if not clean_rfid or not RFID_TAG_RE.match(clean_rfid):
        return jsonify({"ok": False, "error": translate("err_invalid_rfid", lang)}), 400

    key = get_or_create_encryption_key()
    conn = cfg.get_connection_config(key)
    if not conn["is_configured"]:
        return jsonify({"ok": False, "error": translate("err_not_configured", lang)}), 400
    try:
        async with Client(
            conn["email"], conn["password"], conn["api_key"], conn["base_url"]
        ) as client:
            await client.revoke_organisation_rfid(valid_org_id, clean_rfid)
            log.info("Organisation RFID revoked: org=%s", valid_org_id)
            return jsonify({
                "ok": True,
                "message": translate("ok_org_rfid_revoked", lang),
            })
    except Exception as exc:
        msg, status = _format_api_error(exc, lang)
        return jsonify({"ok": False, "error": msg}), status


@app.route("/api/organisations/<org_id>/users", methods=["POST"])
async def api_organisation_create_user(org_id: str):
    """Create a user in an organisation (admin-only)."""
    cfg = _get_cfg()
    lang = _resolve_request_lang(cfg)
    if not _is_admin():
        return jsonify({"ok": False, "error": translate("err_forbidden_admin", lang)}), 403
    try:
        valid_org_id = _validate_org_scope(cfg, org_id, lang)
        if not valid_org_id:
            raise ValueError(translate("err_invalid_org_id", lang))
    except PermissionError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 403
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400

    data = _request_data()
    first_name = str(data.get("first_name") or "").strip()[:80]
    last_name = str(data.get("last_name") or "").strip()[:80]
    email = str(data.get("email") or "").strip()
    mobile = str(data.get("mobile") or "").strip()[:40] or None
    if not first_name or not last_name or not email or not EMAIL_RE.match(email):
        return jsonify({"ok": False, "error": translate("err_org_user_fields_required", lang)}), 400

    key = get_or_create_encryption_key()
    conn = cfg.get_connection_config(key)
    if not conn["is_configured"]:
        return jsonify({"ok": False, "error": translate("err_not_configured", lang)}), 400
    try:
        async with Client(
            conn["email"], conn["password"], conn["api_key"], conn["base_url"]
        ) as client:
            created = await client.create_organisation_user(
                valid_org_id,
                UserCreate(first_name=first_name, last_name=last_name, email=email, mobile=mobile),
            )
            log.info("Organisation user created: org=%s", valid_org_id)
            return jsonify({
                "ok": True,
                "user": {
                    "id": str(created.id),
                    "first_name": str(created.firstName or first_name),
                    "last_name": str(created.lastName or last_name),
                    "email": str(created.email or email),
                    "user_status": str(created.userStatus or "New"),
                    "rfid_count": len(created.rfidTags or []),
                },
                "message": translate("ok_org_user_created", lang),
            }), 201
    except Exception as exc:
        msg, status = _format_api_error(exc, lang)
        return jsonify({"ok": False, "error": msg}), status


@app.route("/api/config/rfid_alias", methods=["POST"])
def api_save_rfid_alias():
    data = _request_data()
    cfg = _get_cfg()
    lang = _resolve_request_lang(cfg, data)
    raw_rfid = data.get("rfid", "")
    raw_alias = data.get("alias", "")
    try:
        aliases = cfg.save_rfid_alias(raw_rfid, raw_alias)
        mqtt_bridge.trigger_sync(force_discovery=True)
        log.info("RFID alias updated (total aliases=%d)", len(aliases))
        return jsonify({
            "ok": True,
            "rfid_aliases": aliases,
            "message": translate("msg_alias_saved", lang),
        })
    except ValueError:
        return jsonify({"ok": False, "error": translate("err_invalid_rfid", lang)}), 400


@app.route("/api/config/language", methods=["POST"])
def api_save_language():
    data = _request_data()
    raw_lang = normalize_language(data.get("language") or data.get("lang"))
    session["ui_lang"] = raw_lang
    if getattr(g, "current_user", None) and g.current_user.get("role") == "admin":
        _get_cfg().save_language(raw_lang)
        mqtt_bridge.trigger_sync()
        log.info("Language preference saved: %s", raw_lang)
    return jsonify({"ok": True, "language": raw_lang})


@app.route("/api/config/price", methods=["POST"])
def api_save_price():
    data = _request_data()
    cfg = _get_cfg()
    lang = _resolve_request_lang(cfg, data)
    raw_price = data.get("price_kwh")
    try:
        saved = cfg.save_price_kwh(raw_price)
        mqtt_bridge.publish_price_update()
        mqtt_bridge.trigger_sync()
        log.info("Electricity price saved: %.4f ct/kWh", saved)
        return jsonify({
            "ok": True,
            "price_kwh": saved,
            "message": translate("ok_price_saved", lang),
        })
    except ValueError:
        return jsonify({"ok": False, "error": translate("err_invalid_price", lang)}), 400


@app.route("/api/config/price-history", methods=["POST"])
def api_save_price_history():
    data = _request_data()
    cfg = _get_cfg()
    lang = _resolve_request_lang(cfg, data)
    eff_date = str(data.get("effective_date") or "").strip()
    raw_price = data.get("price_kwh")
    try:
        history = cfg.save_price_history_entry(eff_date, raw_price)
        mqtt_bridge.publish_price_update()
        mqtt_bridge.trigger_sync()
        log.info("Tariff history entry saved: %s", eff_date)
        return jsonify({
            "ok": True,
            "price_history": history,
            "effective_price_kwh": cfg.get_effective_price_kwh(),
            "message": translate("ok_price_history_saved", lang),
        })
    except ValueError as exc:
        err_key = "err_invalid_price_date" if "date" in str(exc).lower() else "err_invalid_price"
        return jsonify({"ok": False, "error": translate(err_key, lang)}), 400


@app.route("/api/config/price-history/<effective_date>", methods=["DELETE"])
def api_delete_price_history(effective_date: str):
    cfg = _get_cfg()
    lang = _resolve_request_lang(cfg)
    try:
        history = cfg.delete_price_history_entry(effective_date)
        mqtt_bridge.publish_price_update()
        mqtt_bridge.trigger_sync()
        log.info("Tariff history entry deleted: %s", effective_date)
        return jsonify({
            "ok": True,
            "price_history": history,
            "effective_price_kwh": cfg.get_effective_price_kwh(),
            "message": translate("ok_price_history_deleted", lang),
        })
    except ValueError:
        return jsonify({"ok": False, "error": translate("err_invalid_price_date", lang)}), 400


@app.route("/api/config/connection", methods=["POST"])
def api_save_connection():
    data = _request_data()
    cfg = _get_cfg()
    lang = _resolve_request_lang(cfg, data)
    key = get_or_create_encryption_key()
    current = cfg.get_connection_config(key)

    email = (data.get("email") if "email" in data else current["email"]) or ""
    email = email.strip()
    password = data.get("password") or ""
    api_key = (data.get("api_key") or "").strip()
    raw_base_url = (data.get("base_url") or DEFAULT_BASE_URL).strip()

    if not email or not EMAIL_RE.match(email):
        return jsonify({"ok": False, "error": translate("err_email_required", lang)}), 400
    if not password and not current["has_password"]:
        return jsonify({"ok": False, "error": translate("err_password_required", lang)}), 400
    if not api_key and not current["has_api_key"]:
        return jsonify({"ok": False, "error": translate("err_apikey_required", lang)}), 400

    try:
        validated_url = validate_base_url(raw_base_url)
    except ValueError as exc:
        log.info("Base URL rejected on %s: %s", request.path, exc)
        return jsonify({"ok": False, "error": translate("err_invalid_base_url", lang)}), 400

    updated = cfg.save_connection_config(
        email=email,
        password=password,
        api_key=api_key,
        base_url=validated_url,
        key=key,
    )
    mqtt_bridge.trigger_sync()
    log.info(
        "Connection settings saved: base_url=%s configured=%s",
        updated["base_url"],
        updated["is_configured"],
    )
    return jsonify({
        "ok": True,
        "connection": _safe_connection_payload(updated),
        "message": translate("ok_conn_saved", lang),
    })


@app.route("/api/config/test", methods=["POST"])
async def api_test_connection():
    data = _request_data()
    cfg = _get_cfg()
    lang = _resolve_request_lang(cfg, data)
    key = get_or_create_encryption_key()
    current = cfg.get_connection_config(key)

    email = (data.get("email") or current["email"] or "").strip()
    password = data.get("password") or current["password"] or ""
    api_key = (data.get("api_key") or current["api_key"] or "").strip()
    raw_base_url = (data.get("base_url") or current["base_url"] or DEFAULT_BASE_URL).strip()

    if not (email and EMAIL_RE.match(email) and password and api_key):
        return (
            jsonify({"ok": False, "error": translate("err_test_missing_fields", lang)}),
            400,
        )

    try:
        validated_url = validate_base_url(raw_base_url)
    except ValueError as exc:
        log.info("Base URL rejected on %s: %s", request.path, exc)
        return jsonify({"ok": False, "error": translate("err_invalid_base_url", lang)}), 400

    try:
        async with Client(email, password, api_key, validated_url) as client:
            charge_points = await client.get_chargepoints()
            log.info("Connection test ok: base_url=%s chargepoints=%d", validated_url, len(charge_points))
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
                "message": translate("ok_conn_test", lang, count=len(cp_list)),
            })
    except Exception as exc:
        msg, status = _format_api_error(exc, lang)
        return jsonify({"ok": False, "error": msg}), status


@app.route("/api/status", methods=["GET", "POST"])
async def api_wallbox_status():
    """Fetch live status and real-time power measurements for owned chargepoints."""
    data = _request_data()
    cfg = _get_cfg()
    lang = _resolve_request_lang(cfg, data)
    key = get_or_create_encryption_key()
    conn = cfg.get_connection_config(key)
    if not conn["is_configured"]:
        return jsonify({"error": translate("err_not_configured", lang)}), 400

    requested_cp_id = (data.get("charge_point_id") or "").strip()
    try:
        org_id = _validate_org_scope(cfg, data.get("organisation_id"), lang)
    except PermissionError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 403
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400

    try:
        async with Client(
            conn["email"], conn["password"], conn["api_key"], conn["base_url"]
        ) as client:
            if org_id:
                org_cps = await client.get_organisation_chargepoints(org_id) or []
                if not org_cps:
                    return jsonify({"ok": True, "stations": []})
                org_statuses = await client.get_organisation_chargepoint_statuses(org_id) or []
                status_by_id = {str(st.id): st for st in org_statuses}
                targets = [
                    cp for cp in org_cps
                    if not requested_cp_id
                    or requested_cp_id.lower() == "all"
                    or str(cp.id) == requested_cp_id
                ] or [org_cps[0]]
                stations = []
                for cp in targets:
                    cp_status = status_by_id.get(str(cp.id))
                    connectors_out = []
                    station_power_kw = 0.0
                    for cs in (cp_status.connector_statuses if cp_status else None) or []:
                        m = extract_connector_power_metrics(cs)
                        power_kw = round(m["power_kw"], 2)
                        station_power_kw += power_kw
                        connectors_out.append({
                            "connector_id": m["connector_id"],
                            "status": m["status"],
                            "power_kw": power_kw,
                            "l1_kw": round(m["l1_kw"], 2),
                            "l2_kw": round(m["l2_kw"], 2),
                            "l3_kw": round(m["l3_kw"], 2),
                            "phases": m["phases"],
                            "session_kwh": m["session_kwh"],
                            "start_time": cs.start_time.isoformat() if cs.start_time else None,
                        })
                    stations.append({
                        "id": cp.id,
                        "name": cp.name or cp.id,
                        "type": cp.type,
                        "status": (cp_status.status if cp_status else None) or "Unknown",
                        "total_power_kw": round(station_power_kw, 2),
                        "connectors": connectors_out,
                    })
                return jsonify({"ok": True, "stations": stations})

            charge_points = await client.get_chargepoints()
            if not charge_points:
                return jsonify({"ok": True, "stations": []})

            targets = [
                cp for cp in charge_points
                if not requested_cp_id or str(cp.id) == requested_cp_id
            ] or [charge_points[0]]

            telemetry_store = _get_telemetry_store()
            stations = []
            for cp in targets:
                cp_status = await client.get_chargepoint_status(cp.id)
                telemetry_store.record_chargepoint_status(cp.id, cp.name or cp.id, cp_status)
                connectors_out = []
                station_power_kw = 0.0
                for cs in cp_status.connector_statuses or []:
                    m = extract_connector_power_metrics(cs)
                    power_kw = round(m["power_kw"], 2)
                    station_power_kw += power_kw
                    connectors_out.append({
                        "connector_id": m["connector_id"],
                        "status": m["status"],
                        "power_kw": power_kw,
                        "l1_kw": round(m["l1_kw"], 2),
                        "l2_kw": round(m["l2_kw"], 2),
                        "l3_kw": round(m["l3_kw"], 2),
                        "phases": m["phases"],
                        "session_kwh": m["session_kwh"],
                        "start_time": cs.start_time.isoformat() if cs.start_time else None,
                    })
                stations.append({
                    "id": cp.id,
                    "name": cp.name or cp.id,
                    "type": cp.type,
                    "status": cp_status.status or "Unknown",
                    "total_power_kw": round(station_power_kw, 2),
                    "connectors": connectors_out,
                })

            log.debug("Wallbox status fetched for %d station(s)", len(stations))
            return jsonify({"ok": True, "stations": stations})
    except Exception as exc:
        msg, status = _format_api_error(exc, lang)
        return jsonify({"ok": False, "error": msg}), status


@app.route("/api/power-curve", methods=["GET", "POST"])
async def api_power_curve():
    """Return recorded and recent charging session power curves (kW over time) for a station/connector."""
    data = _request_data()
    cfg = _get_cfg()
    lang = _resolve_request_lang(cfg, data)
    key = get_or_create_encryption_key()
    conn = cfg.get_connection_config(key)
    if not conn["is_configured"]:
        return jsonify({"ok": False, "error": translate("err_not_configured", lang)}), 400

    raw_conn_id = data.get("connector_id")
    parsed_conn_id: int | None = None
    if raw_conn_id not in (None, "", "all"):
        try:
            parsed_conn_id = int(raw_conn_id)
            if parsed_conn_id < 1:
                raise ValueError("connector < 1")
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": translate("err_invalid_connector", lang)}), 400

    try:
        lookback_days = max(1, min(90, int(data.get("lookback_days") or 30)))
    except (TypeError, ValueError):
        lookback_days = 30

    requested_cp_id = str(data.get("charge_point_id") or "").strip()
    try:
        async with Client(
            conn["email"], conn["password"], conn["api_key"], conn["base_url"]
        ) as client:
            charge_points = await client.get_chargepoints()
            if not charge_points:
                return jsonify({"ok": True, "chargepoint": None, "connectors": [], "sessions": []})

            target_cp = next(
                (cp for cp in charge_points if requested_cp_id and str(cp.id) == requested_cp_id),
                charge_points[0],
            )
            cp_status = await client.get_chargepoint_status(target_cp.id)
            telemetry_store = _get_telemetry_store()
            telemetry_store.record_chargepoint_status(target_cp.id, target_cp.name or target_cp.id, cp_status)

            connectors_out = []
            for cs in cp_status.connector_statuses or []:
                m = extract_connector_power_metrics(cs)
                connectors_out.append({
                    "connector_id": m["connector_id"],
                    "status": m["status"],
                    "power_kw": round(m["power_kw"], 2),
                    "l1_kw": round(m["l1_kw"], 2),
                    "l2_kw": round(m["l2_kw"], 2),
                    "l3_kw": round(m["l3_kw"], 2),
                    "phases": m["phases"],
                    "session_kwh": m["session_kwh"],
                    "is_active": m["is_active"],
                })
            if not connectors_out and target_cp.connectors:
                connectors_out = [
                    {
                        "connector_id": c.connector_id,
                        "status": "Unknown",
                        "power_kw": 0.0,
                        "l1_kw": 0.0,
                        "l2_kw": 0.0,
                        "l3_kw": 0.0,
                        "phases": 0,
                        "session_kwh": 0.0,
                        "is_active": False,
                    }
                    for c in target_cp.connectors
                ]

            conn_type_map = {
                int(c.connector_id): str(c.type or "").lower()
                for c in (target_cp.connectors or [])
            }
            connector_max_kw: dict[int, float] = {}
            for c_info in connectors_out:
                cid = int(c_info["connector_id"])
                try:
                    c_settings = await client.get_chargepoint_connector_settings(target_cp.id, cid)
                    max_cur = getattr(c_settings, "max_current", None)
                    if isinstance(max_cur, (int, float)) and max_cur > 0:
                        phases_cnt = 1 if "schuko" in conn_type_map.get(cid, "") else 3
                        connector_max_kw[cid] = round(( float(max_cur) * 230.0 * phases_cnt ) / 1000.0, 2)
                except Exception:
                    pass

            now_utc = datetime.now(timezone.utc)
            try:
                cloud_sessions = await client.get_chargingsessions(
                    target_cp.id,
                    start_time=now_utc - timedelta(days=lookback_days),
                    end_time=now_utc + timedelta(minutes=5),
                )
            except Exception as sess_exc:
                log.warning("Could not fetch cloud session history for power curve (%s)", type(sess_exc).__name__)
                cloud_sessions = []

            merged_sessions = telemetry_store.build_sessions_payload(
                target_cp.id,
                connector_id=parsed_conn_id,
                cloud_sessions=cloud_sessions,
                connector_max_kw=connector_max_kw,
                limit=30,
            )

            return jsonify({
                "ok": True,
                "chargepoint": {
                    "id": target_cp.id,
                    "name": target_cp.name or target_cp.id,
                    "type": target_cp.type,
                    "status": cp_status.status or "Unknown",
                },
                "connectors": connectors_out,
                "sessions": merged_sessions,
            })
    except Exception as exc:
        msg, status = _format_api_error(exc, lang)
        return jsonify({"ok": False, "error": msg}), status


@app.route("/api/metadata", methods=["POST", "GET"])
async def api_metadata():
    """Fetch chargepoints, connectors, and known RFID tags in one request."""
    cfg = _get_cfg()
    lang = _resolve_request_lang(cfg)
    key = get_or_create_encryption_key()
    conn = cfg.get_connection_config(key)
    if not conn["is_configured"]:
        return jsonify({"error": translate("err_not_configured", lang)}), 400

    data = _request_data()
    try:
        org_id = _validate_org_scope(cfg, data.get("organisation_id"), lang)
    except PermissionError as exc:
        return jsonify({"error": str(exc)}), 403
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    try:
        async with Client(
            conn["email"], conn["password"], conn["api_key"], conn["base_url"]
        ) as client:
            if org_id:
                org_cps = await client.get_organisation_chargepoints(org_id) or []
                cp_payload = [
                    {
                        "id": cp.id,
                        "name": cp.name or cp.id,
                        "type": cp.type,
                        "connectors": [c.connector_id for c in (cp.connectors or [])],
                    }
                    for cp in org_cps
                ]
                all_tags = []
                try:
                    org_rfids = await client.get_organisation_rfids(org_id) or []
                    for tag_obj in org_rfids:
                        tag = getattr(tag_obj, "rfid", None)
                        if tag and tag != UNUSED_RFID_SLOT and tag not in all_tags:
                            all_tags.append(tag)
                except Exception:
                    pass
                return jsonify({"chargepoints": cp_payload, "tags": all_tags})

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
        msg, status = _format_api_error(exc, lang)
        return jsonify({"error": msg}), status


@app.route("/get_rfid_tags", methods=["POST"])
async def get_rfid_tags():
    """Backwards-compatible endpoint returning RFID tags."""
    cfg = _get_cfg()
    lang = _resolve_request_lang(cfg)
    key = get_or_create_encryption_key()
    conn = cfg.get_connection_config(key)
    if not conn["is_configured"]:
        return jsonify({"error": translate("err_not_configured", lang)}), 400

    try:
        async with Client(
            conn["email"], conn["password"], conn["api_key"], conn["base_url"]
        ) as client:
            charge_points = await client.get_chargepoints()
            if charge_points:
                raw_tags = await client.get_registered_rfid_tags(charge_points[0].id)
                rfid_tags = [t for t in raw_tags if t and t != UNUSED_RFID_SLOT]
                return jsonify({"tags": rfid_tags})
            return jsonify({"error": translate("err_no_chargepoints", lang)}), 404
    except Exception as exc:
        msg, status = _format_api_error(exc, lang)
        return jsonify({"error": msg}), status


@app.route("/api/sessions", methods=["POST"])
async def api_sessions():
    """Fetch charging sessions as JSON for instant preview and dynamic price calculation."""
    data = _request_data()
    cfg = _get_cfg()
    lang = _resolve_request_lang(cfg, data)
    key = get_or_create_encryption_key()
    conn = cfg.get_connection_config(key)
    if not conn["is_configured"]:
        return jsonify({"error": translate("err_not_configured", lang)}), 400

    try:
        org_id = _validate_org_scope(cfg, data.get("organisation_id"), lang)
        start_dt, end_dt = _parse_date_range(
            data.get("start_date"), data.get("end_date"), lang
        )
        sessions, cp = await _fetch_filtered_sessions(
            conn=conn,
            start_dt=start_dt,
            end_dt=end_dt,
            lang=lang,
            rfid=data.get("rfid"),
            charge_point_id=data.get("charge_point_id"),
            connector_id=data.get("connector_id"),
            organisation_id=org_id,
        )
        price_history = cfg.get_price_history()
        default_rate = cfg.get_price_kwh() or 0.0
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
                "price_kwh": round(resolve_price_for_date(s.start_time, default_rate, price_history), 4),
                "start_time": s.start_time.isoformat() if s.start_time else None,
                "end_time": s.end_time.isoformat() if s.end_time else None,
            })
        log.info(
            "Sessions loaded: count=%d total_kwh=%.3f chargepoint=%s",
            len(items),
            total_kwh,
            cp.id,
        )
        return jsonify({
            "ok": True,
            "chargepoint": {"id": cp.id, "name": cp.name},
            "count": len(items),
            "total_kwh": round(total_kwh, 3),
            "price_history": price_history,
            "sessions": items,
        })
    except PermissionError as exc:
        return jsonify({"error": str(exc)}), 403
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        msg, status = _format_api_error(exc, lang)
        return jsonify({"error": msg}), status


async def _run_export(fmt: str):
    started = time.monotonic()
    data = _request_data()
    cfg = _get_cfg()
    lang = _resolve_request_lang(cfg, data)
    key = get_or_create_encryption_key()
    conn = cfg.get_connection_config(key)
    if not conn["is_configured"]:
        return jsonify({"error": translate("err_not_configured", lang)}), 400

    try:
        org_id = _validate_org_scope(cfg, data.get("organisation_id"), lang)
        start_dt, end_dt = _parse_date_range(
            data.get("start_date"), data.get("end_date"), lang
        )
        raw_price = data.get("price_kwh")
        try:
            price_kwh = (
                parse_price_value(raw_price)
                if (raw_price is not None and str(raw_price).strip() != "")
                else cfg.get_price_kwh()
            )
        except ValueError:
            return jsonify({"error": translate("err_invalid_price", lang)}), 400

        raw_use_history = data.get("use_price_history")
        use_history = (
            raw_use_history
            if isinstance(raw_use_history, bool)
            else (
                True
                if raw_use_history is None
                else str(raw_use_history).strip().lower() not in ("0", "false", "no")
            )
        )
        active_history = cfg.get_price_history() if use_history else None
        if price_kwh is None and active_history:
            price_kwh = cfg.get_effective_price_kwh()

        if price_kwh is None or price_kwh < 0:
            return jsonify({"error": translate("err_invalid_price", lang)}), 400

        sessions, cp = await _fetch_filtered_sessions(
            conn=conn,
            start_dt=start_dt,
            end_dt=end_dt,
            lang=lang,
            rfid=data.get("rfid"),
            charge_point_id=data.get("charge_point_id"),
            connector_id=data.get("connector_id"),
            organisation_id=org_id,
        )
        aliases = cfg.get_rfid_aliases()
        log.info(
            "Export: format=%s sessions=%d price=%.4f ct/kWh fetch_ms=%d",
            fmt,
            len(sessions),
            price_kwh,
            int((time.monotonic() - started) * 1000),
        )
        prefix = translate("xlsx_filename_prefix", lang)
        all_token = translate("xlsx_filename_all", lang)
        rfid_suffix = sanitize_filename_token(data.get("rfid"), fallback=all_token)

        if fmt == "pdf":
            output = PdfResult().gen_output_file(
                sessions,
                price_kwh,
                lang=lang,
                rfid_aliases=aliases,
                period_start=start_dt,
                period_end=end_dt,
                station_name=cp.name or cp.id,
                rfid_filter=(data.get("rfid") or "").strip() or None,
                price_history=active_history,
            )
            return send_file(
                output,
                as_attachment=True,
                download_name=build_export_filename(prefix, start_dt, end_dt, "pdf", rfid_suffix),
                mimetype="application/pdf",
            )

        if fmt == "csv":
            output = CsvResult().gen_output_file(
                sessions,
                price_kwh,
                lang=lang,
                rfid_aliases=aliases,
                price_history=active_history,
            )
            return send_file(
                output,
                as_attachment=True,
                download_name=build_export_filename(prefix, start_dt, end_dt, "csv", rfid_suffix),
                mimetype="text/csv; charset=utf-8",
            )

        output = XlsxResult().gen_output_file(
            sessions,
            price_kwh,
            lang=lang,
            rfid_aliases=aliases,
            price_history=active_history,
        )
        return send_file(
            output,
            as_attachment=True,
            download_name=build_export_filename(prefix, start_dt, end_dt, "xlsx", rfid_suffix),
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
    except PermissionError as exc:
        return jsonify({"error": str(exc)}), 403
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        msg, status = _format_api_error(exc, lang)
        return jsonify({"error": msg}), status


@app.route("/api/export", methods=["POST"])
async def api_export():
    """Export filtered charging sessions to Excel (.xlsx)."""
    return await _run_export("xlsx")


@app.route("/api/export/pdf", methods=["POST"])
async def api_export_pdf():
    """Export filtered charging sessions as a printable PDF billing statement."""
    return await _run_export("pdf")


@app.route("/api/export/csv", methods=["POST"])
async def api_export_csv():
    """Export filtered charging sessions to UTF-8 CSV."""
    return await _run_export("csv")


@app.route("/config", methods=["GET"])
def show_config_form():
    cfg = _get_cfg()
    key = get_or_create_encryption_key()
    conn = cfg.get_connection_config(key)
    price_kwh = cfg.get_price_kwh()
    lang = _resolve_request_lang(cfg)
    return render_template(
        "config.html",
        connection=_safe_connection_payload(conn),
        price_kwh=price_kwh,
        default_base_url=DEFAULT_BASE_URL,
        current_lang=lang,
        t=TRANSLATIONS[lang],
        translations=TRANSLATIONS,
    )


@app.route("/generate_cfg", methods=["POST"])
def generate_cfg():
    """Backwards-compatible form handler that respects decoupled fields and validation."""
    cfg = _get_cfg()
    lang = _resolve_request_lang(cfg)
    key = get_or_create_encryption_key()
    email = request.form.get("email", "").strip()
    password = request.form.get("password", "")
    api_key = request.form.get("api_key", "").strip()
    raw_url = request.form.get("base_url", DEFAULT_BASE_URL).strip() or DEFAULT_BASE_URL
    price_raw = request.form.get("price_kwh", "").strip()

    try:
        validated_url = validate_base_url(raw_url)
    except ValueError as exc:
        log.info("Base URL rejected on %s: %s", request.path, exc)
        return jsonify({"error": translate("err_invalid_base_url", lang)}), 400

    if price_raw:
        try:
            parsed_price = parse_price_value(price_raw)
            if parsed_price is None or parsed_price < 0:
                raise ValueError("negative price")
        except ValueError:
            return jsonify({"error": translate("err_invalid_price", lang)}), 400

    conn = cfg.save_connection_config(
        email=email or None,
        password=password,
        api_key=api_key,
        base_url=validated_url,
        key=key,
    )
    if price_raw:
        cfg.save_price_kwh(price_raw)
        mqtt_bridge.publish_price_update()
    mqtt_bridge.trigger_sync()

    return render_template(
        "config.html",
        success=True,
        connection=_safe_connection_payload(conn),
        price_kwh=cfg.get_price_kwh(),
        default_base_url=DEFAULT_BASE_URL,
        current_lang=lang,
        t=TRANSLATIONS[lang],
        translations=TRANSLATIONS,
    )


if __name__ == "__main__":
    import socket

    host = os.getenv("HOST", "127.0.0.1")
    port = int(os.getenv("PORT", "5000"))
    if "PORT" not in os.environ:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            if sock.connect_ex((host if host != "0.0.0.0" else "127.0.0.1", port)) == 0 or (
                host == "0.0.0.0" and sock.connect_ex(("localhost", port)) == 0
            ):
                log.warning("Port %d is already in use (e.g. macOS AirPlay); switching to 5050", port)
                port = 5050
    cert_file = os.getenv("TLS_CERT_FILE", "").strip()
    key_file = os.getenv("TLS_KEY_FILE", "").strip()
    ssl_ctx = (cert_file, key_file) if (cert_file and key_file) else None
    app.run(host=host, port=port, debug=False, ssl_context=ssl_ctx)
