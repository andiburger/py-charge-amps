from dataclasses import field
from datetime import date, datetime, timezone
import ipaddress
import math
import os
import re
import tempfile
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ciso8601 import parse_datetime
from cryptography.fernet import Fernet, InvalidToken
from dataclasses_json import config
from dotenv import load_dotenv
from marshmallow import fields

from utils.logging_setup import get_logger

log = get_logger("utils")
MAX_PRICE_CENTS = 100_000.0
MAX_EXPORT_FILENAME_LEN = 40


def datetime_encoder(x: datetime | None) -> str | None:
    return datetime.isoformat(x) if x is not None else None


def datetime_decoder(x: str | None) -> datetime | None:
    return parse_datetime(x) if x is not None else None


def datetime_field():
    return field(
        default=None,
        metadata=config(
            encoder=datetime_encoder,
            decoder=datetime_decoder,
            mm_field=fields.DateTime(format="iso"),
        ),
    )


def get_app_timezone():
    """Return configured `TZ` timezone (e.g. `Europe/Berlin`), falling back to system local timezone."""
    tz_name = (os.getenv("TZ") or "").strip()
    if tz_name:
        try:
            return ZoneInfo(tz_name)
        except (ZoneInfoNotFoundError, KeyError, ValueError):
            log.warning("Unknown TZ=%r; falling back to system local timezone", tz_name)
    return datetime.now().astimezone().tzinfo or timezone.utc


def to_local_naive(dt: datetime | None) -> datetime | None:
    """Convert timezone-aware datetime (e.g. UTC from Charge Amps API) to local naive wall-clock time."""
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(get_app_timezone()).replace(tzinfo=None)
    return dt


def resolve_config_paths() -> tuple[str, str]:
    """Resolve paths for (.env, cfg.ini) across Docker (/data) and local runs."""
    project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    env_path = os.getenv("ENV_PATH")

    if not env_path:
        if os.path.isdir("/data") and os.access("/data", os.W_OK):
            env_path = "/data/.env"
        else:
            env_path = os.path.join(project_root, ".env")

    cfg_path = os.getenv("CFG_PATH")
    if not cfg_path:
        cfg_path = os.path.join(os.path.dirname(os.path.abspath(env_path)), "cfg.ini")

    return env_path, cfg_path


def atomic_write_text(path: str, content: str, mode: int = 0o600) -> None:
    """Write text atomically to `path` with restrictive file permissions (`0o600`)."""
    abs_path = os.path.abspath(path)
    parent = os.path.dirname(abs_path)
    if parent:
        os.makedirs(parent, exist_ok=True)

    fd, tmp_path = tempfile.mkstemp(dir=parent or ".", prefix=".tmp_cfg_")
    try:
        try:
            os.chmod(tmp_path, mode)
        except OSError:
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as tmp_file:
            tmp_file.write(content)
            tmp_file.flush()
            try:
                os.fsync(tmp_file.fileno())
            except OSError:
                pass
        os.replace(tmp_path, abs_path)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise


def generate_key() -> bytes:
    """Generates a Fernet key for encryption/decryption."""
    return Fernet.generate_key()


def encrypt(value: str, key: bytes) -> str:
    """Encrypts a string using the provided Fernet key."""
    fernet = Fernet(key)
    return fernet.encrypt(value.encode()).decode()


def decrypt(token: str, key: bytes) -> str:
    """Decrypts an encrypted string using the provided Fernet key."""
    fernet = Fernet(key)
    return fernet.decrypt(token.encode()).decode()


def decrypt_or_plain(value: str | None, key: bytes) -> str:
    """Safely decrypts a Fernet token, falling back to plaintext or empty string for None/legacy values."""
    if value is None:
        return ""
    cleaned = value.strip()
    if not cleaned or cleaned == "None":
        return ""
    try:
        return decrypt(cleaned, key)
    except (InvalidToken, ValueError, TypeError):
        log.debug("Value is not a valid Fernet token; treating it as plaintext/legacy")
        return cleaned


