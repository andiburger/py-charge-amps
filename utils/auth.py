"""User management, password authentication, and WebAuthn (Passkey: Face ID / Touch ID) verification.

Uses Python standard library + `cryptography` (zero extra third-party auth dependencies).
User records are stored atomically with `0600` permissions in `users.json` alongside `cfg.ini`.
"""

import base64
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
import re
import secrets
import struct
import threading
import time

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa

from utils.logging_setup import get_logger
from utils.utils import atomic_write_text, resolve_config_paths

log = get_logger("auth")

USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{2,48}$")
MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 256
VALID_ROLES = ("admin", "user")
PBKDF2_ITERATIONS = 600_000
MAX_CBOR_DEPTH = 8
MAX_CBOR_COLLECTION_LEN = 256
_USERS_LOCK = threading.RLock()


# ---------------------------------------------------------------------------
# Base64url helpers (WebAuthn standard encoding)
# ---------------------------------------------------------------------------

def b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(val: str) -> bytes:
    cleaned = str(val or "").strip()
    pad = (-len(cleaned)) % 4
    return base64.urlsafe_b64decode(cleaned + ("=" * pad))


# ---------------------------------------------------------------------------
# Minimal RFC 8949 CBOR decoder (for WebAuthn attestationObject & COSE_Key)
# ---------------------------------------------------------------------------

def cbor_decode_item(buf: bytes, offset: int = 0, depth: int = 0):
    """Decode one CBOR data item starting at `offset`, returning `(value, next_offset)`."""
    if depth > MAX_CBOR_DEPTH:
        raise ValueError("CBOR nesting depth exceeded.")
    if offset >= len(buf):
        raise ValueError("Unexpected end of CBOR buffer.")

    initial = buf[offset]
    major = initial >> 5
    addl = initial & 0x1F
    pos = offset + 1

    def read_uint(info: int, p: int) -> tuple[int, int]:
        if info < 24:
            return info, p
        if info == 24:
            if p + 1 > len(buf):
                raise ValueError("Truncated CBOR uint8.")
            return buf[p], p + 1
        if info == 25:
            if p + 2 > len(buf):
                raise ValueError("Truncated CBOR uint16.")
            return struct.unpack(">H", buf[p : p + 2])[0], p + 2
        if info == 26:
            if p + 4 > len(buf):
                raise ValueError("Truncated CBOR uint32.")
            return struct.unpack(">I", buf[p : p + 4])[0], p + 4
        if info == 27:
            if p + 8 > len(buf):
                raise ValueError("Truncated CBOR uint64.")
            return struct.unpack(">Q", buf[p : p + 8])[0], p + 8
        raise ValueError(f"Unsupported CBOR additional info: {info}")

    if major == 0:  # Unsigned integer
        val, pos = read_uint(addl, pos)
        return val, pos
    if major == 1:  # Negative integer
        val, pos = read_uint(addl, pos)
        return -1 - val, pos
    if major == 2:  # Byte string
        length, pos = read_uint(addl, pos)
        if pos + length > len(buf):
            raise ValueError("Truncated CBOR byte string.")
        return buf[pos : pos + length], pos + length
    if major == 3:  # Text string
        length, pos = read_uint(addl, pos)
        if pos + length > len(buf):
            raise ValueError("Truncated CBOR text string.")
        return buf[pos : pos + length].decode("utf-8"), pos + length
    if major == 4:  # Array
        length, pos = read_uint(addl, pos)
        if length > MAX_CBOR_COLLECTION_LEN or length > (len(buf) - pos):
            raise ValueError("CBOR array length out of bounds.")
        arr = []
        for _ in range(length):
            item, pos = cbor_decode_item(buf, pos, depth + 1)
            arr.append(item)
        return arr, pos
    if major == 5:  # Map
        length, pos = read_uint(addl, pos)
        if length > MAX_CBOR_COLLECTION_LEN or length > (len(buf) - pos):
            raise ValueError("CBOR map length out of bounds.")
        mapping = {}
        for _ in range(length):
            k, pos = cbor_decode_item(buf, pos, depth + 1)
            v, pos = cbor_decode_item(buf, pos, depth + 1)
            mapping[k] = v
        return mapping, pos
    if major == 7:  # Simple / booleans / null
        if addl == 20:
            return False, pos
        if addl == 21:
            return True, pos
        if addl in (22, 23):
            return None, pos
    raise ValueError(f"Unsupported CBOR major type: {major}")


