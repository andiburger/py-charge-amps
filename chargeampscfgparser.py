import configparser
import os
from utils.utils import (
    decrypt_or_plain,
    encrypt,
    get_or_create_encryption_key,
    parse_price_value,
    resolve_config_paths,
)

DEFAULT_BASE_URL = "https://eapi.charge.space"


class ChargeAmpsCfgParser:
    """Configuration manager for Charge Amps connection credentials and pricing.
    Keeps connection/API token settings strictly decoupled from electricity pricing.
    """

    def __init__(self, cfgFile: str | None = None):
        self._cfg_path = cfgFile or resolve_config_paths()[1]
        self.__config = configparser.ConfigParser()
        self.__config.optionxform = str  # preserve camelCase keys like apiKey, baseUrl, pricekWh
        if os.path.exists(self._cfg_path):
            self.__config.read(self._cfg_path, encoding="utf-8")

    @property
    def cfg_path(self) -> str:
        return self._cfg_path

    def _ensure_sections(self) -> None:
        if "USERDATA" not in self.__config:
            self.__config["USERDATA"] = {}
        if "GENERAL" not in self.__config:
            self.__config["GENERAL"] = {}

    def _write(self) -> None:
        cfg_dir = os.path.dirname(os.path.abspath(self._cfg_path))
        if cfg_dir:
            os.makedirs(cfg_dir, exist_ok=True)
        with open(self._cfg_path, "w", encoding="utf-8") as configfile:
            self.__config.write(configfile)

    def get_user_data(self) -> dict:
        """Backwards-compatible raw user data accessor."""
        userdata = self.__config["USERDATA"] if "USERDATA" in self.__config else {}
        return {
            "email": userdata.get("email", "None"),
            "password": userdata.get("password", "None"),
            "apiKey": userdata.get("apiKey", userdata.get("apikey", "None")),
        }

    def get_general_data(self) -> dict:
        """Backwards-compatible raw general data accessor."""
        general = self.__config["GENERAL"] if "GENERAL" in self.__config else {}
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
        """Save connection & API credentials without modifying the configured price."""
        enc_key = key or get_or_create_encryption_key()
        current = self.get_connection_config(enc_key)
        self._ensure_sections()

        new_email = email.strip() if email is not None else current["email"]
        # Keep existing secret if caller passes empty string during partial update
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

        self.__config["USERDATA"]["email"] = encrypt(new_email, enc_key) if new_email else "None"
        self.__config["USERDATA"]["password"] = (
            encrypt(new_password, enc_key) if new_password else "None"
        )
        self.__config["USERDATA"]["apiKey"] = (
            encrypt(new_api_key, enc_key) if new_api_key else "None"
        )
        self.__config["GENERAL"]["baseUrl"] = new_base_url
        if "pricekWh" not in self.__config["GENERAL"] and "pricekwh" not in self.__config["GENERAL"]:
            self.__config["GENERAL"]["pricekWh"] = "None"

        self._write()
        return self.get_connection_config(enc_key)

    def get_price_kwh(self) -> float | None:
        """Return configured price in ct/kWh (or None if not configured yet)."""
        general = self.__config["GENERAL"] if "GENERAL" in self.__config else {}
        pricing = self.__config["PRICING"] if "PRICING" in self.__config else {}
        raw = pricing.get("pricekWh", general.get("pricekWh", general.get("pricekwh")))
        try:
            return parse_price_value(raw)
        except ValueError:
            return None

    def save_price_kwh(self, price_kwh: str | float | int) -> float:
        """Save price per kWh (in cents) completely independently of connection/API settings."""
        parsed = parse_price_value(price_kwh)
        if parsed is None or parsed < 0:
            raise ValueError("Bitte einen gültigen Preis ≥ 0 eingeben.")

        self._ensure_sections()
        if "baseUrl" not in self.__config["GENERAL"] and "baseurl" not in self.__config["GENERAL"]:
            self.__config["GENERAL"]["baseUrl"] = DEFAULT_BASE_URL

        formatted = f"{parsed:.4f}".rstrip("0").rstrip(".")
        self.__config["GENERAL"]["pricekWh"] = formatted
        if "PRICING" in self.__config:
            self.__config["PRICING"]["pricekWh"] = formatted

        self._write()
        return parsed
