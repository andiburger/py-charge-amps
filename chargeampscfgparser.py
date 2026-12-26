import configparser
from datetime import datetime, timezone
from io import StringIO
import os
import re
import threading
from utils.i18n import DEFAULT_LANGUAGE, SUPPORTED_LANGUAGES, normalize_language
from utils.logging_setup import get_logger
from utils.utils import (
    atomic_write_text,
    decrypt_or_plain,
    encrypt,
    get_or_create_encryption_key,
    parse_price_value,
    resolve_config_paths,
    resolve_price_for_date,
    to_local_naive,
)

DEFAULT_BASE_URL = "https://eapi.charge.space"
log = get_logger("config")
RFID_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
PRICE_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CFG_LOCK = threading.RLock()


class ChargeAmpsCfgParser:
    """Configuration manager for Charge Amps connection credentials, pricing, and UI language.
    Uses RawConfigParser (no %-interpolation crashes) and atomic 0600 writes.
    """

    def __init__(self, cfgFile: str | None = None):
        self._cfg_path = cfgFile or resolve_config_paths()[1]
        self.__config = configparser.RawConfigParser()
        self.__config.optionxform = str
        if os.path.exists(self._cfg_path):
            try:
                self.__config.read(self._cfg_path, encoding="utf-8")
            except configparser.Error as exc:
                # Recover cleanly if cfg.ini was manually corrupted
                log.warning(
                    "Config file %s is unreadable (%s); falling back to defaults",
                    self._cfg_path,
                    type(exc).__name__,
                )
                self.__config = configparser.RawConfigParser()
                self.__config.optionxform = str

    @property
    def cfg_path(self) -> str:
        return self._cfg_path

    def _ensure_sections(self) -> None:
        if not self.__config.has_section("USERDATA"):
            self.__config.add_section("USERDATA")
        if not self.__config.has_section("GENERAL"):
            self.__config.add_section("GENERAL")

    def _write(self) -> None:
        with _CFG_LOCK:
            buf = StringIO()
            self.__config.write(buf)
            atomic_write_text(self._cfg_path, buf.getvalue(), mode=0o600)

    def get_user_data(self) -> dict:
        """Backwards-compatible raw user data accessor."""
        userdata = dict(self.__config.items("USERDATA")) if self.__config.has_section("USERDATA") else {}
        return {
            "email": userdata.get("email", "None"),
            "password": userdata.get("password", "None"),
            "apiKey": userdata.get("apiKey", userdata.get("apikey", "None")),
        }

    def get_general_data(self) -> dict:
        """Backwards-compatible raw general data accessor."""
        general = dict(self.__config.items("GENERAL")) if self.__config.has_section("GENERAL") else {}
        return {
            "baseUrl": general.get("baseUrl", general.get("baseurl", DEFAULT_BASE_URL)),
            "pricekWh": general.get("pricekWh", general.get("pricekwh", "None")),
        }

    def get_connection_config(self, key: bytes | None = None) -> dict:
        """Return decrypted connection & API configuration and status metadata."""
        enc_key = key or get_or_create_encryption_key()
        raw_user = self.get_user_data()
        raw_general = self.get_general_data()

        email = decrypt_or_plain(raw_user.get("email"), enc_key)
        password = decrypt_or_plain(raw_user.get("password"), enc_key)
        api_key = decrypt_or_plain(raw_user.get("apiKey"), enc_key)

        raw_base_url = (raw_general.get("baseUrl") or "").strip()
        base_url = (
            DEFAULT_BASE_URL
            if not raw_base_url or raw_base_url == "None"
            else raw_base_url.rstrip("/")
        )

        masked_api_key = ""
        if api_key:
            if len(api_key) > 6:
                masked_api_key = f"{api_key[:2]}{'•' * 8}{api_key[-4:]}"
            else:
                masked_api_key = "•" * 8

        return {
            "email": email,
            "password": password,
            "api_key": api_key,
            "base_url": base_url,
            "has_password": bool(password),
            "has_api_key": bool(api_key),
            "masked_api_key": masked_api_key,
            "is_configured": bool(email and password and api_key),
        }

    def save_connection_config(
        self,
        email: str | None = None,
        password: str | None = None,
        api_key: str | None = None,
        base_url: str | None = None,
        key: bytes | None = None,
    ) -> dict:
        """Save connection & API credentials without modifying the configured price or language."""
        enc_key = key or get_or_create_encryption_key()
        current = self.get_connection_config(enc_key)
        self._ensure_sections()

        new_email = email.strip() if email is not None else current["email"]
        new_password = (
            password if (password is not None and password != "") else current["password"]
        )
        new_api_key = (
            api_key.strip()
            if (api_key is not None and api_key.strip() != "")
            else current["api_key"]
        )
        cleaned_url = (base_url or "").strip().rstrip("/")
        new_base_url = cleaned_url if cleaned_url else (current["base_url"] or DEFAULT_BASE_URL)

        self.__config.set("USERDATA", "email", encrypt(new_email, enc_key) if new_email else "None")
        self.__config.set(
            "USERDATA", "password", encrypt(new_password, enc_key) if new_password else "None"
        )
        self.__config.set(
            "USERDATA", "apiKey", encrypt(new_api_key, enc_key) if new_api_key else "None"
        )
        self.__config.set("GENERAL", "baseUrl", new_base_url)
        if not self.__config.has_option("GENERAL", "pricekWh") and not self.__config.has_option("GENERAL", "pricekwh"):
            self.__config.set("GENERAL", "pricekWh", "None")

        self._write()
        return self.get_connection_config(enc_key)

    def get_price_kwh(self) -> float | None:
        """Return configured price in ct/kWh (or None if not configured yet)."""
        general = dict(self.__config.items("GENERAL")) if self.__config.has_section("GENERAL") else {}
        pricing = dict(self.__config.items("PRICING")) if self.__config.has_section("PRICING") else {}
        raw = pricing.get("pricekWh", general.get("pricekWh", general.get("pricekwh")))
        try:
            parsed = parse_price_value(raw)
            if parsed is not None and parsed < 0:
                return None
            return parsed
        except ValueError:
            return None

    def save_price_kwh(self, price_kwh: str | float | int) -> float:
        """Save price per kWh (in cents) completely independently of connection/API settings."""
        parsed = parse_price_value(price_kwh)
        if parsed is None or parsed < 0:
            raise ValueError("Invalid electricity price.")

        self._ensure_sections()
        if not self.__config.has_option("GENERAL", "baseUrl") and not self.__config.has_option("GENERAL", "baseurl"):
            self.__config.set("GENERAL", "baseUrl", DEFAULT_BASE_URL)

        formatted = f"{parsed:.4f}".rstrip("0").rstrip(".")
        self.__config.set("GENERAL", "pricekWh", formatted)
        if self.__config.has_section("PRICING"):
            self.__config.set("PRICING", "pricekWh", formatted)

        self._write()
        return parsed

    def get_price_history(self) -> list[dict]:
        """Return historical tariff entries sorted ascending by `effective_date` (`YYYY-MM-DD`)."""
        if not self.__config.has_section("PRICE_HISTORY"):
            return []
        entries: list[dict] = []
        for raw_date, raw_price in self.__config.items("PRICE_HISTORY"):
            eff_date = (raw_date or "").strip()
            if not PRICE_DATE_RE.match(eff_date):
                continue
            try:
                datetime.strptime(eff_date, "%Y-%m-%d")
                parsed = parse_price_value(raw_price)
                if parsed is None or parsed < 0:
                    continue
            except ValueError:
                continue
            entries.append({"effective_date": eff_date, "price_kwh": parsed})
        entries.sort(key=lambda item: item["effective_date"])
        return entries

    def save_price_history_entry(self, effective_date: str, price_kwh: str | float | int) -> list[dict]:
        """Add or update a tariff entry effective from `YYYY-MM-DD` (ct/kWh)."""
        eff_date = (effective_date or "").strip()
        if not PRICE_DATE_RE.match(eff_date):
            raise ValueError("Invalid tariff effective date.")
        try:
            datetime.strptime(eff_date, "%Y-%m-%d")
        except ValueError as exc:
            raise ValueError("Invalid tariff effective date.") from exc

        parsed = parse_price_value(price_kwh)
        if parsed is None or parsed < 0:
            raise ValueError("Invalid electricity price.")

        if not self.__config.has_section("PRICE_HISTORY"):
            self.__config.add_section("PRICE_HISTORY")
        formatted = f"{parsed:.4f}".rstrip("0").rstrip(".")
        self.__config.set("PRICE_HISTORY", eff_date, formatted)
        self._write()
        return self.get_price_history()

    def delete_price_history_entry(self, effective_date: str) -> list[dict]:
        """Delete a tariff history entry for `YYYY-MM-DD` if present."""
        eff_date = (effective_date or "").strip()
        if not PRICE_DATE_RE.match(eff_date):
            raise ValueError("Invalid tariff effective date.")
        try:
            datetime.strptime(eff_date, "%Y-%m-%d")
        except ValueError as exc:
            raise ValueError("Invalid tariff effective date.") from exc

        if self.__config.has_section("PRICE_HISTORY") and self.__config.has_option("PRICE_HISTORY", eff_date):
            self.__config.remove_option("PRICE_HISTORY", eff_date)
            self._write()
        return self.get_price_history()

    def get_effective_price_kwh(self, dt: datetime | None = None) -> float | None:
        """Return effective electricity price (ct/kWh) for `dt` (defaults to now), using history then fallback."""
        default_price = self.get_price_kwh()
        history = self.get_price_history()
        ref_dt = dt or datetime.now(timezone.utc)
        if not history:
            return default_price
        if default_price is not None:
            return resolve_price_for_date(ref_dt, default_price, history)

        target_date = to_local_naive(ref_dt).date().isoformat()
        matched: float | None = None
        for entry in history:
            if entry["effective_date"] <= target_date:
                matched = float(entry["price_kwh"])
        return matched

    def get_language(self) -> str | None:
        """Return persisted UI language code if explicitly saved, otherwise None."""
        if not self.__config.has_section("GENERAL"):
            return None
        raw = self.__config.get("GENERAL", "language", fallback="").strip()
        if not raw or raw == "None":
            return None
        code = normalize_language(raw)
        return code if raw.lower().split("-")[0] in SUPPORTED_LANGUAGES else DEFAULT_LANGUAGE

    def save_language(self, lang: str) -> str:
        """Save UI language preference independently of price and API credentials."""
        code = normalize_language(lang)
        self._ensure_sections()
        self.__config.set("GENERAL", "language", code)
        self._write()
        return code

    def get_rfid_aliases(self) -> dict[str, str]:
        """Return mapping of uppercase RFID tag -> human-readable alias."""
        if not self.__config.has_section("RFID_ALIASES"):
            return {}
        aliases: dict[str, str] = {}
        for raw_tag, raw_alias in self.__config.items("RFID_ALIASES"):
            tag = raw_tag.strip().upper()
            alias = (raw_alias or "").strip()
            if tag and alias and alias != "None":
                aliases[tag] = alias
        return aliases

    def save_rfid_alias(self, rfid: str, alias: str | None) -> dict[str, str]:
        """Set or delete (if alias is empty) a human-readable alias for an RFID tag."""
        tag = (rfid or "").strip().upper()
        if not tag or not RFID_KEY_RE.match(tag):
            raise ValueError("Invalid RFID tag identifier.")

        cleaned_alias = re.sub(r"[\r\n\t]", " ", (alias or "")).strip()[:80]
        if not self.__config.has_section("RFID_ALIASES"):
            self.__config.add_section("RFID_ALIASES")

        if cleaned_alias:
            self.__config.set("RFID_ALIASES", tag, cleaned_alias)
        else:
            self.__config.remove_option("RFID_ALIASES", tag)

        self._write()
        return self.get_rfid_aliases()

    def get_oidc_config(self, key: bytes | None = None) -> dict:
        """Return decrypted OIDC / SSO configuration with environment variable fallbacks and toggle state."""
        enc_key = key or get_or_create_encryption_key()
        sec = dict(self.__config.items("OIDC")) if self.__config.has_section("OIDC") else {}

        env_enabled_raw = (os.getenv("OIDC_ENABLED") or "").strip().lower()
        env_forced_off = env_enabled_raw in ("0", "false", "no")

        if "enabled" in sec and sec["enabled"].strip() not in ("", "None"):
            cfg_enabled = sec["enabled"].strip().lower() in ("1", "true", "yes")
        else:
            cfg_enabled = env_enabled_raw in ("1", "true", "yes")

        enabled = False if env_forced_off else cfg_enabled

        raw_provider = (sec.get("providerName") or "").strip()
        if not raw_provider or raw_provider == "None":
            raw_provider = (os.getenv("OIDC_PROVIDER_NAME") or "authentik").strip() or "SSO"
        provider_name = re.sub(r"[\r\n\t]", " ", raw_provider)[:40]

        raw_issuer = (sec.get("issuerUrl") or "").strip()
        if not raw_issuer or raw_issuer == "None":
            raw_issuer = (os.getenv("OIDC_ISSUER_URL") or "").strip()
        issuer_url = "" if raw_issuer == "None" else raw_issuer

        raw_client_id = (sec.get("clientId") or "").strip()
        if not raw_client_id or raw_client_id == "None":
            raw_client_id = (os.getenv("OIDC_CLIENT_ID") or "").strip()
        client_id = "" if raw_client_id == "None" else raw_client_id

        client_secret = decrypt_or_plain(sec.get("clientSecret"), enc_key)
        if not client_secret:
            client_secret = (os.getenv("OIDC_CLIENT_SECRET") or "").strip()

        raw_admin_group = (sec.get("adminGroup") or "").strip()
        if not raw_admin_group or raw_admin_group == "None":
            raw_admin_group = (os.getenv("OIDC_ADMIN_GROUP") or "").strip()
        admin_group = "" if raw_admin_group == "None" else raw_admin_group[:120]

        if "autoCreateUsers" in sec and sec["autoCreateUsers"].strip() not in ("", "None"):
            auto_create_users = sec["autoCreateUsers"].strip().lower() not in ("0", "false", "no")
        else:
            auto_create_users = (os.getenv("OIDC_AUTO_CREATE_USERS", "true").strip().lower() not in ("0", "false", "no"))

        masked_secret = ""
        if client_secret:
            if len(client_secret) > 6:
                masked_secret = f"{client_secret[:2]}{'•' * 8}{client_secret[-4:]}"
            else:
                masked_secret = "•" * 8

        is_configured = bool(issuer_url and client_id and client_secret)
        return {
            "enabled": enabled,
            "env_forced_off": env_forced_off,
            "provider_name": provider_name,
            "issuer_url": issuer_url,
            "client_id": client_id,
            "client_secret": client_secret,
            "has_client_secret": bool(client_secret),
            "masked_client_secret": masked_secret,
            "admin_group": admin_group,
            "auto_create_users": auto_create_users,
            "is_configured": is_configured,
            "is_active": bool(enabled and is_configured),
        }

    def save_oidc_config(
        self,
        enabled: bool,
        provider_name: str | None = None,
        issuer_url: str | None = None,
        client_id: str | None = None,
        client_secret: str | None = None,
        admin_group: str | None = None,
        auto_create_users: bool = True,
        key: bytes | None = None,
    ) -> dict:
        """Persist OIDC / SSO settings atomically (encrypting client_secret) without touching API or price config."""
        enc_key = key or get_or_create_encryption_key()
        current = self.get_oidc_config(enc_key)
        self._ensure_sections()
        if not self.__config.has_section("OIDC"):
            self.__config.add_section("OIDC")

        clean_provider = re.sub(r"[\r\n\t]", " ", (provider_name or "").strip())[:40] or (
            current["provider_name"] or "authentik"
        )
        clean_issuer = (issuer_url if issuer_url is not None else current["issuer_url"]).strip()
        clean_client_id = re.sub(r"[\r\n\t]", "", (client_id if client_id is not None else current["client_id"]).strip())[:160]
        new_secret = (
            client_secret.strip()
            if (client_secret is not None and client_secret.strip() != "")
            else current["client_secret"]
        )
        clean_admin_group = re.sub(
            r"[\r\n\t]", " ", (admin_group if admin_group is not None else current["admin_group"]).strip()
        )[:120]

        self.__config.set("OIDC", "enabled", "true" if enabled else "false")
        self.__config.set("OIDC", "providerName", clean_provider)
        self.__config.set("OIDC", "issuerUrl", clean_issuer if clean_issuer else "None")
        self.__config.set("OIDC", "clientId", clean_client_id if clean_client_id else "None")
        self.__config.set(
            "OIDC", "clientSecret", encrypt(new_secret, enc_key) if new_secret else "None"
        )
        self.__config.set("OIDC", "adminGroup", clean_admin_group if clean_admin_group else "None")
        self.__config.set("OIDC", "autoCreateUsers", "true" if auto_create_users else "false")

        self._write()
        return self.get_oidc_config(enc_key)

    def get_mqtt_config(self, key: bytes | None = None) -> dict:
        """Return decrypted Home Assistant MQTT Auto-Discovery configuration with env fallbacks."""
        enc_key = key or get_or_create_encryption_key()
        sec = dict(self.__config.items("MQTT")) if self.__config.has_section("MQTT") else {}

        env_enabled_raw = (os.getenv("MQTT_ENABLED") or "").strip().lower()
        env_forced_off = env_enabled_raw in ("0", "false", "no")

        if "enabled" in sec and sec["enabled"].strip() not in ("", "None"):
            cfg_enabled = sec["enabled"].strip().lower() in ("1", "true", "yes")
        else:
            cfg_enabled = env_enabled_raw in ("1", "true", "yes")
        enabled = False if env_forced_off else cfg_enabled

        raw_host = (sec.get("host") or "").strip()
        if not raw_host or raw_host == "None":
            raw_host = (os.getenv("MQTT_HOST") or "").strip()
        host = "" if raw_host == "None" else re.sub(r"[\r\n\t ]", "", raw_host)[:255]

        raw_port = (sec.get("port") or "").strip()
        if not raw_port or raw_port == "None":
            raw_port = (os.getenv("MQTT_PORT") or "1883").strip()
        try:
            port = max(1, min(65535, int(raw_port)))
        except (TypeError, ValueError):
            port = 1883

        raw_user = (sec.get("username") or "").strip()
        if not raw_user or raw_user == "None":
            raw_user = (os.getenv("MQTT_USERNAME") or "").strip()
        username = "" if raw_user == "None" else re.sub(r"[\r\n\t]", "", raw_user)[:128]

        password = decrypt_or_plain(sec.get("password"), enc_key)
        if not password:
            password = (os.getenv("MQTT_PASSWORD") or "").strip()

        if "useTls" in sec and sec["useTls"].strip() not in ("", "None"):
            use_tls = sec["useTls"].strip().lower() in ("1", "true", "yes")
        else:
            use_tls = (os.getenv("MQTT_TLS") or "").strip().lower() in ("1", "true", "yes")

        raw_prefix = (sec.get("discoveryPrefix") or "").strip()
        if not raw_prefix or raw_prefix == "None":
            raw_prefix = (os.getenv("MQTT_DISCOVERY_PREFIX") or "homeassistant").strip()
        discovery_prefix = re.sub(r"[^A-Za-z0-9_/-]", "", raw_prefix).strip("/") or "homeassistant"

        raw_base = (sec.get("baseTopic") or "").strip()
        if not raw_base or raw_base == "None":
            raw_base = (os.getenv("MQTT_BASE_TOPIC") or "chargeamps").strip()
        base_topic = re.sub(r"[^A-Za-z0-9_/-]", "", raw_base).strip("/") or "chargeamps"

        raw_interval = (sec.get("pollInterval") or "").strip()
        if not raw_interval or raw_interval == "None":
            raw_interval = (os.getenv("MQTT_POLL_INTERVAL") or "30").strip()
        try:
            poll_interval = max(15, min(600, int(raw_interval)))
        except (TypeError, ValueError):
            poll_interval = 30

        raw_client_id = (sec.get("clientId") or "").strip()
        if not raw_client_id or raw_client_id == "None":
            raw_client_id = (os.getenv("MQTT_CLIENT_ID") or "py-charge-amps").strip()
        client_id = re.sub(r"[^A-Za-z0-9_.-]", "", raw_client_id)[:64] or "py-charge-amps"

        masked_password = ""
        if password:
            if len(password) > 6:
                masked_password = f"{password[:2]}{'•' * 8}{password[-2:]}"
            else:
                masked_password = "•" * 8

        is_configured = bool(host)
        return {
            "enabled": enabled,
            "env_forced_off": env_forced_off,
            "host": host,
            "port": port,
            "username": username,
            "password": password,
            "has_password": bool(password),
            "masked_password": masked_password,
            "use_tls": use_tls,
            "discovery_prefix": discovery_prefix,
            "base_topic": base_topic,
            "poll_interval": poll_interval,
            "client_id": client_id,
            "is_configured": is_configured,
            "is_active": bool(enabled and is_configured),
        }

    def save_mqtt_config(
        self,
        enabled: bool,
        host: str | None = None,
        port: int | str | None = None,
        username: str | None = None,
        password: str | None = None,
        use_tls: bool = False,
        discovery_prefix: str | None = None,
        base_topic: str | None = None,
        poll_interval: int | str | None = None,
        client_id: str | None = None,
        key: bytes | None = None,
    ) -> dict:
        """Persist Home Assistant MQTT settings atomically (encrypting password)."""
        enc_key = key or get_or_create_encryption_key()
        current = self.get_mqtt_config(enc_key)
        self._ensure_sections()
        if not self.__config.has_section("MQTT"):
            self.__config.add_section("MQTT")

        clean_host = re.sub(
            r"[\r\n\t ]", "", (host if host is not None else current["host"]).strip()
        )[:255]
        try:
            clean_port = int(port if port not in (None, "") else current["port"])
        except (TypeError, ValueError) as exc:
            raise ValueError("Invalid MQTT port.") from exc
        if not (1 <= clean_port <= 65535):
            raise ValueError("Invalid MQTT port.")

        clean_user = re.sub(
            r"[\r\n\t]", "", (username if username is not None else current["username"]).strip()
        )[:128]
        new_password = (
            password
            if (password is not None and password != "")
            else current["password"]
        )
        clean_prefix = re.sub(
            r"[^A-Za-z0-9_/-]",
            "",
            (discovery_prefix if discovery_prefix is not None else current["discovery_prefix"]).strip(),
        ).strip("/") or "homeassistant"
        clean_base = re.sub(
            r"[^A-Za-z0-9_/-]",
            "",
            (base_topic if base_topic is not None else current["base_topic"]).strip(),
        ).strip("/") or "chargeamps"

        try:
            clean_interval = int(
                poll_interval if poll_interval not in (None, "") else current["poll_interval"]
            )
        except (TypeError, ValueError):
            clean_interval = current["poll_interval"]
        clean_interval = max(15, min(600, clean_interval))

        clean_client_id = re.sub(
            r"[^A-Za-z0-9_.-]",
            "",
            (client_id if client_id is not None else current["client_id"]).strip(),
        )[:64] or "py-charge-amps"

        self.__config.set("MQTT", "enabled", "true" if enabled else "false")
        self.__config.set("MQTT", "host", clean_host if clean_host else "None")
        self.__config.set("MQTT", "port", str(clean_port))
        self.__config.set("MQTT", "username", clean_user if clean_user else "None")
        self.__config.set(
            "MQTT", "password", encrypt(new_password, enc_key) if new_password else "None"
        )
        self.__config.set("MQTT", "useTls", "true" if use_tls else "false")
        self.__config.set("MQTT", "discoveryPrefix", clean_prefix)
        self.__config.set("MQTT", "baseTopic", clean_base)
        self.__config.set("MQTT", "pollInterval", str(clean_interval))
        self.__config.set("MQTT", "clientId", clean_client_id)

        self._write()
        return self.get_mqtt_config(enc_key)

    def get_organisations_config(self) -> dict:
        """Return opt-in Enterprise Organisations configuration (disabled by default)."""
        env_raw = (os.getenv("ORG_ENABLED") or "").strip().lower()
        if env_raw in ("0", "false", "no"):
            return {"enabled": False, "env_forced_off": True}

        sec = dict(self.__config.items("ORGANISATIONS")) if self.__config.has_section("ORGANISATIONS") else {}
        if "enabled" in sec and sec["enabled"].strip() not in ("", "None"):
            enabled = sec["enabled"].strip().lower() in ("1", "true", "yes")
        else:
            enabled = env_raw in ("1", "true", "yes")
        return {"enabled": bool(enabled), "env_forced_off": False}

    def save_organisations_config(self, enabled: bool) -> dict:
        """Persist opt-in Enterprise Organisations toggle atomically."""
        self._ensure_sections()
        if not self.__config.has_section("ORGANISATIONS"):
            self.__config.add_section("ORGANISATIONS")
        self.__config.set("ORGANISATIONS", "enabled", "true" if enabled else "false")
        self._write()
        return self.get_organisations_config()