def _cose_key_to_public_key_pem(cose_map: dict) -> tuple[str, int]:
    """Convert COSE_Key map (`ES256` alg -7 or `RS256` alg -257) to PEM SubjectPublicKeyInfo."""
    kty = cose_map.get(1)
    alg = cose_map.get(3)

    if kty == 2 and alg == -7:  # EC2 P-256 (ES256 - Apple Face ID / Touch ID standard)
        crv = cose_map.get(-1)
        x_bytes = cose_map.get(-2)
        y_bytes = cose_map.get(-3)
        if crv != 1 or not isinstance(x_bytes, bytes) or not isinstance(y_bytes, bytes):
            raise ValueError("Invalid ES256 COSE key parameters.")
        x_int = int.from_bytes(x_bytes, "big")
        y_int = int.from_bytes(y_bytes, "big")
        pub_numbers = ec.EllipticCurvePublicNumbers(x_int, y_int, ec.SECP256R1())
        pub_key = pub_numbers.public_key()
    elif kty == 3 and alg == -257:  # RSA (RS256 - Windows Hello / hardware key fallback)
        n_bytes = cose_map.get(-1)
        e_bytes = cose_map.get(-2)
        if not isinstance(n_bytes, bytes) or not isinstance(e_bytes, bytes):
            raise ValueError("Invalid RS256 COSE key parameters.")
        pub_numbers = rsa.RSAPublicNumbers(
            int.from_bytes(e_bytes, "big"), int.from_bytes(n_bytes, "big")
        )
        pub_key = pub_numbers.public_key()
    else:
        raise ValueError(f"Unsupported COSE key type/alg: kty={kty}, alg={alg}")

    pem = pub_key.public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("ascii")
    return pem, int(alg)


# ---------------------------------------------------------------------------
# WebAuthn Registration & Assertion Verification
# ---------------------------------------------------------------------------

def verify_webauthn_registration(
    client_data_b64: str,
    attestation_b64: str,
    expected_challenge: str,
    expected_origin: str,
    expected_rp_id: str,
    require_uv: bool = True,
) -> dict:
    """Verify WebAuthn `navigator.credentials.create` response and extract credential + public key."""
    client_data_bytes = b64url_decode(client_data_b64)
    client_data = json.loads(client_data_bytes.decode("utf-8"))
    if not isinstance(client_data, dict):
        raise ValueError("Malformed clientDataJSON object.")

    if client_data.get("type") != "webauthn.create":
        raise ValueError("Invalid WebAuthn ceremony type.")
    if not hmac.compare_digest(str(client_data.get("challenge", "")), expected_challenge):
        raise ValueError("WebAuthn challenge mismatch.")
    if client_data.get("origin") != expected_origin:
        raise ValueError(f"WebAuthn origin mismatch: {client_data.get('origin')}")

    att_obj, _ = cbor_decode_item(b64url_decode(attestation_b64))
    if not isinstance(att_obj, dict) or "authData" not in att_obj:
        raise ValueError("Malformed attestationObject.")

    auth_data: bytes = att_obj["authData"]
    if len(auth_data) < 55:
        raise ValueError("Authenticator data too short.")

    rp_id_hash = auth_data[:32]
    expected_rp_hash = hashlib.sha256(expected_rp_id.encode("utf-8")).digest()
    if not hmac.compare_digest(rp_id_hash, expected_rp_hash):
        raise ValueError("WebAuthn RP ID hash mismatch.")

    flags = auth_data[32]
    user_present = bool(flags & 0x01)
    user_verified = bool(flags & 0x04)
    attested_data_present = bool(flags & 0x40)
    if not user_present or not attested_data_present:
        raise ValueError("Authenticator did not assert user presence or credential data.")
    if require_uv and not user_verified:
        raise ValueError("User verification flag not set.")

    sign_count = struct.unpack(">I", auth_data[33:37])[0]
    # Attested credential data: 16-byte AAGUID + 2-byte credIdLen + credId + COSE_Key
    cred_id_len = struct.unpack(">H", auth_data[53:55])[0]
    cred_id_end = 55 + cred_id_len
    if len(auth_data) <= cred_id_end:
        raise ValueError("Truncated credential ID in authenticatorData.")

    cred_id_bytes = auth_data[55:cred_id_end]
    cose_key_map, _ = cbor_decode_item(auth_data, cred_id_end)
    if not isinstance(cose_key_map, dict):
        raise ValueError("Malformed COSE public key.")

    public_key_pem, alg = _cose_key_to_public_key_pem(cose_key_map)
    return {
        "credential_id": b64url_encode(cred_id_bytes),
        "public_key_pem": public_key_pem,
        "alg": alg,
        "sign_count": sign_count,
    }


