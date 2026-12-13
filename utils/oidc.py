"""OpenID Connect (OIDC) Discovery, PKCE (RFC 7636), and JWKS ID-Token verification.

Designed for self-hosted Identity Providers like authentik, Keycloak, Authelia, and Pocket ID,
using existing `aiohttp` + `PyJWT` + `cryptography` dependencies (zero extra packages).
"""

import hashlib
import hmac
import os
import secrets
from urllib.parse import urlencode

from aiohttp import ClientError, ClientSession, ClientTimeout
import jwt

from utils.auth import b64url_encode
from utils.logging_setup import get_logger
from utils.utils import validate_base_url

log = get_logger("oidc")

WELL_KNOWN_SUFFIX = "/.well-known/openid-configuration"
ALLOWED_OIDC_ALGS = ("RS256", "RS384", "RS512", "ES256", "ES384")


def _ssl_verify_enabled() -> bool:
    return os.getenv("CHARGEAMPS_VERIFY_SSL", "true").lower() not in ("0", "false", "no")


def build_discovery_url(issuer_url: str) -> str:
    """Validate OIDC issuer/provider URL against SSRF rules and return `.well-known/openid-configuration` URL."""
    validated = validate_base_url(issuer_url)
    if validated.endswith(WELL_KNOWN_SUFFIX):
        return validated
    return f"{validated.rstrip('/')}{WELL_KNOWN_SUFFIX}"


def generate_pkce_pair() -> tuple[str, str]:
    """Generate RFC 7636 PKCE `(code_verifier, code_challenge)` using `S256`."""
    verifier = b64url_encode(secrets.token_bytes(32))
    challenge = b64url_encode(hashlib.sha256(verifier.encode("ascii")).digest())
    return verifier, challenge


async def fetch_oidc_discovery(issuer_url: str) -> dict:
    """Fetch and validate an OIDC provider's `.well-known/openid-configuration` metadata."""
    discovery_url = build_discovery_url(issuer_url)
    ssl_flag = _ssl_verify_enabled()
    timeout = ClientTimeout(total=15)

    async with ClientSession(raise_for_status=True, timeout=timeout) as http:
        resp = await http.get(discovery_url, ssl=ssl_flag)
        doc = await resp.json()

    if not isinstance(doc, dict):
        raise ValueError("Invalid OIDC discovery document.")

    for req_key in ("issuer", "authorization_endpoint", "token_endpoint", "jwks_uri"):
        val = doc.get(req_key)
        if not val or not isinstance(val, str):
            raise ValueError(f"OIDC discovery missing required field: {req_key}")
        validate_base_url(val)

    if doc.get("userinfo_endpoint"):
        validate_base_url(str(doc["userinfo_endpoint"]))

    return doc


def build_authorization_url(
    discovery: dict,
    client_id: str,
    redirect_uri: str,
    state: str,
    nonce: str,
    code_challenge: str,
    scopes: str = "openid email profile groups",
) -> str:
    """Construct the OIDC Authorization Code + PKCE redirect URL."""
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": scopes,
        "state": state,
        "nonce": nonce,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    sep = "&" if "?" in discovery["authorization_endpoint"] else "?"
    return f"{discovery['authorization_endpoint']}{sep}{urlencode(params)}"


def _select_jwk_signing_key(jwks_payload: dict, id_token: str):
    """Select the matching asymmetric JWK verification key for `id_token`."""
    header = jwt.get_unverified_header(id_token)
    alg = header.get("alg", "")
    if alg not in ALLOWED_OIDC_ALGS:
        raise ValueError(f"Unsupported OIDC JWT signing algorithm: {alg}")

    jwk_set = jwt.PyJWKSet.from_dict(jwks_payload)
    kid = header.get("kid")
    if kid:
        for key in jwk_set.keys:
            if key.key_id == kid:
                return key
        raise ValueError("Matching JWK kid not found in provider JWKS.")

    if len(jwk_set.keys) == 1:
        return jwk_set.keys[0]
    raise ValueError("Ambiguous JWKS without kid header.")


def _extract_groups(claims: dict) -> list[str]:
    raw_groups = claims.get("groups")
    if isinstance(raw_groups, list):
        return [str(g).strip() for g in raw_groups if str(g).strip()]
    if isinstance(raw_groups, str) and raw_groups.strip():
        return [raw_groups.strip()]
    return []


async def exchange_code_and_verify(
    discovery: dict,
    client_id: str,
    client_secret: str,
    code: str,
    redirect_uri: str,
    code_verifier: str,
    expected_nonce: str,
) -> dict:
    """Exchange authorization code for tokens, cryptographically verify `id_token` against JWKS, and return claims."""
    ssl_flag = _ssl_verify_enabled()
    timeout = ClientTimeout(total=15)

    async with ClientSession(timeout=timeout) as http:
        token_resp = await http.post(
            discovery["token_endpoint"],
            ssl=ssl_flag,
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "client_id": client_id,
                "client_secret": client_secret,
                "code_verifier": code_verifier,
            },
            headers={"Accept": "application/json"},
        )
        if token_resp.status >= 400:
            raise ClientError(f"OIDC token endpoint returned HTTP {token_resp.status}")
        token_data = await token_resp.json()
        if not isinstance(token_data, dict) or not token_data.get("id_token"):
            raise ValueError("OIDC token response did not include an id_token.")

        id_token = str(token_data["id_token"])
        jwks_resp = await http.get(discovery["jwks_uri"], ssl=ssl_flag)
        if jwks_resp.status >= 400:
            raise ClientError(f"OIDC JWKS endpoint returned HTTP {jwks_resp.status}")
        jwks_data = await jwks_resp.json()
        if not isinstance(jwks_data, dict) or not isinstance(jwks_data.get("keys"), list):
            raise ValueError("Malformed OIDC JWKS payload.")

        signing_key = _select_jwk_signing_key(jwks_data, id_token)
        claims = jwt.decode(
            id_token,
            key=signing_key.key,
            algorithms=list(ALLOWED_OIDC_ALGS),
            audience=client_id,
            issuer=discovery["issuer"],
            leeway=30,
        )

        token_nonce = str(claims.get("nonce") or "")
        if not token_nonce or not hmac.compare_digest(token_nonce, expected_nonce):
            raise ValueError("OIDC nonce verification failed.")

        sub = str(claims.get("sub") or "").strip()
        if not sub:
            raise ValueError("OIDC id_token missing subject (sub) claim.")

        # Optionally enrich profile/groups from userinfo_endpoint if access_token is available
        access_token = token_data.get("access_token")
        userinfo_url = discovery.get("userinfo_endpoint")
        if access_token and userinfo_url and (
            not claims.get("preferred_username") or not claims.get("email") or "groups" not in claims
        ):
            try:
                ui_resp = await http.get(
                    userinfo_url,
                    ssl=ssl_flag,
                    headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
                )
                if ui_resp.status == 200:
                    ui_data = await ui_resp.json()
                    if isinstance(ui_data, dict) and str(ui_data.get("sub") or sub) == sub:
                        for field in ("preferred_username", "nickname", "name", "email", "groups"):
                            if field not in claims and field in ui_data:
                                claims[field] = ui_data[field]
            except Exception as exc:
                log.debug("Optional OIDC userinfo enrichment skipped (%s)", type(exc).__name__)

    username_hint = (
        claims.get("preferred_username")
        or claims.get("nickname")
        or claims.get("name")
        or ""
    )
    return {
        "sub": sub,
        "issuer": str(discovery["issuer"]),
        "username": str(username_hint).strip(),
        "email": str(claims.get("email") or "").strip().lower(),
        "groups": _extract_groups(claims),
    }