def parse_price_value(raw_value: str | float | int | None) -> float | None:
    """Parse a finite price value (supports comma and dot decimals). Returns None if empty/None."""
    if raw_value is None:
        return None
    if isinstance(raw_value, bool):
        raise ValueError("Boolean is not a valid price.")
    if isinstance(raw_value, (int, float)):
        parsed = float(raw_value)
    else:
        cleaned = str(raw_value).strip()
        if not cleaned or cleaned == "None":
            return None
        parsed = float(cleaned.replace(",", "."))

    if not math.isfinite(parsed) or parsed > MAX_PRICE_CENTS:
        raise ValueError("Price out of valid finite range.")
    return parsed


def resolve_price_for_date(
    dt_or_date: datetime | date | str | None,
    default_price: float,
    price_history: list[dict] | None = None,
) -> float:
    """Resolve the active tariff (ct/kWh) for a local calendar date from sorted `price_history`."""
    if not price_history:
        return float(default_price)

    target_date: str
    if isinstance(dt_or_date, datetime):
        local_dt = to_local_naive(dt_or_date)
        target_date = local_dt.date().isoformat() if local_dt is not None else datetime.now(get_app_timezone()).date().isoformat()
    elif isinstance(dt_or_date, date):
        target_date = dt_or_date.isoformat()
    elif isinstance(dt_or_date, str) and dt_or_date.strip():
        raw = dt_or_date.strip()
        parsed_dt = None
        try:
            parsed_dt = parse_datetime(raw)
        except ValueError:
            parsed_dt = None
        if parsed_dt is not None:
            target_date = to_local_naive(parsed_dt).date().isoformat()
        elif re.match(r"^\d{4}-\d{2}-\d{2}", raw):
            target_date = raw[:10]
        else:
            target_date = datetime.now(get_app_timezone()).date().isoformat()
    else:
        target_date = datetime.now(get_app_timezone()).date().isoformat()

    matched_price: float | None = None
    matched_date = ""
    for entry in price_history:
        eff_date = str(entry.get("effective_date") or "").strip()
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", eff_date):
            continue
        if eff_date <= target_date and eff_date >= matched_date:
            raw_p = entry.get("price_kwh")
            if raw_p is None:
                continue
            matched_date = eff_date
            matched_price = float(raw_p)

    return matched_price if matched_price is not None else float(default_price)


def validate_base_url(
    raw_url: str | None,
    allow_http: bool | None = None,
    allow_private_hosts: bool | None = None,
) -> str:
    """Validate and normalize the API Base URL to prevent SSRF and cleartext credential leaks."""
    if not raw_url or not str(raw_url).strip():
        raise ValueError("Base URL is required.")

    cleaned = str(raw_url).strip()
    parsed = urlparse(cleaned)

    http_ok = (
        allow_http
        if allow_http is not None
        else os.getenv("ALLOW_INSECURE_HTTP", "").lower() in ("1", "true", "yes")
    )
    allowed_schemes = ("https", "http") if http_ok else ("https",)

    if parsed.scheme.lower() not in allowed_schemes:
        raise ValueError("Base URL must use HTTPS.")
    if not parsed.hostname:
        raise ValueError("Base URL must contain a valid hostname.")
    if parsed.username or parsed.password:
        raise ValueError("Base URL must not embed credentials.")
    if parsed.query or parsed.fragment:
        raise ValueError("Base URL must not contain query parameters or fragments.")

    private_ok = (
        allow_private_hosts
        if allow_private_hosts is not None
        else os.getenv("ALLOW_PRIVATE_HOSTS", "").lower() in ("1", "true", "yes")
    )
    host_lower = parsed.hostname.lower()
    if not private_ok:
        if host_lower in ("localhost", "localhost.localdomain"):
            raise ValueError("Loopback hosts are not allowed.")
        try:
            ip_obj = ipaddress.ip_address(host_lower)
            if (
                ip_obj.is_loopback
                or ip_obj.is_link_local
                or ip_obj.is_unspecified
                or ip_obj.is_private
                or ip_obj.is_multicast
            ):
                raise ValueError("Private, loopback, or link-local IP addresses are not allowed.")
        except ValueError as exc:
            # If host_lower is a domain name, ip_address() raises ValueError with 'does not appear to be'
            if "not allowed" in str(exc):
                raise

    normalized_path = parsed.path.rstrip("/")
    return f"{parsed.scheme.lower()}://{parsed.netloc}{normalized_path}"