def verify_webauthn_assertion(
    client_data_b64: str,
    authenticator_data_b64: str,
    signature_b64: str,
    expected_challenge: str,
    expected_origin: str,
    expected_rp_id: str,
    stored_public_key_pem: str,
    stored_alg: int,
    stored_sign_count: int,
    require_uv: bool = True,
) -> int:
    """Verify WebAuthn `navigator.credentials.get` assertion and return updated `sign_count`."""
    client_data_bytes = b64url_decode(client_data_b64)
    client_data = json.loads(client_data_bytes.decode("utf-8"))
    if not isinstance(client_data, dict):
        raise ValueError("Malformed clientDataJSON object.")

    if client_data.get("type") != "webauthn.get":
        raise ValueError("Invalid WebAuthn assertion type.")
    if not hmac.compare_digest(str(client_data.get("challenge", "")), expected_challenge):
        raise ValueError("WebAuthn challenge mismatch.")
    if client_data.get("origin") != expected_origin:
        raise ValueError("WebAuthn origin mismatch.")

    auth_data = b64url_decode(authenticator_data_b64)
    if len(auth_data) < 37:
        raise ValueError("Authenticator data too short.")

    rp_id_hash = auth_data[:32]
    expected_rp_hash = hashlib.sha256(expected_rp_id.encode("utf-8")).digest()
    if not hmac.compare_digest(rp_id_hash, expected_rp_hash):
        raise ValueError("WebAuthn RP ID hash mismatch.")

    flags = auth_data[32]
    if not (flags & 0x01):
        raise ValueError("User presence flag not set.")
    if require_uv and not (flags & 0x04):
        raise ValueError("User verification flag not set.")

    new_sign_count = struct.unpack(">I", auth_data[33:37])[0]
    if stored_sign_count > 0 and new_sign_count > 0 and new_sign_count <= stored_sign_count:
        raise ValueError("Signature counter anomaly detected.")

    signature_bytes = b64url_decode(signature_b64)
    signed_payload = auth_data + hashlib.sha256(client_data_bytes).digest()
    pub_key = serialization.load_pem_public_key(stored_public_key_pem.encode("ascii"))

    try:
        if stored_alg == -7 and isinstance(pub_key, ec.EllipticCurvePublicKey):
            pub_key.verify(signature_bytes, signed_payload, ec.ECDSA(hashes.SHA256()))
        elif stored_alg == -257 and isinstance(pub_key, rsa.RSAPublicKey):
            pub_key.verify(
                signature_bytes, signed_payload, padding.PKCS1v15(), hashes.SHA256()
            )
        else:
            raise ValueError("Unsupported stored public key algorithm.")
    except InvalidSignature as exc:
        raise ValueError("Invalid passkey cryptographic signature.") from exc

    return max(new_sign_count, stored_sign_count)


