from cryptography.fernet import Fernet, InvalidToken
import os
from dotenv import load_dotenv

from dataclasses import field
from datetime import datetime

from ciso8601 import parse_datetime
from dataclasses_json import config
from marshmallow import fields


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
        return cleaned


def parse_price_value(raw_value: str | float | int | None) -> float | None:
    """Parse a price value (supports comma and dot decimals). Returns None if empty/None."""
    if raw_value is None:
        return None
    if isinstance(raw_value, (int, float)):
        return float(raw_value)
    cleaned = str(raw_value).strip()
    if not cleaned or cleaned == "None":
        return None
    normalized = cleaned.replace(",", ".")
    return float(normalized)


def get_or_create_encryption_key(env_path: str | None = None) -> bytes:
    """
    Get or create an encryption key for credential encryption.
    If the key already exists in the environment or .env file, it will be returned.
    If not, a new key will be generated and saved to the .env file.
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
    env_dir = os.path.dirname(os.path.abspath(resolved_env_path))
    if env_dir:
        os.makedirs(env_dir, exist_ok=True)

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

    with open(resolved_env_path, "w", encoding="utf-8") as f:
        f.writelines(lines)

    os.environ["EMAIL_ENCRYPTION_KEY"] = key
    return key.encode()