def sanitize_filename_token(raw: str | None, fallback: str = "all") -> str:
    """Sanitize untrusted text for safe inclusion in an HTTP download filename."""
    if not raw:
        return fallback
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "", str(raw).strip())[:32]
    return cleaned or fallback


def build_export_filename(
    prefix: str,
    start_dt: datetime,
    end_dt: datetime,
    ext: str,
    rfid_token: str | None = None,
    max_len: int = MAX_EXPORT_FILENAME_LEN,
) -> str:
    """Build a safe export filename strictly bounded to `max_len` characters (default 40), preserving dates and extension."""
    clean_ext = "." + ext.lstrip(".").lower()
    dates_part = f"{start_dt.strftime('%Y%m%d')}-{end_dt.strftime('%Y%m%d')}"
    clean_prefix = sanitize_filename_token(prefix, fallback="export")
    clean_rfid = sanitize_filename_token(rfid_token, fallback="") if rfid_token else ""

    tail = f"_{dates_part}{clean_ext}"
    head_budget = max_len - len(tail)
    if head_budget <= 0:
        stem = dates_part[: max(1, max_len - len(clean_ext))]
        return f"{stem}{clean_ext}"[:max_len]

    if clean_rfid:
        full_head = f"{clean_prefix}_{clean_rfid}"
        if len(full_head) <= head_budget:
            head = full_head
        else:
            p_keep = min(len(clean_prefix), max(3, (head_budget - 1) // 2))
            r_budget = head_budget - p_keep - 1
            if r_budget >= 1:
                head = f"{clean_prefix[:p_keep]}_{clean_rfid[:r_budget]}"
            else:
                head = clean_prefix[:head_budget]
    else:
        head = clean_prefix[:head_budget]

    return f"{head}{tail}"[:max_len]


def get_or_create_encryption_key(env_path: str | None = None) -> bytes:
    """
    Get or create an encryption key for credential encryption.
    Saved atomically with 0600 permissions when created.
    """
    resolved_env_path = env_path or resolve_config_paths()[0]
    load_dotenv(dotenv_path=resolved_env_path)
    key = os.getenv("EMAIL_ENCRYPTION_KEY")

    if not key and os.path.exists(resolved_env_path):
        with open(resolved_env_path, "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("EMAIL_ENCRYPTION_KEY="):
                    candidate = line.split("=", 1)[1].strip().strip('"').strip("'")
                    if candidate:
                        key = candidate
                        break

    if key:
        return key.encode() if isinstance(key, str) else key

    key = Fernet.generate_key().decode()
    log.warning(
        "No encryption key found in %s; generating a new one. "
        "Credentials encrypted with a previous key cannot be decrypted and must be re-entered.",
        resolved_env_path,
    )

    if os.path.exists(resolved_env_path):
        with open(resolved_env_path, "r", encoding="utf-8") as f:
            lines = f.readlines()
    else:
        lines = []

    key_written = False
    for i, line in enumerate(lines):
        if line.startswith("EMAIL_ENCRYPTION_KEY="):
            lines[i] = f"EMAIL_ENCRYPTION_KEY={key}\n"
            key_written = True
            break
    if not key_written:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        lines.append(f"EMAIL_ENCRYPTION_KEY={key}\n")

    atomic_write_text(resolved_env_path, "".join(lines), mode=0o600)
    os.environ["EMAIL_ENCRYPTION_KEY"] = key
    return key.encode()