# ---------------------------------------------------------------------------
# Password Hashing & Persistent Flask Secret Key
# ---------------------------------------------------------------------------

def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS
    )
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${b64url_encode(salt)}${b64url_encode(digest)}"


def password_version(stored_hash: str | None) -> str:
    """Derive a short non-reversible session version token bound to the current password hash."""
    return hashlib.sha256((stored_hash or "").encode("utf-8")).hexdigest()[:12]


def verify_password(password: str, stored_hash: str) -> bool:
    if not password or len(password) > MAX_PASSWORD_LENGTH:
        return False
    try:
        scheme, iter_str, salt_b64, digest_b64 = stored_hash.split("$", 3)
        if scheme != "pbkdf2_sha256":
            return False
        iterations = int(iter_str)
        salt = b64url_decode(salt_b64)
        expected = b64url_decode(digest_b64)
        computed = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), salt, iterations
        )
        return hmac.compare_digest(computed, expected)
    except Exception:
        return False


def get_or_create_flask_secret_key(env_path: str | None = None) -> str:
    """Return persistent `FLASK_SECRET_KEY` from environment or `.env` file."""
    existing = os.getenv("FLASK_SECRET_KEY")
    if existing:
        return existing

    resolved_env = env_path or resolve_config_paths()[0]
    if os.path.exists(resolved_env):
        with open(resolved_env, "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("FLASK_SECRET_KEY="):
                    val = line.split("=", 1)[1].strip().strip('"').strip("'")
                    if val:
                        os.environ["FLASK_SECRET_KEY"] = val
                        return val

    generated = secrets.token_urlsafe(32)
    lines = []
    if os.path.exists(resolved_env):
        with open(resolved_env, "r", encoding="utf-8") as f:
            lines = f.readlines()
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    lines.append(f"FLASK_SECRET_KEY={generated}\n")
    atomic_write_text(resolved_env, "".join(lines), mode=0o600)
    os.environ["FLASK_SECRET_KEY"] = generated
    return generated


# ---------------------------------------------------------------------------
# Sliding-Window Login Rate Limiter
# ---------------------------------------------------------------------------

class LoginRateLimiter:
    """Thread-safe in-memory per-IP sliding window rate limiter with bounded key count."""

    def __init__(self, max_failures: int = 8, window_seconds: int = 300, max_ips: int = 4096):
        self.max_failures = max_failures
        self.window_seconds = window_seconds
        self.max_ips = max_ips
        self._lock = threading.Lock()
        self._failures: dict[str, list[float]] = {}

    def _prune_unlocked(self, now: float) -> None:
        cutoff = now - self.window_seconds
        expired = [k for k, ts_list in self._failures.items() if not ts_list or ts_list[-1] <= cutoff]
        for k in expired:
            self._failures.pop(k, None)
        while len(self._failures) > self.max_ips:
            oldest_ip = next(iter(self._failures))
            self._failures.pop(oldest_ip, None)

    def is_limited(self, ip: str) -> bool:
        now = time.monotonic()
        cutoff = now - self.window_seconds
        with self._lock:
            recent = [t for t in self._failures.get(ip, []) if t > cutoff]
            if recent:
                self._failures[ip] = recent
            else:
                self._failures.pop(ip, None)
            return len(recent) >= self.max_failures

    def record_failure(self, ip: str) -> None:
        now = time.monotonic()
        cutoff = now - self.window_seconds
        with self._lock:
            recent = [t for t in self._failures.get(ip, []) if t > cutoff]
            recent.append(now)
            self._failures[ip] = recent
            if len(self._failures) > self.max_ips:
                self._prune_unlocked(now)

    def reset(self, ip: str) -> None:
        with self._lock:
            self._failures.pop(ip, None)


# ---------------------------------------------------------------------------
# Persistent User Store (`users.json`)
# ---------------------------------------------------------------------------

def resolve_users_path() -> str:
    explicit = os.getenv("USERS_PATH")
    if explicit:
        return explicit
    _, cfg_path = resolve_config_paths()
    return os.path.join(os.path.dirname(os.path.abspath(cfg_path)), "users.json")


class UserStore:
    """Manages local application users (`admin` and `user`) and their WebAuthn Passkeys."""

    def __init__(self, path: str | None = None):
        self._path = path or resolve_users_path()

    def _load(self) -> dict:
        if not os.path.exists(self._path):
            return {"users": []}
        try:
            with open(self._path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("users"), list):
                return data
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("Failed to parse users store %s (%s)", self._path, type(exc).__name__)
        return {"users": []}

    def _save(self, data: dict) -> None:
        atomic_write_text(
            self._path, json.dumps(data, indent=2, ensure_ascii=False) + "\n", mode=0o600
        )

    def has_users(self) -> bool:
        return len(self._load()["users"]) > 0

    def list_users_safe(self) -> list[dict]:
        res = []
        for u in self._load()["users"]:
            res.append(self._to_safe_user(u))
        return res

    @staticmethod
    def _to_safe_user(u: dict) -> dict:
        passkeys = [
            {
                "credential_id": pk["credential_id"],
                "label": pk.get("label", "Passkey"),
                "created_at": pk.get("created_at"),
            }
            for pk in u.get("passkeys", [])
        ]
        return {
            "id": u["id"],
            "username": u["username"],
            "role": u.get("role", "user"),
            "auth_source": u.get("auth_source", "local"),
            "created_at": u.get("created_at"),
            "passkeys": passkeys,
            "passkey_count": len(passkeys),
        }

    def get_by_id(self, user_id: str) -> dict | None:
        for u in self._load()["users"]:
            if u["id"] == user_id:
                return u
        return None

    def get_by_username(self, username: str) -> dict | None:
        needle = (username or "").strip().lower()
        for u in self._load()["users"]:
            if u["username"].lower() == needle:
                return u
        return None

    def create_user(self, username: str, password: str, role: str = "user") -> dict:
        clean_name = (username or "").strip()
        if not USERNAME_RE.match(clean_name):
            raise ValueError("err_invalid_username")
        if not password or len(password) < MIN_PASSWORD_LENGTH or len(password) > MAX_PASSWORD_LENGTH:
            raise ValueError("err_password_too_short")
        clean_role = role if role in VALID_ROLES else "user"

        with _USERS_LOCK:
            data = self._load()
            if any(u["username"].lower() == clean_name.lower() for u in data["users"]):
                raise ValueError("err_username_taken")

            # First user in an empty store is always promoted to admin
            if not data["users"]:
                clean_role = "admin"

            record = {
                "id": secrets.token_hex(12),
                "username": clean_name,
                "password_hash": hash_password(password),
                "role": clean_role,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "passkeys": [],
            }
            data["users"].append(record)
            self._save(data)
            return self._to_safe_user(record)

    def authenticate_password(self, username: str, password: str) -> dict | None:
        user = self.get_by_username(username)
        if not user or not password or len(password) > MAX_PASSWORD_LENGTH:
            # Perform dummy PBKDF2 work to mitigate username timing enumeration
            hash_password("dummy_timing_pad")
            return None
        if verify_password(password, user.get("password_hash", "")):
            return self._to_safe_user(user)
        return None

    def update_password(self, user_id: str, new_password: str) -> None:
        if not new_password or len(new_password) < MIN_PASSWORD_LENGTH or len(new_password) > MAX_PASSWORD_LENGTH:
            raise ValueError("err_password_too_short")
        with _USERS_LOCK:
            data = self._load()
            for u in data["users"]:
                if u["id"] == user_id:
                    u["password_hash"] = hash_password(new_password)
                    self._save(data)
                    return
        raise LookupError("err_user_not_found")

    def update_role(self, target_user_id: str, new_role: str) -> dict:
        if new_role not in VALID_ROLES:
            raise ValueError("err_invalid_role")
        with _USERS_LOCK:
            data = self._load()
            admins = [u for u in data["users"] if u.get("role") == "admin"]
            for u in data["users"]:
                if u["id"] == target_user_id:
                    if u.get("role") == "admin" and new_role != "admin" and len(admins) <= 1:
                        raise ValueError("err_cannot_remove_last_admin")
                    u["role"] = new_role
                    self._save(data)
                    return self._to_safe_user(u)
        raise LookupError("err_user_not_found")

    def delete_user(self, target_user_id: str, acting_user_id: str | None = None) -> None:
        if acting_user_id and target_user_id == acting_user_id:
            raise ValueError("err_cannot_delete_self")
        with _USERS_LOCK:
            data = self._load()
            target = next((u for u in data["users"] if u["id"] == target_user_id), None)
            if not target:
                raise LookupError("err_user_not_found")
            admins = [u for u in data["users"] if u.get("role") == "admin"]
            if target.get("role") == "admin" and len(admins) <= 1:
                raise ValueError("err_cannot_remove_last_admin")
            data["users"] = [u for u in data["users"] if u["id"] != target_user_id]
            self._save(data)

    # --- Passkey (WebAuthn) Persistence ---

    def add_passkey(
        self,
        user_id: str,
        credential_id: str,
        public_key_pem: str,
        alg: int,
        sign_count: int,
        label: str,
    ) -> dict:
        with _USERS_LOCK:
            data = self._load()
            # Prevent duplicate credential ID across all users
            for u in data["users"]:
                if any(pk["credential_id"] == credential_id for pk in u.get("passkeys", [])):
                    raise ValueError("err_passkey_already_registered")

            clean_label = re.sub(r"[\r\n\t]", " ", (label or "Passkey")).strip()[:60] or "Passkey"
            for u in data["users"]:
                if u["id"] == user_id:
                    u.setdefault("passkeys", []).append({
                        "credential_id": credential_id,
                        "public_key_pem": public_key_pem,
                        "alg": alg,
                        "sign_count": sign_count,
                        "label": clean_label,
                        "created_at": datetime.now(timezone.utc).isoformat(),
                    })
                    self._save(data)
                    return self._to_safe_user(u)
        raise LookupError("err_user_not_found")

    def remove_passkey(self, user_id: str, credential_id: str) -> dict:
        with _USERS_LOCK:
            data = self._load()
            for u in data["users"]:
                if u["id"] == user_id:
                    before = len(u.get("passkeys", []))
                    u["passkeys"] = [
                        pk for pk in u.get("passkeys", []) if pk["credential_id"] != credential_id
                    ]
                    if len(u["passkeys"]) == before:
                        raise LookupError("err_passkey_not_found")
                    self._save(data)
                    return self._to_safe_user(u)
        raise LookupError("err_user_not_found")

    def find_by_credential_id(self, credential_id: str) -> tuple[dict, dict] | None:
        with _USERS_LOCK:
            for u in self._load()["users"]:
                for pk in u.get("passkeys", []):
                    if pk["credential_id"] == credential_id:
                        return u, pk
        return None

    def update_passkey_sign_count(
        self, user_id: str, credential_id: str, new_sign_count: int
    ) -> None:
        with _USERS_LOCK:
            data = self._load()
            for u in data["users"]:
                if u["id"] == user_id:
                    for pk in u.get("passkeys", []):
                        if pk["credential_id"] == credential_id:
                            pk["sign_count"] = new_sign_count
                            self._save(data)
                            return

    def has_any_passkeys(self) -> bool:
        return any(bool(u.get("passkeys")) for u in self._load()["users"])

    # --- OpenID Connect (OIDC / authentik SSO) Account Mapping ---

    @staticmethod
    def _sanitize_oidc_username(raw_hint: str | None, email: str | None) -> str:
        candidates = [
            (raw_hint or "").strip(),
            ((email or "").split("@", 1)[0]).strip(),
        ]
        for cand in candidates:
            cleaned = re.sub(r"[^A-Za-z0-9_.-]", "_", cand).strip("._-")[:40]
            if len(cleaned) >= 2 and USERNAME_RE.match(cleaned):
                return cleaned
        return f"sso_{secrets.token_hex(3)}"

    def find_or_provision_oidc_user(
        self,
        sub: str,
        issuer: str,
        username_hint: str | None = None,
        email: str | None = None,
        groups: list[str] | None = None,
        admin_group_spec: str = "",
        auto_create: bool = True,
    ) -> dict:
        """Link or auto-provision an OIDC user (e.g. from authentik) with optional group-to-admin promotion."""
        clean_sub = (sub or "").strip()
        clean_iss = (issuer or "").strip()
        if not clean_sub or not clean_iss:
            raise ValueError("err_oidc_failed")

        clean_email = (email or "").strip().lower()
        admin_groups = {
            g.strip().lower() for g in (admin_group_spec or "").split(",") if g.strip()
        }
        user_groups = {str(g).strip().lower() for g in (groups or []) if str(g).strip()}
        in_admin_group = bool(admin_groups and (user_groups & admin_groups))

        with _USERS_LOCK:
            data = self._load()
            matched = None

            # 1. Exact cryptographic (issuer, sub) match
            for u in data["users"]:
                if u.get("oidc_sub") == clean_sub and u.get("oidc_issuer") == clean_iss:
                    matched = u
                    break

            def _can_auto_link(user_rec: dict) -> bool:
                if user_rec.get("oidc_sub"):
                    return False
                if user_rec.get("role") == "admin" and admin_groups and not in_admin_group:
                    return False
                return True

            # 2. Match existing unbound user by email or username (guarding admin accounts when admin_groups is set)
            if matched is None and clean_email:
                for u in data["users"]:
                    if _can_auto_link(u) and (u.get("email") or "").lower() == clean_email:
                        matched = u
                        break

            derived_name = self._sanitize_oidc_username(username_hint, clean_email)
            if matched is None:
                for u in data["users"]:
                    if _can_auto_link(u) and u["username"].lower() == derived_name.lower():
                        matched = u
                        break

            if matched is not None:
                changed = False
                if matched.get("oidc_sub") != clean_sub or matched.get("oidc_issuer") != clean_iss:
                    matched["oidc_sub"] = clean_sub
                    matched["oidc_issuer"] = clean_iss
                    changed = True
                if clean_email and matched.get("email") != clean_email:
                    matched["email"] = clean_email
                    changed = True
                if in_admin_group and matched.get("role") != "admin":
                    matched["role"] = "admin"
                    changed = True
                if changed:
                    self._save(data)
                return self._to_safe_user(matched)

            if not auto_create and len(data["users"]) > 0:
                raise PermissionError("err_oidc_user_not_allowed")

            existing_names = {u["username"].lower() for u in data["users"]}
            final_name = derived_name
            suffix = 2
            while final_name.lower() in existing_names:
                stem = derived_name[:42]
                final_name = f"{stem}_{suffix}"
                suffix += 1

            role = "admin" if (not data["users"] or in_admin_group) else "user"
            record = {
                "id": secrets.token_hex(12),
                "username": final_name,
                "password_hash": hash_password(secrets.token_urlsafe(32)),
                "role": role,
                "auth_source": "oidc",
                "oidc_issuer": clean_iss,
                "oidc_sub": clean_sub,
                "email": clean_email,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "passkeys": [],
            }
            data["users"].append(record)
            self._save(data)
            return self._to_safe_user(record)
