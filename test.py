import asyncio
import base64
import configparser
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import logging
import os
import stat
import struct
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
import xml.etree.ElementTree as ET
import zipfile

from aiohttp import ClientConnectionError, ClientError, ClientResponseError, RequestInfo
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
import jwt
from yarl import URL

import app as flask_app
from chargeampscfgparser import ChargeAmpsCfgParser, DEFAULT_BASE_URL
from chargeampsclient import API_BASE_URL, Client, Session, UNUSED_RFID_SLOT, User
from exportwriters import CsvResult, PdfResult
from chargeampsdata import (
    ChargeAmpsUser,
    ChargePoint,
    ChargePointAuth,
    ChargePointConnector,
    ChargePointConnectorSettings,
    ChargePointConnectorStatus,
    ChargePointIds,
    ChargePointMeasurement,
    ChargePointPartner,
    ChargePointRegistrationInfo,
    ChargePointSchedule,
    ChargePointScheduleOverrideStatus,
    ChargePointSettings,
    ChargePointStatus,
    ChargingSession,
    Organisation,
    RFIDTag,
    RfidTagCreate,
    StartAuth,
    UserCreate,
    UserStatus,
)
from utils.auth import (
    LoginRateLimiter,
    UserStore,
    b64url_decode,
    b64url_encode,
    cbor_decode_item,
    get_or_create_flask_secret_key,
    hash_password,
    verify_password,
    verify_webauthn_assertion,
    verify_webauthn_registration,
)
from utils.cfg_file_generator import prompt_cfg_interactive
from utils.i18n import (
    SUPPORTED_LANGUAGES,
    TRANSLATIONS,
    normalize_language,
    translate,
    translate_connector_status,
)
from utils.logging_setup import (
    RedactingFilter,
    get_logger,
    redact,
    resolve_level,
    setup_logging,
)
from utils.oidc import (
    build_authorization_url,
    build_discovery_url,
    exchange_code_and_verify,
    fetch_oidc_discovery,
    generate_pkce_pair,
)
from utils.mqtt_ha import (
    BRIGHTNESS_TO_DIMMER,
    ChargeAmpsMqttBridge,
    DIMMER_TO_BRIGHTNESS,
    build_discovery_messages,
    build_rfid_month_payloads,
    build_state_payloads,
    test_mqtt_connection,
)
from utils.power_telemetry import (
    MAX_STORED_SESSIONS,
    PowerTelemetryStore,
    STALE_ACTIVE_SESSION_SECONDS,
    _BackgroundTelemetryPoller,
    _downsample_points,
    extract_connector_power_metrics,
    poll_telemetry_once,
    resolve_telemetry_path,
    start_background_telemetry_poller,
)
from utils.utils import (
    MAX_EXPORT_FILENAME_LEN,
    atomic_write_text,
    build_export_filename,
    datetime_decoder,
    datetime_encoder,
    decrypt,
    decrypt_or_plain,
    encrypt,
    generate_key,
    get_app_timezone,
    get_or_create_encryption_key,
    parse_price_value,
    resolve_config_paths,
    resolve_price_for_date,
    sanitize_filename_token,
    to_local_naive,
    validate_base_url,
)
from xlsxresultwriter import XlsxResult, _sanitize_spreadsheet_text, format_rfid_with_alias


def _make_jwt(exp_offset: int = 3600) -> str:
    return jwt.encode({"exp": int(time.time()) + exp_offset}, "secret", algorithm="HS256")


def _sample_session_dict(session_id: int = 1, rfid: str = "AABBCCDD", kwh: float = 12.5) -> dict:
    return {
        "id": session_id,
        "chargePointId": "CP-1",
        "connectorId": 1,
        "userId": "U-1",
        "rfid": rfid,
        "rfidDec": "123",
        "rfidDecReverse": "321",
        "organisationId": None,
        "sessionType": "RFID",
        "totalConsumptionKwh": kwh,
        "externalTransactionId": None,
        "externalId": None,
        "startTime": "2025-06-10T08:00:00Z",
        "endTime": "2025-06-10T10:30:00Z",
    }


def _make_http_error(status: int, message: str = "Error") -> ClientResponseError:
    req_info = RequestInfo(
        url=URL("https://eapi.charge.space/api/v5/auth/login"),
        method="POST",
        headers={},
        real_url=URL("https://eapi.charge.space/api/v5/auth/login"),
    )
    return ClientResponseError(req_info, (), status=status, message=message)


class TestI18nCatalog(unittest.TestCase):

    def test_catalog_completeness_across_all_languages(self):
        base_keys = set(TRANSLATIONS["de"].keys())
        for lang in SUPPORTED_LANGUAGES:
            self.assertIn(lang, TRANSLATIONS)
            missing = base_keys - set(TRANSLATIONS[lang].keys())
            self.assertEqual(
                missing, set(), f"Language '{lang}' is missing keys: {missing}"
            )

    def test_normalize_and_translate_with_fallbacks(self):
        self.assertEqual(normalize_language(None), "de")
        self.assertEqual(normalize_language("en-US"), "en")
        self.assertEqual(normalize_language("SV_SE"), "sv")
        self.assertEqual(normalize_language("fr-FR"), "de")

        self.assertEqual(
            translate("status_ready", "en", email="a@b.com"),
            "API ready (a@b.com)",
        )
        self.assertEqual(
            translate("status_ready", "sv", email="a@b.se"),
            "API redo (a@b.se)",
        )
        # Missing format placeholder falls back safely without crashing
        self.assertIn("{email}", translate("status_ready", "en", wrong_kw="x"))
        self.assertEqual(translate("unknown_custom_key", "en"), "unknown_custom_key")


class TestUtilsSecurityAndHelpers(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_datetime_encoder_and_decoder(self):
        self.assertIsNone(datetime_encoder(None))
        self.assertIsNone(datetime_decoder(None))
        dt = datetime(2025, 5, 1, 12, 30, tzinfo=timezone.utc)
        encoded = datetime_encoder(dt)
        self.assertEqual(datetime_decoder(encoded), dt)

    def test_atomic_write_permissions_and_error_cleanup(self):
        target = os.path.join(self.tmpdir.name, "sub", "secret.ini")
        atomic_write_text(target, "hello=world\n", mode=0o600)
        self.assertTrue(os.path.exists(target))
        with open(target, encoding="utf-8") as f:
            self.assertEqual(f.read(), "hello=world\n")
        if os.name == "posix":
            file_mode = stat.S_IMODE(os.stat(target).st_mode)
            self.assertEqual(file_mode, 0o600)

        with patch("os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                atomic_write_text(target, "broken", mode=0o600)

    def test_encryption_and_decrypt_or_plain(self):
        key = generate_key()
        cipher = encrypt("s3cr3t%val", key)
        self.assertEqual(decrypt(cipher, key), "s3cr3t%val")
        self.assertEqual(decrypt_or_plain(cipher, key), "s3cr3t%val")
        self.assertEqual(decrypt_or_plain(None, key), "")
        self.assertEqual(decrypt_or_plain("   ", key), "")
        self.assertEqual(decrypt_or_plain("None", key), "")
        self.assertEqual(decrypt_or_plain("plaintext_legacy_key", key), "plaintext_legacy_key")

    def test_parse_price_value_edge_cases(self):
        self.assertIsNone(parse_price_value(None))
        self.assertIsNone(parse_price_value(""))
        self.assertIsNone(parse_price_value("None"))
        self.assertAlmostEqual(parse_price_value("27,43"), 27.43)
        self.assertAlmostEqual(parse_price_value("27.43"), 27.43)
        self.assertAlmostEqual(parse_price_value(0), 0.0)

        for invalid in (True, False, "nan", "inf", "-inf", float("nan"), float("inf"), 200_000, "abc"):
            with self.assertRaises(ValueError, msg=f"Expected ValueError for {invalid!r}"):
                parse_price_value(invalid)

    def test_validate_base_url_ssrf_and_scheme_protection(self):
        self.assertEqual(
            validate_base_url("https://eapi.charge.space/"),
            "https://eapi.charge.space",
        )
        self.assertEqual(
            validate_base_url("https://api.example.com/v1/"),
            "https://api.example.com/v1",
        )
        # Reject insecure HTTP, loopback, private IPs, cloud metadata, credentials, queries
        rejected_urls = [
            "",
            None,
            "http://eapi.charge.space",
            "ftp://eapi.charge.space",
            "https://",
            "https://user:pass@eapi.charge.space",
            "https://eapi.charge.space?foo=1",
            "https://eapi.charge.space#frag",
            "https://localhost:5000",
            "https://127.0.0.1:8080",
            "https://169.254.169.254/latest/meta-data",
            "https://192.168.1.10",
            "https://10.0.0.5",
            "https://[::1]",
        ]
        for bad in rejected_urls:
            with self.assertRaises(ValueError, msg=f"Should reject {bad!r}"):
                validate_base_url(bad)

        # Explicit test overrides work when requested
        self.assertEqual(
            validate_base_url("http://localhost:8000/", allow_http=True, allow_private_hosts=True),
            "http://localhost:8000",
        )

    def test_sanitize_filename_token(self):
        self.assertEqual(sanitize_filename_token(None, "all"), "all")
        self.assertEqual(sanitize_filename_token("../../../etc/passwd", "all"), "etcpasswd")
        self.assertEqual(sanitize_filename_token("9C8B-E8DF_01", "all"), "9C8B-E8DF_01")
        self.assertEqual(sanitize_filename_token("$$$", "fallback"), "fallback")

        # Export filename builder strictly enforces <= 40 characters while keeping dates & extension
        d1 = datetime(2025, 6, 1)
        d2 = datetime(2025, 6, 30)
        fn_de = build_export_filename("laden", d1, d2, "pdf", "9C8BE8DF")
        self.assertEqual(fn_de, "laden_9C8BE8DF_20250601-20250630.pdf")
        self.assertLessEqual(len(fn_de), MAX_EXPORT_FILENAME_LEN)

        fn_long = build_export_filename(
            "very_long_export_prefix_name", d1, d2, ".xlsx", "04AABBCCDDEEFF11223344"
        )
        self.assertLessEqual(len(fn_long), MAX_EXPORT_FILENAME_LEN)
        self.assertTrue(fn_long.endswith("_20250601-20250630.xlsx"))

        fn_no_rfid = build_export_filename("charging", d1, d2, "csv", None)
        self.assertEqual(fn_no_rfid, "charging_20250601-20250630.csv")
        self.assertLessEqual(len(fn_no_rfid), MAX_EXPORT_FILENAME_LEN)

        fn_tiny = build_export_filename("laden", d1, d2, "pdf", "TAG", max_len=16)
        self.assertLessEqual(len(fn_tiny), 16)
        self.assertTrue(fn_tiny.endswith(".pdf"))

    def test_resolve_config_paths_and_key_lifecycle(self):
        env_file = os.path.join(self.tmpdir.name, "existing.env")
        with open(env_file, "w", encoding="utf-8") as f:
            f.write("OTHER_VAR=1")  # no trailing newline

        with patch.dict(os.environ, {"ENV_PATH": env_file}, clear=False):
            os.environ.pop("EMAIL_ENCRYPTION_KEY", None)
            os.environ.pop("CFG_PATH", None)
            ep, cp = resolve_config_paths()
            self.assertEqual(ep, env_file)
            self.assertEqual(cp, os.path.join(self.tmpdir.name, "cfg.ini"))

            created_key = get_or_create_encryption_key(env_file)
            self.assertIsInstance(created_key, bytes)

            # Reading back from file when env var is cleared returns exact same key
            os.environ.pop("EMAIL_ENCRYPTION_KEY", None)
            with patch("utils.utils.load_dotenv"):
                reloaded_key = get_or_create_encryption_key(env_file)
            self.assertEqual(created_key, reloaded_key)


class TestCfgFileGenerator(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmpdir.cleanup()

    @patch("builtins.input")
    @patch("getpass.getpass")
    def test_prompt_cfg_interactive_with_retries(self, mock_getpass, mock_input):
        cfg_out = os.path.join(self.tmpdir.name, "generated_cfg.ini")
        env_out = os.path.join(self.tmpdir.name, ".env")
        mock_input.side_effect = [
            "test@example.com",
            "http://insecure.invalid",       # rejected -> retry
            "https://eapi.charge.space",     # valid HTTPS
            "not_a_number",                  # rejected -> retry
            "27,43",                         # valid price
            cfg_out,
        ]
        mock_getpass.side_effect = ["super%secret", "apikey_12345678"]

        with patch.dict(os.environ, {"ENV_PATH": env_out}, clear=False):
            os.environ.pop("EMAIL_ENCRYPTION_KEY", None)
            prompt_cfg_interactive()
            key = get_or_create_encryption_key(env_out)

        parser = ChargeAmpsCfgParser(cfg_out)
        conn = parser.get_connection_config(key)
        self.assertEqual(conn["email"], "test@example.com")
        self.assertEqual(conn["password"], "super%secret")
        self.assertEqual(conn["api_key"], "apikey_12345678")
        self.assertEqual(conn["base_url"], DEFAULT_BASE_URL)
        self.assertAlmostEqual(parser.get_price_kwh(), 27.43)


class TestDecoupledConfiguration(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.cfg_path = os.path.join(self.tmpdir.name, "cfg.ini")
        self.key = generate_key()

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_corrupted_cfg_recovers_gracefully(self):
        with open(self.cfg_path, "w", encoding="utf-8") as f:
            f.write("::: not a valid ini file :::\n[BROKEN")
        cfg = ChargeAmpsCfgParser(self.cfg_path)
        self.assertEqual(cfg.cfg_path, self.cfg_path)
        self.assertIsNone(cfg.get_price_kwh())
        self.assertIsNone(cfg.get_language())
        self.assertFalse(cfg.get_connection_config(self.key)["is_configured"])

    def test_percent_characters_and_short_api_key_masking(self):
        cfg = ChargeAmpsCfgParser(self.cfg_path)
        conn = cfg.save_connection_config(
            email="u@e.com",
            password="100%safe%(pw)s",
            api_key="short",
            base_url="https://eapi.charge.space",
            key=self.key,
        )
        self.assertEqual(conn["masked_api_key"], "••••••••")
        reloaded = ChargeAmpsCfgParser(self.cfg_path).get_connection_config(self.key)
        self.assertEqual(reloaded["password"], "100%safe%(pw)s")

    def test_price_language_and_connection_are_independent(self):
        cfg = ChargeAmpsCfgParser(self.cfg_path)
        cfg.save_price_kwh("28,95")
        cfg.save_language("sv")

        cfg.save_connection_config(
            email="user@example.com",
            password="secret-password",
            api_key="my-api-token-9999",
            base_url="https://eapi.charge.space",
            key=self.key,
        )

        reloaded = ChargeAmpsCfgParser(self.cfg_path)
        self.assertAlmostEqual(reloaded.get_price_kwh(), 28.95)
        self.assertEqual(reloaded.get_language(), "sv")
        conn = reloaded.get_connection_config(self.key)
        self.assertTrue(conn["is_configured"])
        self.assertEqual(conn["masked_api_key"], "my••••••••9999")

        # Partial update keeps password & api_key while updating email
        reloaded.save_connection_config(
            email="new@example.com", password="", api_key="", key=self.key
        )
        after = ChargeAmpsCfgParser(self.cfg_path)
        self.assertEqual(after.get_connection_config(self.key)["email"], "new@example.com")
        self.assertEqual(after.get_connection_config(self.key)["password"], "secret-password")
        self.assertAlmostEqual(after.get_price_kwh(), 28.95)
        self.assertEqual(after.get_language(), "sv")

        with self.assertRaises(ValueError):
            after.save_price_kwh(-5)

        # RFID aliases lifecycle (set, update, delete, invalid)
        aliases = after.save_rfid_alias("9c8be8df", "Company Car")
        self.assertEqual(aliases, {"9C8BE8DF": "Company Car"})
        aliases_cleared = after.save_rfid_alias("9C8BE8DF", "")
        self.assertEqual(aliases_cleared, {})
        with self.assertRaises(ValueError):
            after.save_rfid_alias("bad tag!", "Car")


class TestChargeAmpsClientAndSession(unittest.IsolatedAsyncioTestCase):

    def test_user_model_methods(self):
        u = User("a@b.com", "pw", "key")
        with patch("sys.stdout", new_callable=io.StringIO) as out:
            u.print_user_info()
            self.assertIn("userstatus: Undef", out.getvalue())

        self.assertFalse(u.update_user_info(None))
        self.assertTrue(
            u.update_user_info({
                "id": "u1",
                "firstName": "Ada",
                "lastName": "Lovelace",
                "mobile": "123",
                "rfidTags": [{"rfid": "TAG1"}],
                "userStatus": "Valid",
            })
        )
        self.assertEqual(u._userStatus, UserStatus.Valid)
        with patch("sys.stdout", new_callable=io.StringIO) as out2:
            u.print_user_info()
            self.assertIn("Ada", out2.getvalue())

    def test_ssl_verification_enabled_by_default_and_configurable(self):
        u = User("a@b.com", "pw", "key")
        s_default = Session(API_BASE_URL, u)
        self.assertTrue(s_default._ssl)

        with patch.dict(os.environ, {"CHARGEAMPS_VERIFY_SSL": "false"}):
            s_disabled = Session(API_BASE_URL, u)
            self.assertFalse(s_disabled._ssl)

    async def test_token_login_refresh_and_failure_flows(self):
        u = User("a@b.com", "pw", "key")
        session = Session(API_BASE_URL, u)

        mock_csession = MagicMock()
        mock_csession.closed = False
        mock_csession.close = AsyncMock()
        session._csession = mock_csession

        # 1. Initial login succeeds
        valid_token = _make_jwt(3600)
        login_resp = MagicMock()
        login_resp.json = AsyncMock(
            return_value={
                "token": valid_token,
                "refreshToken": "ref-1",
                "user": {"id": "u1", "firstName": "A", "lastName": "B", "userStatus": "Valid"},
            }
        )
        mock_csession.post = AsyncMock(return_value=login_resp)

        await session._get_token()
        self.assertEqual(session._token, valid_token)
        self.assertEqual(session.get_user_info()["id"], "u1")

        # 2. Cached valid token returns immediately without HTTP call
        mock_csession.post.reset_mock()
        await session._get_token()
        mock_csession.post.assert_not_called()

        # 3. Expired token -> refresh fails -> falls back to fresh login
        session._token_expire = time.time() - 10
        new_token = _make_jwt(3600)
        relogin_resp = MagicMock()
        relogin_resp.json = AsyncMock(
            return_value={"token": new_token, "refreshToken": "ref-2", "user": {"id": "u1"}}
        )
        mock_csession.post = AsyncMock(
            side_effect=[ClientConnectionError("refresh failed"), relogin_resp]
        )
        await session._get_token()
        self.assertEqual(session._token, new_token)
        self.assertEqual(mock_csession.post.call_count, 2)

        # 4. Expired token + login failure raises ClientError and resets state
        session._token_expire = time.time() - 10
        session._refreshToken = None
        mock_csession.post = AsyncMock(side_effect=_make_http_error(401, "Unauthorized"))
        with self.assertRaises(ClientResponseError):
            await session._get_token()
        self.assertIsNone(session._token)

        # 5. Malformed upstream token JSON or corrupted JWT raises clean ClientError
        bad_json_resp = MagicMock()
        bad_json_resp.json = AsyncMock(return_value={"unexpected": "payload"})
        mock_csession.post = AsyncMock(return_value=bad_json_resp)
        with self.assertRaises(ClientError):
            await session._get_token()

        bad_jwt_resp = MagicMock()
        bad_jwt_resp.json = AsyncMock(return_value={"token": "not.a.valid_jwt", "refreshToken": "r"})
        mock_csession.post = AsyncMock(return_value=bad_jwt_resp)
        with self.assertRaises(ClientError):
            await session._get_token()

        await session.shutdown()
        mock_csession.close.assert_awaited_once()

    async def test_client_all_api_methods(self):
        client = Client("a@b.com", "pw", "key", API_BASE_URL)
        client._session._token = _make_jwt(3600)
        client._session._token_expire = time.time() + 3600
        client._user._rfidTags = [{"rfid": "USER_TAG"}, {"rfid": UNUSED_RFID_SLOT}]

        mock_http = MagicMock()
        mock_http.closed = False
        mock_http.close = AsyncMock()
        client._session._csession = mock_http

        def _json_resp(payload):
            r = MagicMock()
            r.json = AsyncMock(return_value=payload)
            return r

        # Test GET endpoints
        mock_http.get = AsyncMock(
            return_value=_json_resp([
                {
                    "id": "CP-1",
                    "name": "Home",
                    "password": "p",
                    "type": "Aura",
                    "isLoadbalanced": False,
                    "firmwareVersion": "1.0",
                    "hardwareVersion": "2.0",
                    "connectors": [{"chargePointId": "CP-1", "connectorId": 1, "type": "Type2"}],
                }
            ])
        )
        cps = await client.get_chargepoints()
        self.assertEqual(len(cps), 1)

        mock_http.get = AsyncMock(
            return_value=_json_resp({"id": "CP-1", "status": "Online", "connectorStatuses": []})
        )
        status = await client.get_chargepoint_status("CP-1")
        self.assertEqual(status.status, "Online")

        dt_start = datetime(2025, 6, 1, tzinfo=timezone.utc)
        dt_end = datetime(2025, 6, 30, tzinfo=timezone.utc)
        mock_http.get = AsyncMock(
            return_value=_json_resp([
                _sample_session_dict(1, "TAG_A", 10.0),
                _sample_session_dict(2, UNUSED_RFID_SLOT, 5.0),
            ])
        )
        conn_sessions = await client.get_connector_chargingsessions("CP-1", 1, dt_start, dt_end)
        self.assertEqual(len(conn_sessions), 2)

        rfid_sessions = await client.get_rfid_chargingsessions("CP-1", 1, "TAG_A", dt_start, dt_end)
        self.assertEqual(len(rfid_sessions), 1)

        tags = await client.get_registered_rfid_tags("CP-1")
        self.assertEqual(tags, ["USER_TAG", "TAG_A"])

        # Specific session returning a single dict
        mock_http.get = AsyncMock(return_value=_json_resp(_sample_session_dict(99, "TAG_Z", 7.5)))
        spec = await client.get_specific_chargingsession("CP-1", 99, dt_start, dt_end)
        self.assertEqual(len(spec), 1)
        self.assertEqual(spec[0].id, 99)

        # Settings, Partner, Override, Schedules, User
        mock_http.get = AsyncMock(
            return_value=_json_resp({
                "chargePointId": "CP-1",
                "connectorId": 1,
                "mode": "On",
                "rfidLock": True,
                "cableLock": False,
                "maxCurrent": 16.0,
            })
        )
        c_settings = await client.get_chargepoint_connector_settings("CP-1", 1)
        self.assertEqual(c_settings.max_current, 16.0)

        mock_http.get = AsyncMock(
            return_value=_json_resp({"id": "CP-1", "dimmer": "High", "downLight": True})
        )
        cp_settings = await client.get_chargepoint_settings("CP-1")
        self.assertTrue(cp_settings.down_light)

        mock_http.get = AsyncMock(
            return_value=_json_resp({
                "id": 1,
                "name": "Partner",
                "description": "Desc",
                "email": "p@e.com",
                "phone": "123",
            })
        )
        partner = await client.get_chargepoint_partner("CP-1")
        self.assertEqual(partner.name, "Partner")

        mock_http.get = AsyncMock(
            return_value=_json_resp({"connectorId": 1, "isOverriden": False})
        )
        ov = await client.get_chargepoint_override_status("CP-1")
        self.assertFalse(ov.is_overriden)

        sched_dict = {
            "id": 7,
            "chargePointId": "CP-1",
            "name": "Night",
            "active": True,
            "startHours": 22,
            "startMinutes": 0,
            "endHours": 6,
            "endMinutes": 0,
            "timeZone": "Europe/Berlin",
            "monday": True,
            "tuesday": True,
            "wednesday": True,
            "thursday": True,
            "friday": True,
            "saturday": True,
            "sunday": True,
            "connectorIdList": "1",
        }
        mock_http.get = AsyncMock(return_value=_json_resp([sched_dict]))
        scheds = await client.get_chargepoint_schedules("CP-1")
        self.assertEqual(len(scheds), 1)

        mock_http.get = AsyncMock(return_value=_json_resp(sched_dict))
        single_sched = await client.get_chargepoint_schedule("CP-1", 7)
        self.assertEqual(single_sched.name, "Night")

        mock_http.get = AsyncMock(
            return_value=_json_resp({
                "id": "U-1",
                "firstName": "Max",
                "lastName": "Mustermann",
                "email": "m@e.com",
                "mobile": "000",
                "rfidTags": [
                    {"active": True, "rfid": "ABCD", "rfidDec": "1", "rfidDecReverse": "1"}
                ],
                "userStatus": "Valid",
            })
        )
        usr = await client.get_user("U-1")
        self.assertIsInstance(usr, ChargeAmpsUser)
        self.assertEqual(usr.rfidTags[0], RFIDTag(True, "ABCD", "1", "1"))

        # Test PUT / POST / DELETE mutations on Session and verify explicit response.release() (Fix #2)
        put_resp = _json_resp({})
        put_resp.release = MagicMock()
        post_resp = _json_resp({})
        post_resp.release = MagicMock()
        del_resp = _json_resp({})
        del_resp.release = MagicMock()
        get_resp = _json_resp({"id": "CP-1", "dimmer": "High", "downLight": True})
        get_resp.release = MagicMock()
        mock_http.get = AsyncMock(return_value=get_resp)
        mock_http.put = AsyncMock(return_value=put_resp)
        mock_http.post = AsyncMock(return_value=post_resp)
        mock_http.delete = AsyncMock(return_value=del_resp)

        s = client._session
        await s.get_chargepoint_settings("CP-1")
        get_resp.release.assert_called_once()
        await s.set_chargepoint_settings(cp_settings)
        await s.set_chargepoint_connector_settings(c_settings)
        await s.set_chargepoint_schedule_override("CP-1", 1)
        await s.remote_start("CP-1", 1, StartAuth(8, "Hex", "ABCD", "tx1"))
        await s.remote_stop("CP-1", 1)
        await s.reboot("CP-1")
        reg_info = ChargePointRegistrationInfo("CP-1", "pin", "Home")
        auth_obj = ChargePointAuth("CP-1", "pin")
        await s.register("CP-1", reg_info)
        await s.unregister("CP-1", auth_obj)
        unreg_payload = mock_http.put.call_args.kwargs["json"]
        self.assertEqual(unreg_payload, {"chargePointId": "CP-1", "password": "pin"})
        self.assertNotIn("chargePointName", unreg_payload)
        await s.update_schedule("CP-1", single_sched)
        cb_ids = ChargePointIds(["CP-1"])
        self.assertEqual(cb_ids.to_dict(), {"chargePointIds": ["CP-1"]})
        await s.disable(cb_ids)
        await s.enable(cb_ids)
        await s.create_schedule("CP-1", single_sched)
        await s.delete_schedule("CP-1", 7)
        self.assertEqual(put_resp.release.call_count, 11)
        post_resp.release.assert_called_once()
        del_resp.release.assert_called_once()

        # Test async context manager (`async with Client(...)`)
        with patch.object(Session, "init_session", new=AsyncMock()), patch.object(
            Session, "shutdown", new=AsyncMock()
        ):
            async with Client("a@b.com", "pw", "key", API_BASE_URL) as ctx_client:
                self.assertIsNotNone(ctx_client)

    async def test_swagger_v5_schema_fixes_and_client_wrappers(self):
        # UserStatus enum matches Swagger EAPI v5 (New, Valid, Locked, Undef)
        self.assertEqual(
            set(UserStatus.__members__.keys()),
            {"New", "Valid", "Locked", "Undef"},
        )
        u = User("a@b.com", "pw", "key")
        u.update_user_info({"id": "u1", "userStatus": "New"})
        self.assertEqual(u._userStatus, UserStatus.New)
        u.update_user_info({"id": "u1", "userStatus": "Locked"})
        self.assertEqual(u._userStatus, UserStatus.Locked)

        # Token refresh uses exact lowercase Swagger path `/api/v5/auth/refreshtoken`
        session = Session(API_BASE_URL, u)
        mock_http = MagicMock()
        mock_http.closed = False
        mock_http.close = AsyncMock()
        session._csession = mock_http
        session._token = _make_jwt(-10)
        session._token_expire = time.time() - 10
        session._refreshToken = "ref-xyz"
        refresh_resp = MagicMock()
        refresh_resp.json = AsyncMock(return_value={"token": _make_jwt(3600), "refreshToken": "ref-2"})
        refresh_resp.release = MagicMock()
        mock_http.post = AsyncMock(return_value=refresh_resp)
        await session._get_token()
        called_url = mock_http.post.call_args.args[0]
        self.assertTrue(called_url.endswith("/api/v5/auth/refreshtoken"), called_url)
        refresh_resp.release.assert_called_once()

        # Client wrapper tests: get_chargepoint(expand='settings'), query params, and pass-throughs
        client = Client("a@b.com", "pw", "key", API_BASE_URL)
        client._session._token = _make_jwt(3600)
        client._session._token_expire = time.time() + 3600
        client._session._csession = mock_http

        def _json_resp(payload):
            r = MagicMock()
            r.json = AsyncMock(return_value=payload)
            r.release = MagicMock()
            return r

        mock_http.get = AsyncMock(
            return_value=_json_resp({
                "id": "CP-1",
                "name": "Zuhause",
                "password": "p",
                "type": "Halo",
                "isLoadbalanced": False,
                "firmwareVersion": "1.2",
                "hardwareVersion": "3.0",
                "ownerReadOnly": False,
                "ocppVersion": "1.6",
                "settings": {
                    "id": "CP-1",
                    "dimmer": "Medium",
                    "downLight": True,
                    "maxCurrent": 16.0,
                },
                "connectors": [
                    {
                        "chargePointId": "CP-1",
                        "connectorId": 1,
                        "type": "Charger",
                        "connectorUserId": "USR-42",
                        "settings": {
                            "chargePointId": "CP-1",
                            "connectorId": 1,
                            "mode": "On",
                            "rfidLock": True,
                            "cableLock": False,
                            "maxCurrent": 16.0,
                        },
                    }
                ],
            })
        )
        expanded = await client.get_chargepoint("CP-1", expand="settings")
        self.assertEqual(mock_http.get.call_args.kwargs["params"], {"expand": "settings"})
        self.assertIsInstance(expanded.settings, ChargePointSettings)
        self.assertEqual(expanded.settings.dimmer, "Medium")
        self.assertEqual(expanded.connectors[0].connector_user_id, "USR-42")
        self.assertIsInstance(expanded.connectors[0].settings, ChargePointConnectorSettings)
        self.assertTrue(expanded.connectors[0].settings.rfid_lock)

        # Query parameters: maxCount & rfidDecimalFormatLength
        dt_start = datetime(2025, 6, 1, tzinfo=timezone.utc)
        dt_end = datetime(2025, 6, 30, tzinfo=timezone.utc)
        mock_http.get = AsyncMock(return_value=_json_resp([_sample_session_dict(1, "TAG_A", 10.0)]))
        await client.get_chargingsessions("CP-1", dt_start, dt_end, max_count=5, rfid_decimal_format_length=10)
        self.assertEqual(mock_http.get.call_args.kwargs["params"]["maxCount"], 5)
        self.assertEqual(mock_http.get.call_args.kwargs["params"]["rfidDecimalFormatLength"], 10)

        await client.get_connector_chargingsessions("CP-1", 1, dt_start, dt_end, max_count=3, rfid_decimal_format_length=8)
        self.assertEqual(mock_http.get.call_args.kwargs["params"]["maxCount"], 3)
        self.assertEqual(mock_http.get.call_args.kwargs["params"]["rfidDecimalFormatLength"], 8)

        filtered = await client.get_rfid_chargingsessions("CP-1", 1, "TAG_A", dt_start, dt_end, max_count=2, rfid_decimal_format_length=8)
        self.assertEqual(len(filtered), 1)
        self.assertEqual(mock_http.get.call_args.kwargs["params"]["maxCount"], 2)

        # get_specific_chargingsession sends ONLY rfidDecimalFormatLength (no startTime/endTime)
        mock_http.get = AsyncMock(return_value=_json_resp(_sample_session_dict(99, "TAG_Z", 7.5)))
        await client.get_specific_chargingsession("CP-1", 99, dt_start, dt_end, rfid_decimal_format_length=10)
        spec_params = mock_http.get.call_args.kwargs["params"]
        self.assertEqual(spec_params, {"rfidDecimalFormatLength": 10})
        self.assertNotIn("startTime", spec_params)
        self.assertNotIn("endTime", spec_params)

        # Client pass-through wrappers + unregister strips chargePointName even from ChargePointRegistrationInfo
        put_resp = _json_resp({})
        post_resp = _json_resp({})
        del_resp = _json_resp({})
        mock_http.put = AsyncMock(return_value=put_resp)
        mock_http.post = AsyncMock(return_value=post_resp)
        mock_http.delete = AsyncMock(return_value=del_resp)

        sched = ChargePointSchedule(
            id=7,
            chargePointId="CP-1",
            name="Night",
            active=True,
            startHours=22,
            startMinutes=0,
            endHours=6,
            endMinutes=0,
            timeZone="Europe/Berlin",
            monday=True,
            tuesday=True,
            wednesday=True,
            thursday=True,
            friday=True,
            saturday=True,
            sunday=True,
            connectorIdList="1",
        )
        await client.update_schedule("CP-1", sched)
        await client.create_schedule("CP-1", sched)
        await client.delete_schedule("CP-1", 7)
        reg = ChargePointRegistrationInfo("CP-1", "pin", "Home")
        await client.register("CP-1", reg)
        self.assertEqual(mock_http.put.call_args.kwargs["json"]["chargePointName"], "Home")
        await client.unregister("CP-1", reg)
        self.assertEqual(mock_http.put.call_args.kwargs["json"], {"chargePointId": "CP-1", "password": "pin"})
        await client.enable_callbacks(ChargePointIds(["CP-1"]))
        self.assertEqual(mock_http.put.call_args.kwargs["json"], {"chargePointIds": ["CP-1"]})
        await client.disable_callbacks(ChargePointIds(["CP-1"]))
        self.assertEqual(mock_http.put.call_args.kwargs["json"], {"chargePointIds": ["CP-1"]})
        self.assertEqual(put_resp.release.call_count, 5)
        post_resp.release.assert_called_once()
        del_resp.release.assert_called_once()

    async def test_enterprise_and_auth_register_endpoints(self):
        client = Client("fleet@example.com", "pw", "api-key-fleet", API_BASE_URL)
        client._session._token = _make_jwt(3600)
        client._session._token_expire = time.time() + 3600

        def _json_resp(payload):
            r = MagicMock()
            r.json = AsyncMock(return_value=payload)
            r.release = MagicMock()
            return r

        # 1. register_user WITHOUT prior init_session (temporary ClientSession path)
        user_payload = UserCreate(
            first_name="Ada",
            last_name="Lovelace",
            email="ada@example.com",
            password="SecretPassword1!",
            mobile="+491234",
            rfid_tags=[RfidTagCreate(rfid_length=4, rfid_format="Hex", rfid="DEADBEEF")],
        )
        self.assertEqual(
            user_payload.to_post_dict(),
            {
                "firstName": "Ada",
                "lastName": "Lovelace",
                "email": "ada@example.com",
                "password": "SecretPassword1!",
                "mobile": "+491234",
                "rfidTags": [{"rfidLength": 4, "rfidFormat": "Hex", "rfid": "DEADBEEF"}],
            },
        )
        tmp_resp = _json_resp({})
        tmp_sess = MagicMock()
        tmp_sess.post = AsyncMock(return_value=tmp_resp)
        tmp_sess.__aenter__ = AsyncMock(return_value=tmp_sess)
        tmp_sess.__aexit__ = AsyncMock(return_value=None)
        with patch("chargeampsclient.ClientSession", return_value=tmp_sess):
            await client.register_user(user_payload)
        self.assertTrue(tmp_sess.post.call_args.args[0].endswith("/api/v5/auth/register"))
        self.assertEqual(tmp_sess.post.call_args.kwargs["headers"], {"apiKey": "api-key-fleet"})
        tmp_resp.release.assert_called_once()

        # Attach active mocked session for all remaining calls (including register_user active path)
        mock_http = MagicMock()
        mock_http.closed = False
        mock_http.close = AsyncMock()
        client._session._csession = mock_http

        active_reg_resp = _json_resp({})
        mock_http.post = AsyncMock(return_value=active_reg_resp)
        await client.register_user(UserCreate(first_name="Bob", last_name="Builder", email="bob@example.com"))
        self.assertEqual(mock_http.post.call_args.kwargs["json"], {"firstName": "Bob", "lastName": "Builder", "email": "bob@example.com"})
        active_reg_resp.release.assert_called_once()

        # 2. Partner RFID endpoints (4)
        rfid_dict = {"active": True, "rfid": "AABBCCDD", "rfidDec": "123", "rfidDecReverse": "321"}
        rfid_create = RfidTagCreate(rfid_length=4, rfid_format="Hex", rfid="AABBCCDD")

        get_r = _json_resp([rfid_dict])
        mock_http.get = AsyncMock(return_value=get_r)
        p_rfids = await client.get_partner_rfids(42)
        self.assertEqual(len(p_rfids), 1)
        self.assertTrue(mock_http.get.call_args.args[0].endswith("/api/v5/partners/42/rfids"))
        get_r.release.assert_called_once()

        post_r = _json_resp(rfid_dict)
        mock_http.post = AsyncMock(return_value=post_r)
        created_pr = await client.create_partner_rfid(42, rfid_create)
        self.assertEqual(created_pr.rfid, "AABBCCDD")
        self.assertTrue(mock_http.post.call_args.args[0].endswith("/api/v5/partners/42/rfids"))
        self.assertEqual(mock_http.post.call_args.kwargs["json"], {"rfidLength": 4, "rfidFormat": "Hex", "rfid": "AABBCCDD"})
        post_r.release.assert_called_once()

        get_one_r = _json_resp(rfid_dict)
        mock_http.get = AsyncMock(return_value=get_one_r)
        one_pr = await client.get_partner_rfid(42, "AABBCCDD", rfid_format="Hex", rfid_length=4, rfid_decimal_format_length=10)
        self.assertTrue(one_pr.active)
        self.assertEqual(
            mock_http.get.call_args.kwargs["params"],
            {"rfidFormat": "Hex", "rfidLength": 4, "rfidDecimalFormatLength": 10},
        )
        get_one_r.release.assert_called_once()

        put_r = _json_resp({})
        mock_http.put = AsyncMock(return_value=put_r)
        await client.revoke_partner_rfid(42, "AABBCCDD")
        self.assertTrue(mock_http.put.call_args.args[0].endswith("/api/v5/partners/42/rfids/AABBCCDD/revoke"))
        put_r.release.assert_called_once()

        # 3. Organisation endpoints (13)
        org_id = "org-uuid-1"
        org_dict = {"id": org_id, "name": "Acme Fleet", "description": "Test org"}
        user_dict = {"id": "usr-1", "firstName": "Eve", "lastName": "Fleet", "email": "eve@example.com", "userStatus": "Valid"}
        partner_dict = {"id": 42, "name": "Partner", "description": "Desc", "email": "p@e.com", "phone": "123"}
        cp_dict = {
            "id": "CP-ORG-1",
            "name": "Depot 1",
            "password": "p",
            "type": "Aura",
            "isLoadbalanced": True,
            "firmwareVersion": "2.0",
            "hardwareVersion": "1.0",
            "connectors": [{"chargePointId": "CP-ORG-1", "connectorId": 1, "type": "Charger"}],
        }
        status_dict = {"id": "CP-ORG-1", "status": "Online", "connectorStatuses": []}

        mock_http.get = AsyncMock(return_value=_json_resp([org_dict]))
        orgs = await client.get_organisations()
        self.assertEqual(orgs, [Organisation(id=org_id, name="Acme Fleet", description="Test org")])

        mock_http.get = AsyncMock(return_value=_json_resp(org_dict))
        org = await client.get_organisation(org_id)
        self.assertEqual(org.name, "Acme Fleet")

        mock_http.get = AsyncMock(return_value=_json_resp([cp_dict]))
        org_cps = await client.get_organisation_chargepoints(org_id)
        self.assertEqual(len(org_cps), 1)

        mock_http.get = AsyncMock(return_value=_json_resp([status_dict]))
        org_st = await client.get_organisation_chargepoint_statuses(org_id)
        self.assertEqual(org_st[0].status, "Online")

        dt_s = datetime(2025, 1, 1, tzinfo=timezone.utc)
        dt_e = datetime(2025, 1, 31, tzinfo=timezone.utc)
        mock_http.get = AsyncMock(return_value=_json_resp([_sample_session_dict(10, "AABBCCDD", 12.5)]))
        org_sess = await client.get_organisation_chargingsessions(
            org_id,
            start_time=dt_s,
            end_time=dt_e,
            rfid="AABBCCDD",
            rfid_format="Hex",
            rfid_length=4,
            rfid_decimal_format_length=10,
        )
        self.assertEqual(len(org_sess), 1)
        self.assertEqual(mock_http.get.call_args.kwargs["params"]["rfidFormat"], "Hex")
        self.assertEqual(mock_http.get.call_args.kwargs["params"]["rfidLength"], 4)
        self.assertEqual(mock_http.get.call_args.kwargs["params"]["rfidDecimalFormatLength"], 10)

        mock_http.get = AsyncMock(return_value=_json_resp([user_dict]))
        org_users = await client.get_organisation_users(org_id, expand="rfidTags", rfid_decimal_format_length=10)
        self.assertEqual(len(org_users), 1)
        self.assertEqual(mock_http.get.call_args.kwargs["params"], {"expand": "rfidTags", "rfidDecimalFormatLength": 10})

        mock_http.post = AsyncMock(return_value=_json_resp(user_dict))
        created_u = await client.create_organisation_user(org_id, user_payload)
        self.assertEqual(created_u.id, "usr-1")

        mock_http.get = AsyncMock(return_value=_json_resp(user_dict))
        one_u = await client.get_organisation_user(org_id, "usr-1", expand="rfidTags", rfid_decimal_format_length=8)
        self.assertEqual(one_u.email, "eve@example.com")
        self.assertEqual(mock_http.get.call_args.kwargs["params"], {"expand": "rfidTags", "rfidDecimalFormatLength": 8})

        mock_http.get = AsyncMock(return_value=_json_resp(partner_dict))
        org_p = await client.get_organisation_partner(org_id)
        self.assertEqual(org_p.id, 42)

        mock_http.get = AsyncMock(return_value=_json_resp([rfid_dict]))
        org_rfids = await client.get_organisation_rfids(org_id, rfid_decimal_format_length=10)
        self.assertEqual(len(org_rfids), 1)
        self.assertEqual(mock_http.get.call_args.kwargs["params"], {"rfidDecimalFormatLength": 10})

        mock_http.post = AsyncMock(return_value=_json_resp(rfid_dict))
        created_or = await client.create_organisation_rfid(org_id, rfid_create, rfid_decimal_format_length=10)
        self.assertEqual(created_or.rfid, "AABBCCDD")
        self.assertEqual(mock_http.post.call_args.kwargs["params"], {"rfidDecimalFormatLength": 10})

        mock_http.get = AsyncMock(return_value=_json_resp(rfid_dict))
        one_or = await client.get_organisation_rfid(org_id, "AABBCCDD", rfid_format="Hex", rfid_length=4, rfid_decimal_format_length=10)
        self.assertEqual(one_or.rfid, "AABBCCDD")
        self.assertEqual(
            mock_http.get.call_args.kwargs["params"],
            {"rfidFormat": "Hex", "rfidLength": 4, "rfidDecimalFormatLength": 10},
        )

        revoke_org_r = _json_resp({})
        mock_http.put = AsyncMock(return_value=revoke_org_r)
        await client.revoke_organisation_rfid(org_id, "AABBCCDD")
        self.assertTrue(mock_http.put.call_args.args[0].endswith(f"/api/v5/organisations/{org_id}/rfids/AABBCCDD/revoke"))
        revoke_org_r.release.assert_called_once()


class TestXlsxExport(unittest.TestCase):

    def test_formula_injection_sanitization(self):
        self.assertEqual(_sanitize_spreadsheet_text(None), "-")
        self.assertEqual(_sanitize_spreadsheet_text("   "), "-")
        self.assertEqual(_sanitize_spreadsheet_text("=CMD|' /C calc'!A0"), "'=CMD|' /C calc'!A0")
        self.assertEqual(_sanitize_spreadsheet_text("+SUM(A1:A2)"), "'+SUM(A1:A2)")
        self.assertEqual(_sanitize_spreadsheet_text("@evil"), "'@evil")
        self.assertEqual(_sanitize_spreadsheet_text("9C8BE8DF"), "9C8BE8DF")

    def test_xlsx_localized_sheets_and_formulas_and_empty_sessions(self):
        sessions = [
            ChargingSession(
                id=i,
                charge_point_id="CP1",
                connector_id=1,
                user_id="U1",
                rfid="=INJECT" if i == 1 else "AABBCCDD",
                rfidDec="1",
                rfidDecReverse="1",
                organisationId=None,
                session_type="RFID",
                total_consumption_kwh=10.0 * i,
                externalTransactionId=None,
                externalId=None,
                start_time=datetime(2025, 5, i, 8, 0, tzinfo=timezone.utc) if i > 1 else None,
                end_time=datetime(2025, 5, i, 10, 0, tzinfo=timezone.utc) if i < 3 else None,
            )
            for i in (1, 2, 3)
        ]

        for lang in ("de", "en", "sv"):
            xlsx_io = XlsxResult().gen_output_file(sessions, "30,0", lang=lang)
            with zipfile.ZipFile(xlsx_io, "r") as zf:
                sheet_xml = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
                shared_xml = zf.read("xl/sharedStrings.xml").decode("utf-8")

            root = ET.fromstring(sheet_xml)
            ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
            formulas = {
                cell.attrib["r"]: cell.find("s:f", ns).text
                for cell in root.findall(".//s:c", ns)
                if cell.find("s:f", ns) is not None
            }
            self.assertEqual(formulas.get("E5"), "SUM(E2:E4)")
            self.assertEqual(formulas.get("G5"), "SUM(G2:G4)")
            self.assertIn("'=INJECT", shared_xml)
            self.assertIn(translate("xlsx_total", lang), shared_xml)

        # Empty sessions list produces valid 0.0 summary cells without invalid formula
        empty_io = XlsxResult().gen_output_file([], 25.0, lang="en")
        with zipfile.ZipFile(empty_io, "r") as zf:
            self.assertIn("xl/worksheets/sheet1.xml", zf.namelist())

        with self.assertRaises(ValueError):
            XlsxResult().gen_output_file([], -10, lang="en")

    def test_pdf_and_csv_exports_and_rfid_aliases(self):
        self.assertEqual(format_rfid_with_alias(None, {"A": "Car"}), "-")
        self.assertEqual(format_rfid_with_alias("9c8be8df", {"9C8BE8DF": "Fleet (1)"}), "Fleet (1) (9c8be8df)")

        # Generate 26 sessions to exercise multi-page PDF pagination + special chars
        many_sessions = [
            ChargingSession(
                id=i,
                charge_point_id="CP1",
                connector_id=1,
                user_id="U1",
                rfid="9C8BE8DF" if i % 2 == 0 else "=BAD",
                rfidDec="1",
                rfidDecReverse="1",
                organisationId=None,
                session_type="RFID",
                total_consumption_kwh=5.25,
                externalTransactionId=None,
                externalId=None,
                start_time=datetime(2025, 5, 1, 8, 0, tzinfo=timezone.utc) if i > 1 else None,
                end_time=datetime(2025, 5, 1, 9, 0, tzinfo=timezone.utc) if i < 26 else None,
            )
            for i in range(1, 27)
        ]
        aliases = {"9C8BE8DF": "Dienstwagen (äöüß)"}

        pdf_bytes = PdfResult().gen_output_file(
            many_sessions,
            "29,50",
            lang="de",
            rfid_aliases=aliases,
            period_start=datetime(2025, 5, 1),
            period_end=datetime(2025, 5, 31),
            station_name="Garage\\Nord",
            rfid_filter="9C8BE8DF",
        ).getvalue()
        self.assertTrue(pdf_bytes.startswith(b"%PDF-1.4"))
        self.assertTrue(pdf_bytes.endswith(b"%%EOF\n"))
        self.assertIn(b"/Count 2", pdf_bytes)  # 26 rows -> 2 pages

        # Empty PDF & invalid price
        empty_pdf = PdfResult().gen_output_file([], 25.0, lang="sv").getvalue()
        self.assertIn(b"/Count 1", empty_pdf)
        with self.assertRaises(ValueError):
            PdfResult().gen_output_file([], -1, lang="en")

        # CSV export in German (`;`) and English (`,`) with UTF-8 BOM
        csv_de = CsvResult().gen_output_file(many_sessions[:2], "29,5", lang="de", rfid_aliases=aliases).getvalue().decode("utf-8")
        self.assertTrue(csv_de.startswith("\ufeff"))
        self.assertIn(";", csv_de)
        self.assertIn("Dienstwagen (äöüß) (9C8BE8DF)", csv_de)
        self.assertIn("'=BAD", csv_de)

        csv_en = CsvResult().gen_output_file([], 25.0, lang="en").getvalue().decode("utf-8")
        self.assertIn("Energy (kWh),Price (ct/kWh)", csv_en)
        with self.assertRaises(ValueError):
            CsvResult().gen_output_file([], -5, lang="en")

    def test_timezone_conversion_midnight_month_boundary_in_exports(self):
        # 2025-11-30 23:30 UTC is 2025-12-01 00:30 in Europe/Berlin (CET, UTC+1)
        utc_midnight_sess = ChargingSession(
            id=77,
            charge_point_id="CP1",
            connector_id=1,
            user_id="U1",
            rfid="9C8BE8DF",
            rfidDec="1",
            rfidDecReverse="1",
            organisationId=None,
            session_type="RFID",
            total_consumption_kwh=12.0,
            externalTransactionId=None,
            externalId=None,
            start_time=datetime(2025, 11, 30, 23, 30, tzinfo=timezone.utc),
            end_time=datetime(2025, 12, 1, 1, 15, tzinfo=timezone.utc),
        )
        with patch.dict(os.environ, {"TZ": "Europe/Berlin"}):
            local_dt = to_local_naive(utc_midnight_sess.start_time)
            self.assertEqual((local_dt.year, local_dt.month, local_dt.day, local_dt.hour, local_dt.minute), (2025, 12, 1, 0, 30))
            csv_text = CsvResult().gen_output_file([utc_midnight_sess], 30.0, lang="de").getvalue().decode("utf-8")
            self.assertIn("2025-12-01 00:30", csv_text)
            self.assertIn("2025-12-01 02:15", csv_text)
            pdf_raw = PdfResult().gen_output_file([utc_midnight_sess], 30.0, lang="de").getvalue()
            self.assertIn(b"2025-12-01 00:30", pdf_raw)

        # Naive datetimes pass through untouched & invalid TZ falls back cleanly
        naive_dt = datetime(2025, 6, 15, 14, 0)
        self.assertEqual(to_local_naive(naive_dt), naive_dt)
        self.assertIsNone(to_local_naive(None))
        with patch.dict(os.environ, {"TZ": "Invalid/No_Such_Zone"}):
            self.assertIsNotNone(get_app_timezone())


class TestFlaskAppSecurityI18nAndRoutes(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.env_file = os.path.join(self.tmpdir.name, ".env")
        self.cfg_file = os.path.join(self.tmpdir.name, "cfg.ini")
        self.users_file = os.path.join(self.tmpdir.name, "users.json")
        self.env_patcher = patch.dict(
            os.environ,
            {
                "ENV_PATH": self.env_file,
                "CFG_PATH": self.cfg_file,
                "USERS_PATH": self.users_file,
            },
        )
        self.env_patcher.start()
        os.environ.pop("EMAIL_ENCRYPTION_KEY", None)
        flask_app.login_limiter._failures.clear()
        flask_app.app.config["TESTING"] = True
        self.client = flask_app.app.test_client()
        # Bootstrap initial admin session for authenticated dashboard/API tests
        setup_res = self.client.post(
            "/api/auth/setup",
            json={"username": "admin", "password": "AdminPassword123!"},
        )
        self.assertEqual(setup_res.status_code, 200)

    def tearDown(self):
        self.env_patcher.stop()
        self.tmpdir.cleanup()

    def _configure_valid_credentials(self):
        res = self.client.post(
            "/api/config/connection",
            json={
                "email": "ev@example.com",
                "password": "pw123",
                "api_key": "tok_abcdef1234",
                "base_url": "https://eapi.charge.space",
            },
        )
        self.assertEqual(res.status_code, 200)

    def _mock_client_instance(self, chargepoints=None, sessions=None, exc=None):
        inst = MagicMock()
        if exc:
            inst.__aenter__ = AsyncMock(side_effect=exc)
        else:
            inst.__aenter__ = AsyncMock(return_value=inst)
        inst.__aexit__ = AsyncMock(return_value=None)
        inst.get_chargepoints = AsyncMock(return_value=chargepoints if chargepoints is not None else [])
        inst.get_chargingsessions = AsyncMock(return_value=sessions if sessions is not None else [])
        inst.get_connector_chargingsessions = AsyncMock(return_value=sessions if sessions is not None else [])
        inst.get_registered_rfid_tags = AsyncMock(return_value=["TAG1", UNUSED_RFID_SLOT])
        return inst

    def test_security_headers_and_language_switching(self):
        # Default Accept-Language English renders English UI
        res_en = self.client.get("/", headers={"Accept-Language": "en-US,en;q=0.9"})
        self.assertEqual(res_en.status_code, 200)
        self.assertEqual(res_en.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(res_en.headers.get("X-Frame-Options"), "DENY")
        self.assertIn("Content-Security-Policy", res_en.headers)
        self.assertIn("Electricity Price", res_en.get_data(as_text=True))

        # Persist Swedish language via API
        r_lang = self.client.post("/api/config/language", json={"language": "sv"})
        self.assertEqual(r_lang.status_code, 200)
        self.assertEqual(r_lang.headers.get("Cache-Control"), "no-store")
        self.assertEqual(r_lang.get_json()["language"], "sv")

        # Subsequent GET / and GET /config render Swedish automatically
        res_sv = self.client.get("/")
        self.assertIn("Elpris", res_sv.get_data(as_text=True))
        res_cfg_sv = self.client.get("/config")
        self.assertIn("Anslutning", res_cfg_sv.get_data(as_text=True))

        # Query param ?lang=de overrides saved language
        res_de = self.client.get("/?lang=de")
        self.assertIn("Strompreis", res_de.get_data(as_text=True))

    def test_healthz_and_optional_basic_auth(self):
        # Without APP_PASSWORD, both /healthz and / succeed
        self.assertEqual(self.client.get("/healthz").status_code, 200)
        self.assertEqual(self.client.get("/").status_code, 200)

        with patch.dict(os.environ, {"APP_USERNAME": "admin", "APP_PASSWORD": "secret-ui-pw"}):
            # /healthz remains unauthenticated for Docker healthcheck
            self.assertEqual(self.client.get("/healthz").status_code, 200)

            # Unauthenticated / and /api/config return 401 with WWW-Authenticate
            r_unauth = self.client.get("/")
            self.assertEqual(r_unauth.status_code, 401)
            self.assertIn("Basic", r_unauth.headers.get("WWW-Authenticate", ""))

            # Wrong password rejected
            bad_hdr = "Basic " + base64.b64encode(b"admin:wrong").decode()
            self.assertEqual(self.client.get("/", headers={"Authorization": bad_hdr}).status_code, 401)

            # Valid credentials accepted
            ok_hdr = "Basic " + base64.b64encode(b"admin:secret-ui-pw").decode()
            self.assertEqual(self.client.get("/", headers={"Authorization": ok_hdr}).status_code, 200)

    def test_validation_and_ssrf_rejection_localized(self):
        # Invalid price in English
        r_bad_price = self.client.post(
            "/api/config/price",
            headers={"X-Language": "en"},
            json={"price_kwh": "nan"},
        )
        self.assertEqual(r_bad_price.status_code, 400)
        self.assertIn("valid electricity price", r_bad_price.get_json()["error"])

        # Missing email / password / api_key / SSRF base_url
        r_no_email = self.client.post(
            "/api/config/connection",
            headers={"X-Language": "en"},
            json={"email": "not-an-email", "password": "pw", "api_key": "k"},
        )
        self.assertEqual(r_no_email.status_code, 400)

        r_no_pw = self.client.post(
            "/api/config/connection",
            json={"email": "a@b.com", "password": "", "api_key": "k"},
        )
        self.assertEqual(r_no_pw.status_code, 400)

        r_no_key = self.client.post(
            "/api/config/connection",
            json={"email": "a@b.com", "password": "pw", "api_key": ""},
        )
        self.assertEqual(r_no_key.status_code, 400)

        r_ssrf = self.client.post(
            "/api/config/connection",
            headers={"X-Language": "en"},
            json={
                "email": "a@b.com",
                "password": "pw",
                "api_key": "k",
                "base_url": "http://169.254.169.254/latest",
            },
        )
        self.assertEqual(r_ssrf.status_code, 400)
        self.assertIn("HTTPS", r_ssrf.get_json()["error"])

        # Unconfigured endpoints return 400
        for ep in ("/api/status", "/api/metadata", "/get_rfid_tags", "/api/sessions", "/api/export", "/"):
            resp = self.client.post(ep, json={})
            self.assertEqual(resp.status_code, 400)

    @patch("app.Client")
    def test_connection_test_endpoint_and_upstream_errors(self, mock_client_cls):
        # Missing fields on test
        r_missing = self.client.post("/api/config/test", json={"email": "a@b.com"})
        self.assertEqual(r_missing.status_code, 400)

        # Invalid URL on test
        r_bad_url = self.client.post(
            "/api/config/test",
            json={
                "email": "a@b.com",
                "password": "pw",
                "api_key": "k",
                "base_url": "http://localhost:5000",
            },
        )
        self.assertEqual(r_bad_url.status_code, 400)

        # Successful connection test
        cp = ChargePoint(
            id="CP-1",
            name="Carport",
            password="x",
            type="Aura",
            is_loadbalanced=False,
            firmware_version="1",
            hardware_version="1",
            connectors=[ChargePointConnector("CP-1", 1, "Type2")],
        )
        mock_client_cls.return_value = self._mock_client_instance(chargepoints=[cp])
        r_ok = self.client.post(
            "/api/config/test",
            headers={"X-Language": "en"},
            json={
                "email": "a@b.com",
                "password": "pw",
                "api_key": "k",
                "base_url": "https://eapi.charge.space",
            },
        )
        self.assertEqual(r_ok.status_code, 200)
        self.assertIn("Found 1 charge point", r_ok.get_json()["message"])

        # 401, 404, 500, network errors, and unexpected runtime exception
        for err_exc, expected_code in [
            (_make_http_error(401), 401),
            (_make_http_error(404), 400),
            (_make_http_error(503), 502),
            (ClientConnectionError("dns down"), 502),
            (RuntimeError("internal secret detail"), 500),
        ]:
            mock_client_cls.return_value = self._mock_client_instance(exc=err_exc)
            r_err = self.client.post(
                "/api/config/test",
                headers={"X-Language": "en"},
                json={
                    "email": "a@b.com",
                    "password": "pw",
                    "api_key": "k",
                    "base_url": "https://eapi.charge.space",
                },
            )
            self.assertEqual(r_err.status_code, expected_code)
            # Ensure raw RuntimeError details are never leaked to client
            self.assertNotIn("internal secret detail", r_err.get_json()["error"])

    @patch("app.Client")
    def test_wallbox_live_status_endpoint(self, mock_client_cls):
        self._configure_valid_credentials()

        cp = ChargePoint(
            id="CP-100",
            name="Garage",
            password="x",
            type="Aura",
            is_loadbalanced=True,
            firmware_version="1.0",
            hardware_version="1.0",
            connectors=[ChargePointConnector("CP-100", 1, "Type2")],
        )
        inst = self._mock_client_instance(chargepoints=[cp])
        inst.get_chargepoint_status = AsyncMock(
            return_value=ChargePointStatus(
                id="CP-100",
                status="Online",
                connector_statuses=[
                    ChargePointConnectorStatus(
                        charge_point_id="CP-100",
                        connector_id=1,
                        total_consumption_kwh=6.42,
                        status="Charging",
                        measurements=[
                            ChargePointMeasurement(phase="L1", current=16.0, voltage=230.0),
                            ChargePointMeasurement(phase="L2", current=16.0, voltage=230.0),
                            ChargePointMeasurement(phase="L3", current=16.0, voltage=230.0),
                        ],
                        start_time=datetime(2025, 6, 10, 14, 0, tzinfo=timezone.utc),
                    )
                ],
            )
        )
        mock_client_cls.return_value = inst

        res = self.client.get("/api/status?charge_point_id=CP-100")
        self.assertEqual(res.status_code, 200)
        body = res.get_json()
        self.assertTrue(body["ok"])
        self.assertEqual(len(body["stations"]), 1)
        self.assertAlmostEqual(body["stations"][0]["total_power_kw"], 11.04)
        self.assertEqual(body["stations"][0]["connectors"][0]["phases"], 3)
        self.assertAlmostEqual(body["stations"][0]["connectors"][0]["session_kwh"], 6.42)

        # Empty chargepoints list returns empty stations list
        mock_client_cls.return_value = self._mock_client_instance(chargepoints=[])
        self.assertEqual(self.client.get("/api/status").get_json()["stations"], [])

        # Upstream error returns localized HTTP error
        mock_client_cls.return_value = self._mock_client_instance(exc=_make_http_error(503))
        self.assertEqual(self.client.get("/api/status").status_code, 502)

    @patch("app.Client")
    def test_metadata_sessions_export_and_legacy_routes(self, mock_client_cls):
        self._configure_valid_credentials()
        self.client.post("/api/config/price", json={"price_kwh": "28,5"})

        cp = ChargePoint(
            id="CP-100",
            name="Garage",
            password="x",
            type="Aura",
            is_loadbalanced=False,
            firmware_version="1.0",
            hardware_version="1.0",
            connectors=[
                ChargePointConnector("CP-100", 1, "Type2"),
                ChargePointConnector("CP-100", 2, "Type2"),
            ],
        )
        sess = ChargingSession.from_dict(_sample_session_dict(42, "9C8BE8DF", 18.5))
        mock_client_cls.return_value = self._mock_client_instance(
            chargepoints=[cp], sessions=[sess]
        )

        # GET /api/config returns full safe config state
        r_cfg = self.client.get("/api/config")
        self.assertEqual(r_cfg.status_code, 200)
        self.assertTrue(r_cfg.get_json()["connection"]["is_configured"])

        # Metadata (including empty chargepoints branch) & legacy get_rfid_tags
        r_meta = self.client.post("/api/metadata")
        self.assertEqual(r_meta.status_code, 200)
        self.assertEqual(r_meta.get_json()["tags"], ["TAG1"])

        r_rfid = self.client.post("/get_rfid_tags")
        self.assertEqual(r_rfid.status_code, 200)
        self.assertEqual(r_rfid.get_json()["tags"], ["TAG1"])

        # Sessions with specific connector, missing dates, & date/connector validation errors
        self.assertEqual(self.client.post("/api/sessions", json={}).status_code, 400)
        self.assertEqual(
            self.client.post(
                "/api/sessions",
                json={"start_date": "bad", "end_date": "2025-06-30"},
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                "/api/sessions",
                json={"start_date": "2025-06-01", "end_date": "2025-06-30", "connector_id": "0"},
            ).status_code,
            400,
        )
        r_bad_dates = self.client.post(
            "/api/sessions",
            json={"start_date": "2025-06-30", "end_date": "2025-06-01"},
        )
        self.assertEqual(r_bad_dates.status_code, 400)

        r_bad_conn = self.client.post(
            "/api/sessions",
            json={"start_date": "2025-06-01", "end_date": "2025-06-30", "connector_id": "abc"},
        )
        self.assertEqual(r_bad_conn.status_code, 400)

        r_sess = self.client.post(
            "/api/sessions",
            json={
                "start_date": "2025-06-01",
                "end_date": "2025-06-30",
                "charge_point_id": "CP-100",
                "connector_id": "1",
                "rfid": "9C8BE8DF",
            },
        )
        self.assertEqual(r_sess.status_code, 200)
        self.assertEqual(r_sess.get_json()["count"], 1)

        # Localized English Excel, PDF, and CSV exports + RFID alias endpoint
        r_alias = self.client.post(
            "/api/config/rfid_alias",
            json={"rfid": "9C8BE8DF", "alias": "Company Car"},
        )
        self.assertEqual(r_alias.status_code, 200)
        self.assertEqual(r_alias.get_json()["rfid_aliases"]["9C8BE8DF"], "Company Car")
        self.assertEqual(
            self.client.post("/api/config/rfid_alias", json={"rfid": "bad tag!"}).status_code,
            400,
        )

        r_exp = self.client.post(
            "/api/export",
            json={
                "start_date": "2025-06-01",
                "end_date": "2025-06-30",
                "rfid": "../9C8BE8DF",
                "lang": "en",
            },
        )
        self.assertEqual(r_exp.status_code, 200)
        disp_xlsx = r_exp.headers.get("Content-Disposition", "")
        self.assertIn("charging_9C8BE8DF_20250601-20250630.xlsx", disp_xlsx)

        # Even with a 30-char RFID token, every export filename in Content-Disposition stays <= 40 chars
        r_exp_long = self.client.post(
            "/api/export",
            json={
                "start_date": "2025-06-01",
                "end_date": "2025-06-30",
                "rfid": "04AABBCCDDEEFF1122334455667788",
                "lang": "en",
            },
        )
        self.assertEqual(r_exp_long.status_code, 200)
        long_cd = r_exp_long.headers.get("Content-Disposition", "")
        extracted_fn = long_cd.split("filename=")[-1].strip('"')
        self.assertLessEqual(len(extracted_fn), 40)
        self.assertTrue(extracted_fn.endswith(".xlsx"))

        r_pdf = self.client.post(
            "/api/export/pdf",
            json={"start_date": "2025-06-01", "end_date": "2025-06-30", "rfid": "9C8BE8DF", "lang": "de"},
        )
        self.assertEqual(r_pdf.status_code, 200)
        self.assertEqual(r_pdf.mimetype, "application/pdf")
        self.assertTrue(r_pdf.data.startswith(b"%PDF-1.4"))
        pdf_fn = r_pdf.headers.get("Content-Disposition", "").split("filename=")[-1].strip('"')
        self.assertEqual(pdf_fn, "laden_9C8BE8DF_20250601-20250630.pdf")
        self.assertLessEqual(len(pdf_fn), 40)

        r_csv = self.client.post(
            "/api/export/csv",
            json={"start_date": "2025-06-01", "end_date": "2025-06-30", "lang": "sv"},
        )
        self.assertEqual(r_csv.status_code, 200)
        self.assertEqual(r_csv.mimetype, "text/csv")

        # Invalid price on /api/export returns 400
        self.assertEqual(
            self.client.post(
                "/api/export",
                json={"start_date": "2025-06-01", "end_date": "2025-06-30", "price_kwh": "-5"},
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                "/api/export",
                json={"start_date": "2025-06-01", "end_date": "2025-06-30", "price_kwh": "nan"},
            ).status_code,
            400,
        )

        # Legacy POST / export & POST /generate_cfg (valid + invalid URL/price)
        r_legacy_post = self.client.post(
            "/",
            data={"rfid": "9C8BE8DF", "start_date": "2025-06-01", "end_date": "2025-06-30"},
        )
        self.assertEqual(r_legacy_post.status_code, 200)
        self.assertEqual(
            self.client.post(
                "/",
                data={"rfid": "9C8BE8DF", "start_date": "2025-06-01", "end_date": "2025-06-30", "price_kwh": "-1"},
            ).status_code,
            400,
        )

        r_gen = self.client.post(
            "/generate_cfg",
            data={
                "email": "legacy@example.com",
                "password": "pw",
                "api_key": "key12345",
                "base_url": "https://eapi.charge.space",
                "price_kwh": "31,2",
            },
        )
        self.assertEqual(r_gen.status_code, 200)
        self.assertEqual(
            self.client.post("/generate_cfg", data={"base_url": "http://localhost"}).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                "/generate_cfg",
                data={"base_url": "https://eapi.charge.space", "price_kwh": "-3"},
            ).status_code,
            400,
        )

        # Empty chargepoints list -> empty metadata, 404 on sessions/export/get_rfid_tags
        mock_client_cls.return_value = self._mock_client_instance(chargepoints=[])
        self.assertEqual(self.client.post("/api/metadata").get_json()["chargepoints"], [])
        self.assertEqual(self.client.post("/get_rfid_tags").status_code, 404)
        self.assertEqual(
            self.client.post(
                "/api/export",
                json={"start_date": "2025-06-01", "end_date": "2025-06-30"},
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                "/api/sessions",
                json={"start_date": "2025-06-01", "end_date": "2025-06-30"},
            ).status_code,
            404,
        )


class TestLoggingAndRedaction(unittest.TestCase):

    def test_resolve_level_variants(self):
        self.assertEqual(resolve_level("debug"), logging.DEBUG)
        self.assertEqual(resolve_level("WARNING"), logging.WARNING)
        self.assertEqual(resolve_level("10"), 10)
        self.assertEqual(resolve_level("not_a_real_level"), logging.INFO)
        with patch.dict(os.environ, {"LOG_LEVEL": "ERROR"}):
            self.assertEqual(resolve_level(None), logging.ERROR)

    def test_redact_masks_credentials_tokens_and_emails(self):
        self.assertEqual(redact(""), "")
        sample_jwt = _make_jwt(600)
        raw = (
            f'login email=alice@example.com password="My$ecret123" '
            f"api_key=tok_987654 Authorization: Bearer {sample_jwt} "
            f"raw_jwt={sample_jwt} bearer standalone: Bearer abc.def.ghi"
        )
        cleaned = redact(raw)
        self.assertNotIn("alice@example.com", cleaned)
        self.assertNotIn("My$ecret123", cleaned)
        self.assertNotIn("tok_987654", cleaned)
        self.assertNotIn(sample_jwt, cleaned)
        self.assertNotIn("abc.def.ghi", cleaned)
        self.assertIn("***", cleaned)

    def test_setup_logging_filter_exception_and_malformed_args(self):
        buf = io.StringIO()
        root_log = setup_logging(level="DEBUG", stream=buf)
        # Idempotent re-call switches stream without duplicating handlers
        buf2 = io.StringIO()
        setup_logging(level="DEBUG", stream=buf2)
        child = get_logger("unit_test")

        child.debug("Connecting user=%s apiKey=%s", "bob@example.org", "super_api_key_99")
        try:
            raise RuntimeError("boom password=topsecret token=eyJhbGciOiJIUzI1NiJ9.eyJleHAiOjF9.sig")
        except RuntimeError:
            child.exception("Failed for alice@corp.de")

        # Malformed %-format record must not crash RedactingFilter
        bad_record = logging.LogRecord(
            name="chargeamps.bad",
            level=logging.WARNING,
            pathname=__file__,
            lineno=1,
            msg="broken %s %s format password=oops",
            args=("only_one",),
            exc_info=None,
        )
        self.assertTrue(RedactingFilter().filter(bad_record))
        self.assertNotIn("oops", bad_record.msg)

        output = buf2.getvalue()
        self.assertNotIn("bob@example.org", output)
        self.assertNotIn("super_api_key_99", output)
        self.assertNotIn("topsecret", output)
        self.assertNotIn("alice@corp.de", output)
        self.assertIn("***", output)

        # Restore stdout stream on shared logger
        setup_logging(level="INFO", stream=sys.stdout)
        self.assertIsNotNone(root_log)


def _cbor_encode(val) -> bytes:
    """Minimal CBOR encoder helper for constructing real WebAuthn test objects."""
    def _hdr(major: int, n: int) -> bytes:
        m = major << 5
        if n < 24:
            return bytes([m | n])
        if n < 256:
            return bytes([m | 24, n])
        if n < 65536:
            return bytes([m | 25]) + struct.pack(">H", n)
        return bytes([m | 26]) + struct.pack(">I", n)

    if isinstance(val, bool):
        return bytes([(7 << 5) | (21 if val else 20)])
    if val is None:
        return bytes([(7 << 5) | 22])
    if isinstance(val, int):
        return _hdr(0, val) if val >= 0 else _hdr(1, -1 - val)
    if isinstance(val, bytes):
        return _hdr(2, len(val)) + val
    if isinstance(val, str):
        b = val.encode("utf-8")
        return _hdr(3, len(b)) + b
    if isinstance(val, list):
        return _hdr(4, len(val)) + b"".join(_cbor_encode(x) for x in val)
    if isinstance(val, dict):
        return _hdr(5, len(val)) + b"".join(
            _cbor_encode(k) + _cbor_encode(v) for k, v in val.items()
        )
    raise TypeError(f"Unsupported CBOR test type: {type(val)}")


class TestUserManagementAndWebAuthnPasskeys(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.env_file = os.path.join(self.tmpdir.name, ".env")
        self.cfg_file = os.path.join(self.tmpdir.name, "cfg.ini")
        self.users_file = os.path.join(self.tmpdir.name, "users.json")
        self.env_patcher = patch.dict(
            os.environ,
            {
                "ENV_PATH": self.env_file,
                "CFG_PATH": self.cfg_file,
                "USERS_PATH": self.users_file,
            },
        )
        self.env_patcher.start()
        os.environ.pop("FLASK_SECRET_KEY", None)
        flask_app.login_limiter._failures.clear()
        flask_app.app.config["TESTING"] = True
        self.client = flask_app.app.test_client()

    def tearDown(self):
        self.env_patcher.stop()
        self.tmpdir.cleanup()

    def test_cbor_and_secret_key_and_corrupted_store(self):
        # Secret key persistence across calls
        k1 = get_or_create_flask_secret_key(self.env_file)
        os.environ.pop("FLASK_SECRET_KEY", None)
        k2 = get_or_create_flask_secret_key(self.env_file)
        self.assertEqual(k1, k2)

        # CBOR primitives roundtrip (uints, negative ints, arrays, bools, null)
        sample = {1: 2, -1: 1, -2: b"xyz", "arr": [True, False, None, 300, 70000]}
        decoded, _ = cbor_decode_item(_cbor_encode(sample))
        self.assertEqual(decoded, sample)

        # CBOR adversarial fuzzing: truncated ints, deep nesting, oversized lengths must raise ValueError
        for bad_cbor in (
            b"",
            b"\x18",
            b"\x19\x01",
            b"\x1a\x00\x01",
            b"\x1b\x00\x01",
            b"\x81" * 50,
            b"\xa1" * 50,
            b"\x99\x05\x00",
        ):
            with self.assertRaises(ValueError):
                cbor_decode_item(bad_cbor)

        # LoginRateLimiter bounded IP map eviction
        tiny_limiter = flask_app.LoginRateLimiter(max_failures=3, window_seconds=60, max_ips=4)
        for idx in range(10):
            tiny_limiter.record_failure(f"10.0.0.{idx}")
        self.assertLessEqual(len(tiny_limiter._failures), 4)

        # Corrupted users.json recovers safely
        with open(self.users_file, "w", encoding="utf-8") as f:
            f.write("{invalid json")
        store = UserStore(self.users_file)
        self.assertFalse(store.has_users())
        self.assertFalse(verify_password("pw", "invalid_hash_format"))

    def test_first_run_setup_login_rate_limit_and_rbac(self):
        # 1. Before any user exists: `/` redirects to `/setup`, APIs return 401 setup_required
        self.assertEqual(self.client.get("/healthz").status_code, 200)
        r_root = self.client.get("/")
        self.assertEqual(r_root.status_code, 302)
        self.assertIn("/setup", r_root.headers["Location"])
        self.assertEqual(self.client.get("/setup").status_code, 200)

        r_api_locked = self.client.post("/api/sessions", json={})
        self.assertEqual(r_api_locked.status_code, 401)
        self.assertTrue(r_api_locked.get_json()["setup_required"])

        # Validation on setup
        self.assertEqual(
            self.client.post("/api/auth/setup", json={"username": "!", "password": "123"}).status_code,
            400,
        )
        self.assertEqual(
            self.client.post("/api/auth/setup", json={"username": "admin", "password": "short"}).status_code,
            400,
        )

        # Create initial admin
        r_setup = self.client.post(
            "/api/auth/setup",
            json={"username": "admin", "password": "StrongPassword1!"},
        )
        self.assertEqual(r_setup.status_code, 200)
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(os.stat(self.users_file).st_mode), 0o600)

        # Setup is now locked (403 on API, redirect on GET /setup)
        self.assertEqual(
            self.client.post("/api/auth/setup", json={"username": "evil", "password": "StrongPassword1!"}).status_code,
            403,
        )
        self.assertEqual(self.client.get("/setup").status_code, 302)
        self.assertEqual(self.client.get("/api/auth/me").get_json()["user"]["username"], "admin")

        # Change own password (wrong current vs valid)
        self.assertEqual(
            self.client.post(
                "/api/auth/password",
                json={"current_password": "wrong", "new_password": "NewStrongPassword2!"},
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                "/api/auth/password",
                json={"current_password": "StrongPassword1!", "new_password": "short"},
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                "/api/auth/password",
                json={"current_password": "StrongPassword1!", "new_password": "NewStrongPassword2!"},
            ).status_code,
            200,
        )

        # Admin creates a standard `user` account + duplicate check + safeguards
        r_create = self.client.post(
            "/api/users",
            json={"username": "driver1", "password": "DriverPassword1!", "role": "user"},
        )
        self.assertEqual(r_create.status_code, 200)
        driver_id = r_create.get_json()["user"]["id"]
        admin_id = self.client.get("/api/auth/me").get_json()["user"]["id"]

        # Duplicate username rejected
        self.assertEqual(
            self.client.post(
                "/api/users",
                json={"username": "DRIVER1", "password": "DriverPassword1!", "role": "user"},
            ).status_code,
            400,
        )
        # Cannot delete self or downgrade sole admin
        self.assertEqual(self.client.delete(f"/api/users/{admin_id}").status_code, 400)
        self.assertEqual(
            self.client.post(f"/api/users/{admin_id}/role", json={"role": "user"}).status_code,
            400,
        )
        # Admin can reset driver password and toggle role
        self.assertEqual(
            self.client.post(f"/api/users/{driver_id}/password", json={"password": "DriverPassword2!"}).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(f"/api/users/{driver_id}/role", json={"role": "admin"}).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(f"/api/users/{driver_id}/role", json={"role": "user"}).status_code,
            200,
        )

        # Logout -> everything is locked down (`302 -> /login` and `401` on APIs)
        self.client.post("/api/auth/logout")
        r_after_logout = self.client.get("/")
        self.assertEqual(r_after_logout.status_code, 302)
        self.assertIn("/login", r_after_logout.headers["Location"])
        self.assertEqual(self.client.get("/login").status_code, 200)
        self.assertEqual(self.client.post("/api/sessions", json={}).status_code, 401)

        # Brute-force rate limiter triggers 429 after 8 failed logins
        for _ in range(8):
            self.assertEqual(
                self.client.post("/api/auth/login", json={"username": "driver1", "password": "bad"}).status_code,
                401,
            )
        self.assertEqual(
            self.client.post("/api/auth/login", json={"username": "driver1", "password": "DriverPassword2!"}).status_code,
            429,
        )
        flask_app.login_limiter.reset("127.0.0.1")

        # Sign in as standard `user` (`driver1`) -> check RBAC restrictions
        r_login_driver = self.client.post(
            "/api/auth/login",
            json={"username": "driver1", "password": "DriverPassword2!"},
        )
        self.assertEqual(r_login_driver.status_code, 200)
        self.assertEqual(self.client.get("/").status_code, 200)
        self.assertEqual(self.client.get("/config").status_code, 302)  # redirects non-admin
        self.assertEqual(self.client.get("/api/config").status_code, 403)
        self.assertEqual(self.client.post("/api/config/price", json={"price_kwh": "30"}).status_code, 403)
        self.assertEqual(self.client.get("/api/users").status_code, 403)

        # Admin deletes `driver1`
        self.client.post("/api/auth/logout")
        self.client.post(
            "/api/auth/login",
            json={"username": "admin", "password": "NewStrongPassword2!"},
        )
        self.assertEqual(self.client.delete(f"/api/users/{driver_id}").status_code, 200)
        self.assertEqual(self.client.delete("/api/users/nonexistent").status_code, 404)

    def test_csrf_user_isolation_session_invalidation_and_https_cookies(self):
        # 1. Setup admin and configure secret connection credentials
        self.client.post(
            "/api/auth/setup",
            json={"username": "admin", "password": "StrongPassword1!"},
        )
        self.client.post(
            "/api/config/connection",
            json={
                "email": "secret-owner@charge.example",
                "password": "ca-secret-password",
                "api_key": "AB1234567890WXYZ",
                "base_url": "https://eapi.charge.space",
            },
        )
        r_create = self.client.post(
            "/api/users",
            json={"username": "viewer", "password": "ViewerPassword1!", "role": "user"},
        )
        viewer_id = r_create.get_json()["user"]["id"]

        # 2. Cross-origin CSRF requests (`Origin` / `Referer` / `Origin: null`) are rejected with 403
        self.assertEqual(
            self.client.post(
                "/api/config/price",
                headers={"Origin": "https://attacker.example"},
                json={"price_kwh": "99"},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                "/api/config/price",
                headers={"Origin": "null"},
                json={"price_kwh": "99"},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                "/api/config/price",
                headers={"Referer": "https://attacker.example/csrf.html"},
                json={"price_kwh": "99"},
            ).status_code,
            403,
        )
        # Same-origin `Origin` succeeds
        self.assertEqual(
            self.client.post(
                "/api/config/price",
                headers={"Origin": "http://localhost"},
                json={"price_kwh": "29,5"},
            ).status_code,
            200,
        )

        # 3. Non-admin `viewer` HTML does NOT leak owner email, masked API key, or connection modal
        viewer_client = flask_app.app.test_client()
        r_https_login = viewer_client.post(
            "/api/auth/login",
            base_url="https://localhost",
            json={"username": "viewer", "password": "ViewerPassword1!"},
        )
        self.assertEqual(r_https_login.status_code, 200)
        self.assertIn("Strict-Transport-Security", r_https_login.headers)
        self.assertTrue(
            any("; Secure" in c for c in r_https_login.headers.getlist("Set-Cookie"))
        )

        html = viewer_client.get("/", base_url="https://localhost").get_data(as_text=True)
        self.assertNotIn("secret-owner@charge.example", html)
        self.assertNotIn("WXYZ", html)
        self.assertNotIn('id="connModalBackdrop"', html)
        sess_cookie = viewer_client.get_cookie("session")
        self.assertIsNotNone(sess_cookie)
        self.assertTrue(sess_cookie.secure)
        self.assertTrue(sess_cookie.http_only)

        # 4. Admin resets `viewer` password -> `viewer`'s existing HTTPS session is immediately invalidated!
        self.assertEqual(viewer_client.get("/api/auth/me", base_url="https://localhost").status_code, 200)
        self.assertEqual(
            self.client.post(
                f"/api/users/{viewer_id}/password",
                json={"password": "ViewerNewPassword9!"},
            ).status_code,
            200,
        )
        r_revoked = viewer_client.get("/api/auth/me", base_url="https://localhost")
        self.assertEqual(r_revoked.status_code, 401)
        self.assertTrue(r_revoked.get_json()["auth_required"])

        # 5. Standards & resilience: non-dict JSON, HTTP 404/413 JSON API errors, CSP form-action & Permissions-Policy
        r_array_json = self.client.post(
            "/api/config/price",
            data="[1, 2, 3]",
            content_type="application/json",
        )
        self.assertEqual(r_array_json.status_code, 400)
        self.assertIn("form-action 'self'", r_array_json.headers.get("Content-Security-Policy", ""))
        self.assertIn("publickey-credentials-get=(self)", r_array_json.headers.get("Permissions-Policy", ""))
        self.assertEqual(r_array_json.headers.get("X-Permitted-Cross-Domain-Policies"), "none")

        r_not_found_api = self.client.get("/api/nonexistent_endpoint")
        self.assertEqual(r_not_found_api.status_code, 404)
        self.assertFalse(r_not_found_api.get_json()["ok"])

        r_too_large = self.client.post(
            "/api/config/price",
            data="x" * (70 * 1024),
            content_type="application/json",
        )
        self.assertEqual(r_too_large.status_code, 413)
        self.assertFalse(r_too_large.get_json()["ok"])

        # Overly long password (>256 chars) rejected cleanly
        self.assertEqual(
            self.client.post(
                "/api/users",
                json={"username": "longpw", "password": "A" * 300, "role": "user"},
            ).status_code,
            400,
        )

    def test_webauthn_passkey_es256_and_rs256_registration_and_login(self):
        # Create admin user
        self.client.post(
            "/api/auth/setup",
            json={"username": "andreas", "password": "SecurePassword99!"},
        )

        # 1. Request passkey registration options (simulating Mac Touch ID / iPhone Face ID)
        opt_res = self.client.post("/api/auth/passkey/register/options", json={})
        self.assertEqual(opt_res.status_code, 200)
        pub_opts = opt_res.get_json()["publicKey"]
        challenge = pub_opts["challenge"]
        rp_id = pub_opts["rp"]["id"]  # "localhost" in Flask test_client

        # Generate a real ECDSA P-256 keypair (Apple Face ID / Touch ID algorithm -7)
        ec_priv = ec.generate_private_key(ec.SECP256R1())
        nums = ec_priv.public_key().public_numbers()
        cose_ec_key = {
            1: 2,   # kty: EC2
            3: -7,  # alg: ES256
            -1: 1,  # crv: P-256
            -2: nums.x.to_bytes(32, "big"),
            -3: nums.y.to_bytes(32, "big"),
        }
        cred_id_raw = b"apple-secure-enclave-cred-001"
        rp_hash = hashlib.sha256(rp_id.encode("utf-8")).digest()
        flags = 0x01 | 0x04 | 0x40  # UP | UV | AT
        auth_data_reg = (
            rp_hash
            + bytes([flags])
            + struct.pack(">I", 1)
            + (b"\x00" * 16)
            + struct.pack(">H", len(cred_id_raw))
            + cred_id_raw
            + _cbor_encode(cose_ec_key)
        )
        att_obj = _cbor_encode({"fmt": "none", "attStmt": {}, "authData": auth_data_reg})
        client_data_reg = json.dumps({
            "type": "webauthn.create",
            "challenge": challenge,
            "origin": "http://localhost",
        }).encode("utf-8")

        ver_res = self.client.post(
            "/api/auth/passkey/register/verify",
            json={
                "label": "MacBook Touch ID",
                "clientDataJSON": b64url_encode(client_data_reg),
                "attestationObject": b64url_encode(att_obj),
            },
        )
        self.assertEqual(ver_res.status_code, 200)
        cred_id_b64 = b64url_encode(cred_id_raw)
        self.assertEqual(ver_res.get_json()["user"]["passkeys"][0]["label"], "MacBook Touch ID")

        # Replaying consumed registration session fails cleanly
        self.assertEqual(
            self.client.post(
                "/api/auth/passkey/register/verify",
                json={
                    "clientDataJSON": b64url_encode(client_data_reg),
                    "attestationObject": b64url_encode(att_obj),
                },
            ).status_code,
            400,
        )

        # 2. Sign out and sign back in using ONLY the Passkey (Face ID / Touch ID assertion)!
        self.client.post("/api/auth/logout")
        self.assertEqual(self.client.get("/api/auth/me").status_code, 401)

        login_opt = self.client.post("/api/auth/passkey/login/options", json={})
        self.assertEqual(login_opt.status_code, 200)
        login_challenge = login_opt.get_json()["publicKey"]["challenge"]

        auth_data_get = rp_hash + bytes([0x01 | 0x04]) + struct.pack(">I", 2)
        client_data_get = json.dumps({
            "type": "webauthn.get",
            "challenge": login_challenge,
            "origin": "http://localhost",
        }).encode("utf-8")
        signed_payload = auth_data_get + hashlib.sha256(client_data_get).digest()
        ec_sig = ec_priv.sign(signed_payload, ec.ECDSA(hashes.SHA256()))

        login_ver = self.client.post(
            "/api/auth/passkey/login/verify",
            json={
                "credentialId": cred_id_b64,
                "clientDataJSON": b64url_encode(client_data_get),
                "authenticatorData": b64url_encode(auth_data_get),
                "signature": b64url_encode(ec_sig),
            },
        )
        self.assertEqual(login_ver.status_code, 200)
        self.assertEqual(self.client.get("/api/auth/me").get_json()["user"]["username"], "andreas")

        # 3. Verify attack rejections: cloned signCount rollback (signCount=2 <= 2) & bad signature
        self.client.post("/api/auth/logout")
        opt2 = self.client.post("/api/auth/passkey/login/options", json={"username": "andreas"})
        ch2 = opt2.get_json()["publicKey"]["challenge"]
        cd2 = json.dumps({"type": "webauthn.get", "challenge": ch2, "origin": "http://localhost"}).encode()
        replay_sig = ec_priv.sign(auth_data_get + hashlib.sha256(cd2).digest(), ec.ECDSA(hashes.SHA256()))
        r_clone = self.client.post(
            "/api/auth/passkey/login/verify",
            json={
                "credentialId": cred_id_b64,
                "clientDataJSON": b64url_encode(cd2),
                "authenticatorData": b64url_encode(auth_data_get),  # signCount still 2!
                "signature": b64url_encode(replay_sig),
            },
        )
        self.assertEqual(r_clone.status_code, 401)

        # Forged signature rejected
        opt3 = self.client.post("/api/auth/passkey/login/options", json={})
        ch3 = opt3.get_json()["publicKey"]["challenge"]
        ad3 = rp_hash + bytes([0x05]) + struct.pack(">I", 3)
        cd3 = json.dumps({"type": "webauthn.get", "challenge": ch3, "origin": "http://localhost"}).encode()
        r_forged = self.client.post(
            "/api/auth/passkey/login/verify",
            json={
                "credentialId": cred_id_b64,
                "clientDataJSON": b64url_encode(cd3),
                "authenticatorData": b64url_encode(ad3),
                "signature": b64url_encode(b"forged_signature_bytes"),
            },
        )
        self.assertEqual(r_forged.status_code, 401)

        # 4. Also verify RS256 (Windows Hello / hardware key) direct crypto helper + passkey removal
        rsa_priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        r_nums = rsa_priv.public_key().public_numbers()
        cose_rsa = {
            1: 3,
            3: -257,
            -1: r_nums.n.to_bytes(256, "big"),
            -2: r_nums.e.to_bytes(3, "big"),
        }
        ad_rsa = (
            rp_hash
            + bytes([0x45])
            + struct.pack(">I", 0)
            + (b"\x00" * 16)
            + struct.pack(">H", 6)
            + b"rsakey"
            + _cbor_encode(cose_rsa)
        )
        reg_rsa = verify_webauthn_registration(
            b64url_encode(json.dumps({"type": "webauthn.create", "challenge": "c1", "origin": "https://x"}).encode()),
            b64url_encode(_cbor_encode({"authData": ad_rsa})),
            "c1",
            "https://x",
            rp_id,
        )
        cd_rsa_get = json.dumps({"type": "webauthn.get", "challenge": "c2", "origin": "https://x"}).encode()
        # Missing UV bit (0x01 without 0x04) rejected when require_uv=True (W3C WebAuthn §7.2)
        ad_rsa_no_uv = rp_hash + bytes([0x01]) + struct.pack(">I", 1)
        sig_rsa_no_uv = rsa_priv.sign(
            ad_rsa_no_uv + hashlib.sha256(cd_rsa_get).digest(),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
        with self.assertRaises(ValueError):
            verify_webauthn_assertion(
                b64url_encode(cd_rsa_get),
                b64url_encode(ad_rsa_no_uv),
                b64url_encode(sig_rsa_no_uv),
                "c2",
                "https://x",
                rp_id,
                reg_rsa["public_key_pem"],
                -257,
                0,
            )

        # Valid UP | UV (0x05) succeeds
        ad_rsa_get = rp_hash + bytes([0x05]) + struct.pack(">I", 1)
        sig_rsa = rsa_priv.sign(
            ad_rsa_get + hashlib.sha256(cd_rsa_get).digest(),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
        new_cnt = verify_webauthn_assertion(
            b64url_encode(cd_rsa_get),
            b64url_encode(ad_rsa_get),
            b64url_encode(sig_rsa),
            "c2",
            "https://x",
            rp_id,
            reg_rsa["public_key_pem"],
            -257,
            0,
        )
        self.assertEqual(new_cnt, 1)

        # Log back in with password and delete passkey
        self.client.post(
            "/api/auth/login",
            json={"username": "andreas", "password": "SecurePassword99!"},
        )
        self.assertEqual(self.client.delete(f"/api/auth/passkey/{cred_id_b64}").status_code, 200)
        self.assertEqual(self.client.delete("/api/auth/passkey/nonexistent").status_code, 404)

    def test_optional_oidc_sso_toggle_pkce_jwks_and_provisioning(self):
        # 1. Unit tests for OIDC discovery URL builder & PKCE S256
        self.assertEqual(
            build_discovery_url("https://sso.burger-home.com/application/o/charge-amps/"),
            "https://sso.burger-home.com/application/o/charge-amps/.well-known/openid-configuration",
        )
        self.assertEqual(
            build_discovery_url("https://sso.burger-home.com/application/o/charge-amps/.well-known/openid-configuration"),
            "https://sso.burger-home.com/application/o/charge-amps/.well-known/openid-configuration",
        )
        with self.assertRaises(ValueError):
            build_discovery_url("http://insecure.sso.local")

        verifier, challenge = generate_pkce_pair()
        self.assertGreaterEqual(len(verifier), 43)
        self.assertEqual(
            challenge,
            b64url_encode(hashlib.sha256(verifier.encode("ascii")).digest()),
        )

        # 2. Setup initial admin & verify OIDC is OFF by default
        self.client.post(
            "/api/auth/setup",
            json={"username": "andreas", "password": "StrongPassword1!"},
        )
        self.client.post("/api/auth/logout")
        login_html_off = self.client.get("/login").get_data(as_text=True)
        self.assertNotIn('id="oidcLoginBtn"', login_html_off)

        r_disabled_kick = self.client.get("/api/auth/oidc/login")
        self.assertEqual(r_disabled_kick.status_code, 302)
        self.assertIn("oidc_error=err_oidc_disabled", r_disabled_kick.headers["Location"])

        # 3. Admin logs in, tests validation & enables OIDC via POST /api/config/oidc
        self.client.post(
            "/api/auth/login",
            json={"username": "andreas", "password": "StrongPassword1!"},
        )
        # Missing fields when enabled=True -> 400
        self.assertEqual(
            self.client.post("/api/config/oidc", json={"enabled": True, "issuer_url": ""}).status_code,
            400,
        )
        # Invalid HTTP issuer -> 400
        self.assertEqual(
            self.client.post(
                "/api/config/oidc",
                json={"enabled": True, "issuer_url": "http://bad.local", "client_id": "cid", "client_secret": "csec"},
            ).status_code,
            400,
        )
        # Valid configuration saved & enabled
        r_save_oidc = self.client.post(
            "/api/config/oidc",
            json={
                "enabled": True,
                "provider_name": "authentik",
                "issuer_url": "https://sso.burger-home.com/application/o/charge-amps/",
                "client_id": "ca-client-id",
                "client_secret": "ca-super-secret-1234",
                "admin_group": "authentik Admins, homelab-admins",
                "auto_create_users": True,
            },
        )
        self.assertEqual(r_save_oidc.status_code, 200)
        saved_oidc = r_save_oidc.get_json()["oidc"]
        self.assertTrue(saved_oidc["is_active"])
        self.assertTrue(saved_oidc["has_client_secret"])
        self.assertIn("1234", saved_oidc["masked_client_secret"])
        self.assertNotIn("ca-super-secret", saved_oidc["masked_client_secret"])

        # Updating without re-entering client_secret keeps encrypted secret
        r_keep_sec = self.client.post(
            "/api/config/oidc",
            json={"enabled": True, "provider_name": "authentik SSO"},
        )
        self.assertEqual(r_keep_sec.status_code, 200)
        self.assertTrue(r_keep_sec.get_json()["oidc"]["is_active"])

        # Discovery test endpoint (mocked aiohttp session)
        discovery_doc = {
            "issuer": "https://sso.burger-home.com/application/o/charge-amps/",
            "authorization_endpoint": "https://sso.burger-home.com/application/o/authorize/",
            "token_endpoint": "https://sso.burger-home.com/application/o/token/",
            "jwks_uri": "https://sso.burger-home.com/application/o/charge-amps/jwks/",
            "userinfo_endpoint": "https://sso.burger-home.com/application/o/userinfo/",
        }

        class _FakeResp:
            def __init__(self, payload, status=200):
                self._payload = payload
                self.status = status

            async def json(self):
                return self._payload

        class _FakeHttpSession:
            def __init__(self, get_map=None, post_resp=None, **kwargs):
                self._get_map = get_map or {}
                self._post_resp = post_resp

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def get(self, url, **kwargs):
                if url in self._get_map:
                    val = self._get_map[url]
                    if isinstance(val, Exception):
                        raise val
                    return val
                raise ClientConnectionError(f"Unmocked URL {url}")

            async def post(self, url, **kwargs):
                return self._post_resp

        disc_url = "https://sso.burger-home.com/application/o/charge-amps/.well-known/openid-configuration"
        with patch("utils.oidc.ClientSession", side_effect=lambda **kw: _FakeHttpSession({disc_url: _FakeResp(discovery_doc)})):
            r_test_ok = self.client.post("/api/config/oidc/test", json={})
            self.assertEqual(r_test_ok.status_code, 200)
            self.assertIn("sso.burger-home.com", r_test_ok.get_json()["message"])

        with patch("utils.oidc.ClientSession", side_effect=lambda **kw: _FakeHttpSession({disc_url: ClientConnectionError("down")})):
            self.assertEqual(self.client.post("/api/config/oidc/test", json={}).status_code, 502)

        # 4. Logout -> `/login` now renders the `authentik SSO` button!
        self.client.post("/api/auth/logout")
        login_html_on = self.client.get("/login").get_data(as_text=True)
        self.assertIn('id="oidcLoginBtn"', login_html_on)
        self.assertIn("authentik SSO", login_html_on)

        # 5. Initiate OIDC Login -> redirects to authentik with PKCE S256, state & nonce
        from urllib.parse import parse_qs, urlparse

        with patch("utils.oidc.ClientSession", side_effect=lambda **kw: _FakeHttpSession({disc_url: _FakeResp(discovery_doc)})):
            r_start = self.client.get("/api/auth/oidc/login")
        self.assertEqual(r_start.status_code, 302)
        loc = r_start.headers["Location"]
        parsed_auth = urlparse(loc)
        qs = parse_qs(parsed_auth.query)
        self.assertEqual(qs["client_id"][0], "ca-client-id")
        self.assertEqual(qs["code_challenge_method"][0], "S256")
        oidc_state = qs["state"][0]
        oidc_nonce = qs["nonce"][0]

        # Build real RSA-2048 JWKS & signed RS256 ID-Token from authentik
        oidc_rsa = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pub_nums = oidc_rsa.public_key().public_numbers()
        jwks_doc = {
            "keys": [
                {
                    "kty": "RSA",
                    "kid": "ak-key-1",
                    "use": "sig",
                    "alg": "RS256",
                    "n": b64url_encode(pub_nums.n.to_bytes(256, "big")),
                    "e": b64url_encode(pub_nums.e.to_bytes(3, "big")),
                }
            ]
        }
        now_ts = int(time.time())
        id_token_jwt = jwt.encode(
            {
                "iss": discovery_doc["issuer"],
                "sub": "authentik-sub-uuid-001",
                "aud": "ca-client-id",
                "exp": now_ts + 600,
                "iat": now_ts,
                "nonce": oidc_nonce,
                "email": "family@burger-home.com",
            },
            oidc_rsa,
            algorithm="RS256",
            headers={"kid": "ak-key-1"},
        )
        userinfo_payload = {
            "sub": "authentik-sub-uuid-001",
            "preferred_username": "maria",
            "groups": ["family", "homelab-admins"],
        }

        def _make_callback_session(**kw):
            return _FakeHttpSession(
                get_map={
                    disc_url: _FakeResp(discovery_doc),
                    discovery_doc["jwks_uri"]: _FakeResp(jwks_doc),
                    discovery_doc["userinfo_endpoint"]: _FakeResp(userinfo_payload),
                },
                post_resp=_FakeResp({"id_token": id_token_jwt, "access_token": "acc-tok-123"}),
            )

        with patch("utils.oidc.ClientSession", side_effect=_make_callback_session):
            r_cb = self.client.get(f"/api/auth/oidc/callback?code=authcode999&state={oidc_state}")
        self.assertEqual(r_cb.status_code, 302)
        self.assertEqual(r_cb.headers["Location"], "/")

        # User `maria` was auto-provisioned and promoted to `admin` via `homelab-admins` group!
        me = self.client.get("/api/auth/me").get_json()["user"]
        self.assertEqual(me["username"], "maria")
        self.assertEqual(me["role"], "admin")
        self.assertEqual(me["auth_source"], "oidc")

        # Repeat OIDC login hits exact `(oidc_issuer, oidc_sub)` match; also test `auto_create_users=False` & error branches
        store = UserStore(self.users_file)
        same_maria = store.find_or_provision_oidc_user(
            sub="authentik-sub-uuid-001",
            issuer=discovery_doc["issuer"],
            username_hint="maria",
            email="family@burger-home.com",
            groups=["family"],
        )
        self.assertEqual(same_maria["id"], me["id"])
        # Existing local admin account is protected from unprivileged OIDC takeover when admin_group_spec is set (Fix #4)
        with self.assertRaises(PermissionError):
            store.find_or_provision_oidc_user(
                sub="attacker-sub",
                issuer=discovery_doc["issuer"],
                username_hint="andreas",
                email="attacker@example.com",
                groups=["family"],
                admin_group_spec="authentik Admins",
                auto_create=False,
            )
        separate_user = store.find_or_provision_oidc_user(
            sub="family-sub-same-name",
            issuer=discovery_doc["issuer"],
            username_hint="andreas",
            email="family2@example.com",
            groups=["family"],
            admin_group_spec="authentik Admins",
            auto_create=True,
        )
        self.assertEqual(separate_user["role"], "user")
        self.assertNotEqual(separate_user["username"], "andreas")

        # Privileged OIDC user in admin group binds cleanly to unbound local admin account
        bound_andreas = store.find_or_provision_oidc_user(
            sub="authentik-sub-andreas",
            issuer=discovery_doc["issuer"],
            username_hint="andreas",
            email="andreas@burger-home.com",
            groups=["authentik Admins"],
            admin_group_spec="authentik Admins",
        )
        self.assertEqual(bound_andreas["username"], "andreas")
        self.assertEqual(bound_andreas["role"], "admin")
        with self.assertRaises(PermissionError):
            store.find_or_provision_oidc_user(
                sub="stranger-sub",
                issuer=discovery_doc["issuer"],
                username_hint="stranger",
                email="stranger@example.com",
                auto_create=False,
            )

        # Callback error & tampered state rejections
        self.client.post("/api/auth/logout")
        with patch("utils.oidc.ClientSession", side_effect=lambda **kw: _FakeHttpSession({disc_url: _FakeResp(discovery_doc)})):
            self.client.get("/api/auth/oidc/login")
        r_err_param = self.client.get("/api/auth/oidc/callback?error=access_denied")
        self.assertIn("oidc_error=err_oidc_failed", r_err_param.headers["Location"])

        with patch("utils.oidc.ClientSession", side_effect=lambda **kw: _FakeHttpSession({disc_url: _FakeResp(discovery_doc)})):
            self.client.get("/api/auth/oidc/login")
        r_bad_state = self.client.get("/api/auth/oidc/callback?code=abc&state=tampered")
        self.assertIn("oidc_error=err_oidc_failed", r_bad_state.headers["Location"])
        self.client.post("/api/auth/login", json={"username": "maria", "password": "bad"})  # keep client state clean
        flask_app.login_limiter.reset("127.0.0.1")
        self.client.post("/api/auth/login", json={"username": "andreas", "password": "StrongPassword1!"})

        # 6. Admin toggles OIDC OFF (`enabled: False`) -> button immediately disappears & login route is disabled!
        r_toggle_off = self.client.post("/api/config/oidc", json={"enabled": False})
        self.assertEqual(r_toggle_off.status_code, 200)
        self.assertFalse(r_toggle_off.get_json()["oidc"]["is_active"])

        self.client.post("/api/auth/logout")
        self.assertNotIn('id="oidcLoginBtn"', self.client.get("/login").get_data(as_text=True))
        r_off_login = self.client.get("/api/auth/oidc/login")
        self.assertIn("oidc_error=err_oidc_disabled", r_off_login.headers["Location"])

        # Environment kill-switch `OIDC_ENABLED=false` prevents enabling even if requested
        self.client.post("/api/auth/login", json={"username": "andreas", "password": "StrongPassword1!"})
        with patch.dict(os.environ, {"OIDC_ENABLED": "false"}):
            self.assertEqual(
                self.client.post("/api/config/oidc", json={"enabled": True}).status_code,
                400,
            )


class TestPowerTelemetryAndCurveEndpoint(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.env_file = os.path.join(self.tmpdir.name, ".env")
        self.cfg_file = os.path.join(self.tmpdir.name, "cfg.ini")
        self.users_file = os.path.join(self.tmpdir.name, "users.json")
        self.telemetry_file = os.path.join(self.tmpdir.name, "power_telemetry.db")
        self.env_patcher = patch.dict(
            os.environ,
            {
                "ENV_PATH": self.env_file,
                "CFG_PATH": self.cfg_file,
                "USERS_PATH": self.users_file,
                "TELEMETRY_PATH": self.telemetry_file,
            },
        )
        self.env_patcher.start()
        os.environ.pop("EMAIL_ENCRYPTION_KEY", None)
        flask_app.login_limiter._failures.clear()
        flask_app.app.config["TESTING"] = True
        self.client = flask_app.app.test_client()
        self.client.post(
            "/api/auth/setup",
            json={"username": "admin", "password": "AdminPassword123!"},
        )

    def tearDown(self):
        self.env_patcher.stop()
        self.tmpdir.cleanup()

    def test_telemetry_store_lifecycle_downsampling_and_poller(self):
        self.assertEqual(resolve_telemetry_path(), self.telemetry_file)
        with patch.dict(os.environ, {"TELEMETRY_PATH": ""}):
            self.assertTrue(resolve_telemetry_path(self.cfg_file).endswith("power_telemetry.db"))

        store = PowerTelemetryStore(self.telemetry_file)

        # 1. Idle status snapshot produces zero disk writes
        t0 = datetime(2026, 12, 16, 17, 0, 0, tzinfo=timezone.utc)
        idle_status = ChargePointStatus(
            id="CP-1",
            status="Online",
            connector_statuses=[
                ChargePointConnectorStatus(
                    charge_point_id="CP-1",
                    connector_id=1,
                    total_consumption_kwh=0.0,
                    status="Available",
                    measurements=None,
                )
            ],
        )
        self.assertFalse(store.record_chargepoint_status("CP-1", "Carport", idle_status, now=t0))
        self.assertFalse(os.path.exists(self.telemetry_file))

        # 2. Charging starts with 3-phase measurements -> creates session & anchor point
        session_start = datetime(2026, 12, 16, 18, 0, 0, tzinfo=timezone.utc)
        t1 = session_start + timedelta(minutes=2)
        three_phase = [
            ChargePointMeasurement(phase="L1", current=16.0, voltage=230.0),
            ChargePointMeasurement(phase="L2", current=16.0, voltage=230.0),
            ChargePointMeasurement(phase="3", current=16.0, voltage=230.0),
        ]
        charging_status_1 = ChargePointStatus(
            id="CP-1",
            status="Online",
            connector_statuses=[
                ChargePointConnectorStatus(
                    charge_point_id="CP-1",
                    connector_id=1,
                    total_consumption_kwh=0.37,
                    status="Charging",
                    measurements=three_phase,
                    start_time=session_start,
                    session_id=501,
                )
            ],
        )
        self.assertTrue(store.record_chargepoint_status("CP-1", "Carport", charging_status_1, now=t1))
        self.assertTrue(os.path.exists(self.telemetry_file))

        # Rapid duplicate <10s updates kWh without bloating point array
        charging_dup = ChargePointStatus(
            id="CP-1",
            status="Online",
            connector_statuses=[
                ChargePointConnectorStatus(
                    charge_point_id="CP-1",
                    connector_id=1,
                    total_consumption_kwh=0.40,
                    status="Charging",
                    measurements=three_phase,
                    start_time=session_start,
                    session_id=501,
                )
            ],
        )
        store.record_chargepoint_status("CP-1", "Carport", charging_dup, now=t1 + timedelta(seconds=4))

        # OCPP-style tick without measurements derives kW from kWh delta
        t2 = t1 + timedelta(minutes=5)
        ocpp_tick = ChargePointStatus(
            id="CP-1",
            status="Online",
            connector_statuses=[
                ChargePointConnectorStatus(
                    charge_point_id="CP-1",
                    connector_id=1,
                    total_consumption_kwh=1.32,
                    status="Charging",
                    measurements=None,
                    start_time=session_start,
                    session_id=501,
                )
            ],
        )
        store.record_chargepoint_status("CP-1", "Carport", ocpp_tick, now=t2)

        # Connector returns to Available -> closes active session with 0 kW endpoint
        t3 = t2 + timedelta(minutes=10)
        store.record_chargepoint_status("CP-1", "Carport", idle_status, now=t3)

        # Merge with Cloud sessions (1 matching session 501 + 1 older historical session 499)
        cloud_sessions = [
            ChargingSession(
                id=501,
                charge_point_id="CP-1",
                connector_id=1,
                user_id="u1",
                rfid="9C8BE8DF",
                rfidDec="1",
                rfidDecReverse="1",
                organisationId=None,
                session_type="Owner",
                total_consumption_kwh=3.20,
                externalTransactionId=None,
                externalId=None,
                start_time=session_start,
                end_time=t3,
            ),
            ChargingSession(
                id=499,
                charge_point_id="CP-1",
                connector_id=1,
                user_id="u1",
                rfid="9C8BE8DF",
                rfidDec="1",
                rfidDecReverse="1",
                organisationId=None,
                session_type="Owner",
                total_consumption_kwh=22.0,
                externalTransactionId=None,
                externalId=None,
                start_time=session_start - timedelta(days=2),
                end_time=session_start - timedelta(days=2) + timedelta(hours=2),
            ),
            # Second RFID tag that ONLY ever charges overnight (14.7 kWh over 14h plugged-in time -> raw 1.05 kW)
            ChargingSession(
                id=498,
                charge_point_id="CP-1",
                connector_id=1,
                user_id="u2",
                rfid="AABBCCDD",
                rfidDec="2",
                rfidDecReverse="2",
                organisationId=None,
                session_type="ThreePhase",
                total_consumption_kwh=14.7,
                externalTransactionId=None,
                externalId=None,
                start_time=session_start - timedelta(days=3),
                end_time=session_start - timedelta(days=3) + timedelta(hours=14),
            ),
            # Single-phase overnight session -> separates 3.7 kW charging block from 0 kW idle tail
            ChargingSession(
                id=497,
                charge_point_id="CP-1",
                connector_id=1,
                user_id="u3",
                rfid="11223344",
                rfidDec="3",
                rfidDecReverse="3",
                organisationId=None,
                session_type="SinglePhase",
                total_consumption_kwh=7.4,
                externalTransactionId=None,
                externalId=None,
                start_time=session_start - timedelta(days=4),
                end_time=session_start - timedelta(days=4) + timedelta(hours=10),
            ),
        ]
        merged = store.build_sessions_payload("CP-1", connector_id=1, cloud_sessions=cloud_sessions)
        self.assertEqual(len(merged), 4)
        self.assertTrue(merged[0]["has_telemetry"])
        self.assertTrue(merged[0]["has_phase_data"])
        self.assertEqual(merged[0]["rfid"], "9C8BE8DF")
        self.assertAlmostEqual(merged[0]["kwh"], 3.20)
        self.assertGreaterEqual(merged[0]["peak_kw"], 11.0)

        # RFID 1 (22 kWh in 2h): uninterrupted 11.0 kW, no idle tail
        self.assertFalse(merged[1]["has_telemetry"])
        self.assertAlmostEqual(merged[1]["peak_kw"], 11.0)
        self.assertAlmostEqual(merged[1]["avg_kw"], 11.0)
        self.assertEqual(merged[1]["idle_seconds"], 0)

        # RFID 2 (14.7 kWh over 14h overnight): MUST resolve to 11.0 kW active block + ~12h 40m 0 kW Standzeit (NEVER 1.05 kW!)
        overnight_ev = merged[2]
        self.assertEqual(overnight_ev["rfid"], "AABBCCDD")
        self.assertAlmostEqual(overnight_ev["peak_kw"], 11.0)
        self.assertAlmostEqual(overnight_ev["avg_kw"], 11.0)
        self.assertLess(overnight_ev["charging_duration_seconds"], 5400)  # ~1h 20m active charging
        self.assertGreater(overnight_ev["idle_seconds"], 40000)            # ~12h 40m 0 kW Standzeit
        self.assertEqual(overnight_ev["points"][0]["kw"], 11.0)
        self.assertEqual(overnight_ev["points"][-1]["kw"], 0.0)
        self.assertEqual(overnight_ev["points"][-2]["st"], "SuspendedEV")

        # SinglePhase overnight session: resolves to 3.7 kW active block (~2h) + ~8h 0 kW Standzeit
        single_phase_ev = merged[3]
        self.assertAlmostEqual(single_phase_ev["peak_kw"], 3.7)
        self.assertGreater(single_phase_ev["idle_seconds"], 25000)

        # Also verify brand-new empty telemetry store (before any live session recorded) resolves overnight 14.7 kWh / 14h to 11.0 kW
        fresh_store = PowerTelemetryStore(os.path.join(self.tmpdir.name, "empty_telemetry.json"))
        fresh_only_overnight = fresh_store.build_sessions_payload(
            "CP-1",
            connector_id=1,
            cloud_sessions=[cloud_sessions[2]],
            connector_max_kw={1: 11.04},
        )
        self.assertEqual(len(fresh_only_overnight), 1)
        self.assertAlmostEqual(fresh_only_overnight[0]["peak_kw"], 11.0)
        self.assertGreater(fresh_only_overnight[0]["idle_seconds"], 40000)

        # Downsampling preserves first, peak, and last points
        raw_pts = [{"ts": f"t{i}", "kw": 5.0 if i != 8 else 22.0} for i in range(30)]
        compact = _downsample_points(raw_pts, max_points=20)
        self.assertLessEqual(len(compact), 20)
        self.assertTrue(any(p["kw"] == 22.0 for p in compact))
        self.assertEqual(compact[-1]["ts"], "t29")

        # Unknown phase name positional fallback + corrupted file recovery
        pos_m = extract_connector_power_metrics(
            ChargePointConnectorStatus(
                charge_point_id="CP-1",
                connector_id=2,
                total_consumption_kwh=1.0,
                status="Charging",
                measurements=[ChargePointMeasurement(phase="P_A", current=10.0, voltage=230.0)],
            )
        )
        self.assertAlmostEqual(pos_m["l1_kw"], 2.3)

        with open(self.telemetry_file, "w", encoding="utf-8") as fh:
            fh.write("{corrupted-json")
        self.assertEqual(store.build_sessions_payload("CP-1"), [])

        # Background poller unit helpers
        self.assertFalse(
            start_background_telemetry_poller(
                flask_app._get_cfg,
                flask_app.get_or_create_encryption_key,
                flask_app._get_telemetry_store,
                Client,
            )
        )
        with patch.dict(os.environ, {"TELEMETRY_POLLER_ENABLED": "false"}):
            self.assertFalse(
                start_background_telemetry_poller(
                    flask_app._get_cfg,
                    flask_app.get_or_create_encryption_key,
                    flask_app._get_telemetry_store,
                    Client,
                )
            )

        # poll_telemetry_once when unconfigured returns False immediately
        self.assertFalse(
            asyncio.run(
                poll_telemetry_once(
                    flask_app._get_cfg,
                    flask_app.get_or_create_encryption_key,
                    flask_app._get_telemetry_store,
                    Client,
                )
            )
        )

    def test_sqlite_wal_migration_stale_active_recovery_and_pruning(self):
        import sqlite3

        # Default multi-year retention limit is > 40
        self.assertGreaterEqual(MAX_STORED_SESSIONS, 1000)

        # 1. Legacy JSON auto-migration when passing a `.json` path
        legacy_dir = os.path.join(self.tmpdir.name, "legacy")
        os.makedirs(legacy_dir, exist_ok=True)
        legacy_json = os.path.join(legacy_dir, "power_telemetry.json")
        with open(legacy_json, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "version": 1,
                    "sessions": [
                        {
                            "key": "CP-1:1:sid:777",
                            "charge_point_id": "CP-1",
                            "charge_point_name": "Zuhause",
                            "connector_id": 1,
                            "session_id": "777",
                            "rfid": "04A1B2C3",
                            "active": False,
                            "start_time": "2026-12-01T10:00:00+00:00",
                            "end_time": "2026-12-01T11:00:00+00:00",
                            "updated_at": "2026-12-01T11:00:00+00:00",
                            "peak_kw": 11.0,
                            "max_kwh": 11.0,
                            "phases": 3,
                            "points": [
                                {"ts": "2026-12-01T10:00:00+00:00", "kw": 11.0, "l1": 3.67, "l2": 3.67, "l3": 3.66, "kwh": 0.0, "st": "Charging"},
                                {"ts": "2026-12-01T11:00:00+00:00", "kw": 0.0, "l1": 0.0, "l2": 0.0, "l3": 0.0, "kwh": 11.0, "st": "Available"},
                            ],
                        }
                    ],
                },
                fh,
            )
        migrated_store = PowerTelemetryStore(legacy_json)
        self.assertTrue(migrated_store.path.endswith("power_telemetry.db"))
        sessions = migrated_store.build_sessions_payload("CP-1")
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]["session_id"], "777")
        self.assertTrue(sessions[0]["has_phase_data"])
        self.assertEqual(len(sessions[0]["points"]), 2)
        self.assertFalse(os.path.exists(legacy_json))
        self.assertTrue(os.path.exists(f"{legacy_json}.migrated"))

        # Verify WAL mode & 0600 file permissions
        mode = stat.S_IMODE(os.stat(migrated_store.path).st_mode)
        self.assertEqual(mode, 0o600)
        db_conn = sqlite3.connect(migrated_store.path)
        try:
            self.assertEqual(db_conn.execute("PRAGMA journal_mode;").fetchone()[0].lower(), "wal")
        finally:
            db_conn.close()

        # 2. Corrupt legacy JSON is moved aside cleanly without crashing
        corrupt_dir = os.path.join(self.tmpdir.name, "corrupt_legacy")
        os.makedirs(corrupt_dir, exist_ok=True)
        corrupt_json = os.path.join(corrupt_dir, "power_telemetry.json")
        with open(corrupt_json, "w", encoding="utf-8") as fh:
            fh.write("{not-valid-json")
        c_store = PowerTelemetryStore(corrupt_json)
        self.assertEqual(c_store.build_sessions_payload("CP-1"), [])
        self.assertTrue(os.path.exists(f"{corrupt_json}.corrupt"))

        # 3. Stale active session (> 72h without updates) is automatically closed
        base_dt = datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc)
        st_store = PowerTelemetryStore(os.path.join(self.tmpdir.name, "stale.db"))
        active_st = ChargePointStatus(
            id="CP-1",
            status="Online",
            connector_statuses=[
                ChargePointConnectorStatus(
                    charge_point_id="CP-1",
                    connector_id=1,
                    total_consumption_kwh=5.0,
                    status="Charging",
                    measurements=[ChargePointMeasurement("L1", 16.0, 230.0)],
                    start_time=base_dt,
                    session_id=900,
                )
            ],
        )
        idle_st = ChargePointStatus(
            id="CP-1",
            status="Online",
            connector_statuses=[
                ChargePointConnectorStatus(
                    charge_point_id="CP-1",
                    connector_id=1,
                    total_consumption_kwh=0.0,
                    status="Available",
                )
            ],
        )
        self.assertTrue(st_store.record_chargepoint_status("CP-1", "Home", active_st, now=base_dt))
        self.assertTrue(st_store.build_sessions_payload("CP-1")[0]["active"])
        later_dt = base_dt + timedelta(seconds=STALE_ACTIVE_SESSION_SECONDS + 60)
        st_store.record_chargepoint_status("CP-1", "Home", idle_st, now=later_dt)
        closed = st_store.build_sessions_payload("CP-1")[0]
        self.assertFalse(closed["active"])

        # 4. Completed session pruning respects max_sessions and cascades sample deletion
        pruned_db = os.path.join(self.tmpdir.name, "pruned.db")
        pr_store = PowerTelemetryStore(pruned_db, max_sessions=10)
        for i in range(14):
            s_t = base_dt + timedelta(hours=i * 3)
            ch_st = ChargePointStatus(
                id="CP-1",
                status="Online",
                connector_statuses=[
                    ChargePointConnectorStatus(
                        charge_point_id="CP-1",
                        connector_id=1,
                        total_consumption_kwh=2.0,
                        status="Charging",
                        measurements=[ChargePointMeasurement("L1", 10.0, 230.0)],
                        start_time=s_t,
                        session_id=1000 + i,
                    )
                ],
            )
            pr_store.record_chargepoint_status("CP-1", "Home", ch_st, now=s_t + timedelta(minutes=1))
            pr_store.record_chargepoint_status("CP-1", "Home", idle_st, now=s_t + timedelta(minutes=30))
        db_conn = sqlite3.connect(pruned_db)
        try:
            sess_cnt = db_conn.execute("SELECT COUNT(*) FROM telemetry_sessions").fetchone()[0]
            orphan_cnt = db_conn.execute(
                "SELECT COUNT(*) FROM telemetry_samples WHERE session_row_id NOT IN (SELECT id FROM telemetry_sessions)"
            ).fetchone()[0]
        finally:
            db_conn.close()
        self.assertEqual(sess_cnt, 10)
        self.assertEqual(orphan_cnt, 0)

        # 5. Per-session SQLite downsampling when sample_count > MAX_POINTS_PER_SESSION
        compact_db = os.path.join(self.tmpdir.name, "compact.db")
        with patch("utils.power_telemetry.MAX_POINTS_PER_SESSION", 6):
            cp_store = PowerTelemetryStore(compact_db)
            for idx in range(10):
                t_sample = base_dt + timedelta(minutes=idx * 2)
                kw_cur = 32.0 if idx == 4 else 16.0
                st_sample = ChargePointStatus(
                    id="CP-1",
                    status="Online",
                    connector_statuses=[
                        ChargePointConnectorStatus(
                            charge_point_id="CP-1",
                            connector_id=1,
                            total_consumption_kwh=float(idx),
                            status="Charging",
                            measurements=[ChargePointMeasurement("L1", kw_cur, 230.0)],
                            start_time=base_dt,
                            session_id=2000,
                        )
                    ],
                )
                cp_store.record_chargepoint_status("CP-1", "Home", st_sample, now=t_sample)
        compacted_sess = cp_store.build_sessions_payload("CP-1")[0]
        self.assertLessEqual(len(compacted_sess["points"]), 6)
        self.assertAlmostEqual(compacted_sess["peak_kw"], 7.36)

        # 6. Corrupted SQLite DB recovers cleanly and accepts fresh recordings
        with open(pruned_db, "wb") as fh:
            fh.write(b"not a sqlite database file")
        self.assertEqual(pr_store.build_sessions_payload("CP-1"), [])
        self.assertTrue(pr_store.record_chargepoint_status("CP-1", "Home", active_st, now=base_dt))
        self.assertEqual(len(pr_store.build_sessions_payload("CP-1")), 1)

    def test_background_poller_persistent_session_401_retry_and_mqtt_handoff(self):
        cfg = ChargeAmpsCfgParser(self.cfg_file)
        key = flask_app.get_or_create_encryption_key(self.env_file)
        cfg.save_connection_config("ev@example.com", "pw", "api-key-1", "https://eapi.charge.space", key=key)

        cp = ChargePoint(
            id="CP-1",
            name="Home",
            password="x",
            type="Halo",
            is_loadbalanced=False,
            firmware_version="1.0",
            hardware_version="1.0",
            connectors=[ChargePointConnector("CP-1", 1, "Charger")],
        )
        cp_status = ChargePointStatus(
            id="CP-1",
            status="Online",
            connector_statuses=[
                ChargePointConnectorStatus(
                    charge_point_id="CP-1",
                    connector_id=1,
                    total_consumption_kwh=1.5,
                    status="Charging",
                    measurements=[ChargePointMeasurement("L1", 16.0, 230.0)],
                    start_time=datetime(2026, 12, 29, 10, 0, tzinfo=timezone.utc),
                    session_id=42,
                )
            ],
        )

        api_inst = MagicMock()
        api_inst.init_session = AsyncMock(return_value=None)
        api_inst.close_session = AsyncMock(return_value=None)
        api_inst.get_chargepoints = AsyncMock(return_value=[cp])
        api_inst.get_chargepoint_status = AsyncMock(return_value=cp_status)
        mock_cls = MagicMock(return_value=api_inst)
        mqtt_active = {"flag": False}

        poller = _BackgroundTelemetryPoller(
            flask_app._get_cfg,
            flask_app.get_or_create_encryption_key,
            flask_app._get_telemetry_store,
            mock_cls,
            skip_when_fn=lambda: mqtt_active["flag"],
        )

        async def _exercise():
            # Poll 1 & 2 reuse a single authenticated Client session
            self.assertTrue(await poller.poll_step())
            self.assertTrue(await poller.poll_step())
            self.assertEqual(mock_cls.call_count, 1)
            self.assertEqual(api_inst.init_session.await_count, 1)

            # HTTP 401 triggers close + 1x re-auth retry and succeeds
            api_inst.get_chargepoint_status = AsyncMock(
                side_effect=[_make_http_error(401, "expired"), cp_status]
            )
            self.assertTrue(await poller.poll_step())
            self.assertEqual(api_inst.close_session.await_count, 1)
            self.assertEqual(api_inst.init_session.await_count, 2)

            # Credential change forces fresh session
            cfg.save_connection_config("new@example.com", "pw2", "api-key-2", "https://eapi.charge.space", key=key)
            api_inst.get_chargepoint_status = AsyncMock(return_value=cp_status)
            self.assertTrue(await poller.poll_step())
            self.assertEqual(api_inst.close_session.await_count, 2)
            self.assertEqual(api_inst.init_session.await_count, 3)

            # When MQTT takes over, poller immediately closes persistent client and skips polling
            mqtt_active["flag"] = True
            self.assertFalse(await poller.poll_step())
            self.assertEqual(api_inst.close_session.await_count, 3)
            self.assertIsNone(poller._client)

        asyncio.run(_exercise())

    @patch("app.Client")
    def test_api_power_curve_endpoint_and_poller_configured(self, mock_client_cls):
        # Unconfigured -> 400
        self.assertEqual(self.client.get("/api/power-curve").status_code, 400)

        # Configure credentials
        self.client.post(
            "/api/config/connection",
            json={
                "email": "ev@example.com",
                "password": "pw123",
                "api_key": "tok_abcdef1234",
                "base_url": "https://eapi.charge.space",
            },
        )

        # Invalid connector_id -> 400
        self.assertEqual(
            self.client.get("/api/power-curve?connector_id=bad").status_code,
            400,
        )
        self.assertEqual(
            self.client.get("/api/power-curve?connector_id=0").status_code,
            400,
        )

        cp = ChargePoint(
            id="CP-42",
            name="Garage",
            password="x",
            type="Dawn",
            is_loadbalanced=False,
            firmware_version="1",
            hardware_version="1",
            connectors=[
                ChargePointConnector("CP-42", 1, "Type2"),
                ChargePointConnector("CP-42", 2, "Type2"),
            ],
        )
        now_utc = datetime.now(timezone.utc)
        live_status = ChargePointStatus(
            id="CP-42",
            status="Online",
            connector_statuses=[
                ChargePointConnectorStatus(
                    charge_point_id="CP-42",
                    connector_id=1,
                    total_consumption_kwh=6.45,
                    status="Charging",
                    measurements=[
                        ChargePointMeasurement(phase="L1", current=15.5, voltage=231.0),
                        ChargePointMeasurement(phase="L2", current=15.6, voltage=230.0),
                        ChargePointMeasurement(phase="L3", current=15.4, voltage=231.0),
                    ],
                    start_time=now_utc - timedelta(minutes=35),
                    session_id="9901",
                ),
                ChargePointConnectorStatus(
                    charge_point_id="CP-42",
                    connector_id=2,
                    total_consumption_kwh=0.0,
                    status="Available",
                    measurements=None,
                ),
            ],
        )

        inst = MagicMock()
        inst.__aenter__ = AsyncMock(return_value=inst)
        inst.__aexit__ = AsyncMock(return_value=None)
        inst.get_chargepoints = AsyncMock(return_value=[cp])
        inst.get_chargepoint_status = AsyncMock(return_value=live_status)
        inst.get_chargingsessions = AsyncMock(return_value=[])
        mock_client_cls.return_value = inst

        # Background poll_telemetry_once when configured & charging returns True
        self.assertTrue(
            asyncio.run(
                poll_telemetry_once(
                    flask_app._get_cfg,
                    flask_app.get_or_create_encryption_key,
                    flask_app._get_telemetry_store,
                    mock_client_cls,
                )
            )
        )

        # GET /api/power-curve returns live curve + connectors + station info
        res = self.client.get("/api/power-curve?charge_point_id=CP-42&connector_id=1&lookback_days=bad")
        self.assertEqual(res.status_code, 200)
        body = res.get_json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["chargepoint"]["id"], "CP-42")
        self.assertEqual(len(body["connectors"]), 2)
        self.assertEqual(len(body["sessions"]), 1)
        self.assertTrue(body["sessions"][0]["active"])
        self.assertTrue(body["sessions"][0]["has_telemetry"])
        self.assertGreater(body["sessions"][0]["current_kw"], 10.5)

        # Empty connector_statuses falls back to cp.connectors & cloud history error degrades gracefully
        inst.get_chargepoint_status = AsyncMock(
            return_value=ChargePointStatus(id="CP-42", status="Online", connector_statuses=[])
        )
        inst.get_chargingsessions = AsyncMock(side_effect=ClientConnectionError("history timeout"))
        r_degraded = self.client.get("/api/power-curve")
        self.assertEqual(r_degraded.status_code, 200)
        self.assertEqual(len(r_degraded.get_json()["connectors"]), 2)

        # Empty chargepoints branch
        inst.get_chargepoints = AsyncMock(return_value=[])
        r_empty = self.client.get("/api/power-curve")
        self.assertEqual(r_empty.status_code, 200)
        self.assertIsNone(r_empty.get_json()["chargepoint"])

        # Upstream connection error on get_chargepoints returns 502
        inst.get_chargepoints = AsyncMock(side_effect=ClientConnectionError("api down"))
        self.assertEqual(self.client.get("/api/power-curve").status_code, 502)

        # Skip telemetry Cloud polling when MQTT bridge reports active polling (Fix #3)
        mock_skip_cls = MagicMock()
        skipped = asyncio.run(
            poll_telemetry_once(
                flask_app._get_cfg,
                flask_app.get_or_create_encryption_key,
                flask_app._get_telemetry_store,
                mock_skip_cls,
                skip_when_fn=lambda: True,
            )
        )
        self.assertFalse(skipped)
        mock_skip_cls.assert_not_called()

        # Dashboard HTML exposes clickable power graph modal & buttons
        dash_html = self.client.get("/").get_data(as_text=True)
        self.assertIn('id="powerModalBackdrop"', dash_html)
        self.assertIn('id="wbStationBtn"', dash_html)
        self.assertIn('id="wbGraphBtn"', dash_html)


class TestMqttHomeAssistantIntegration(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.env_file = os.path.join(self.tmpdir.name, ".env")
        self.cfg_file = os.path.join(self.tmpdir.name, "cfg.ini")
        self.users_file = os.path.join(self.tmpdir.name, "users.json")
        self.telemetry_file = os.path.join(self.tmpdir.name, "power_telemetry.db")
        self.env_patcher = patch.dict(
            os.environ,
            {
                "ENV_PATH": self.env_file,
                "CFG_PATH": self.cfg_file,
                "USERS_PATH": self.users_file,
                "TELEMETRY_PATH": self.telemetry_file,
            },
        )
        self.env_patcher.start()
        os.environ.pop("EMAIL_ENCRYPTION_KEY", None)
        flask_app.login_limiter._failures.clear()
        flask_app.app.config["TESTING"] = True
        self.client = flask_app.app.test_client()
        self.client.post(
            "/api/auth/setup",
            json={"username": "admin", "password": "AdminPassword123!"},
        )

    def tearDown(self):
        self.env_patcher.stop()
        self.tmpdir.cleanup()

    def _make_sample_hardware(self):
        cp = ChargePoint(
            id="CA-12345",
            name="Carport Halo",
            password="x",
            type="Halo",
            is_loadbalanced=True,
            firmware_version="v120",
            hardware_version="rev3",
            connectors=[
                ChargePointConnector("CA-12345", 1, "Charger"),
                ChargePointConnector("CA-12345", 2, "Schuko"),
            ],
            owner_read_only=False,
            ocpp_version=None,
        )
        cp_settings = ChargePointSettings(
            id="CA-12345",
            dimmer="Medium",
            down_light=True,
            max_current=16.0,
            installation_current=32,
        )
        c_settings = {
            1: ChargePointConnectorSettings(
                charge_point_id="CA-12345",
                connector_id=1,
                mode="On",
                rfid_lock=True,
                cable_lock=False,
                max_current=16.0,
                installation_current=32,
            ),
            2: ChargePointConnectorSettings(
                charge_point_id="CA-12345",
                connector_id=2,
                mode="Schedule",
                rfid_lock=False,
                cable_lock=False,
                max_current=10.0,
                installation_current=16,
            ),
        }
        cp_status = ChargePointStatus(
            id="CA-12345",
            status="Online",
            connector_statuses=[
                ChargePointConnectorStatus(
                    charge_point_id="CA-12345",
                    connector_id=1,
                    total_consumption_kwh=12.345,
                    status="Charging",
                    measurements=[
                        ChargePointMeasurement(phase="L1", current=15.0, voltage=230.0),
                        ChargePointMeasurement(phase="L2", current=15.0, voltage=231.0),
                        ChargePointMeasurement(phase="L3", current=15.0, voltage=229.0),
                    ],
                    start_time=datetime(2026, 12, 25, 8, 0, 0, tzinfo=timezone.utc),
                    session_id=777,
                    charging_power_kw=10.35,
                    session_type="ThreePhase",
                ),
                ChargePointConnectorStatus(
                    charge_point_id="CA-12345",
                    connector_id=2,
                    total_consumption_kwh=0.0,
                    status="Available",
                    measurements=None,
                ),
            ],
        )
        schedules = [
            ChargePointSchedule(
                id=1,
                chargePointId="CA-12345",
                name="Night",
                active=True,
                startHours=22,
                startMinutes=0,
                endHours=6,
                endMinutes=0,
                timeZone="Europe/Berlin",
                monday=True,
                tuesday=True,
                wednesday=True,
                thursday=True,
                friday=True,
                saturday=True,
                sunday=True,
                connectorIdList="1,2",
            )
        ]
        return cp, cp_settings, c_settings, cp_status, schedules

    def test_mqtt_cfg_encryption_and_env_kill_switch(self):
        key = generate_key()
        cfg = ChargeAmpsCfgParser(self.cfg_file)
        initial = cfg.get_mqtt_config(key)
        self.assertFalse(initial["enabled"])
        self.assertEqual(initial["port"], 1883)
        self.assertEqual(initial["discovery_prefix"], "homeassistant")
        self.assertEqual(initial["base_topic"], "chargeamps")

        saved = cfg.save_mqtt_config(
            enabled=True,
            host="mosquitto.local",
            port=8883,
            username="ha_user",
            password="super-secret-mqtt-pw",
            use_tls=True,
            discovery_prefix="ha/disc/",
            base_topic="/ev/chargeamps/",
            poll_interval=45,
            client_id="ca-bridge",
            key=key,
        )
        self.assertTrue(saved["is_active"])
        self.assertTrue(saved["has_password"])
        self.assertNotIn("super-secret", saved["masked_password"])
        self.assertEqual(saved["discovery_prefix"], "ha/disc")
        self.assertEqual(saved["base_topic"], "ev/chargeamps")

        # Partial update without re-entering password preserves encrypted secret
        updated = cfg.save_mqtt_config(enabled=True, host="mosquitto2.local", password="", key=key)
        self.assertEqual(updated["password"], "super-secret-mqtt-pw")
        self.assertEqual(updated["host"], "mosquitto2.local")

        # Raw cfg.ini does NOT contain plaintext MQTT password
        with open(self.cfg_file, "r", encoding="utf-8") as fh:
            raw_ini = fh.read()
        self.assertNotIn("super-secret-mqtt-pw", raw_ini)

        # Invalid port raises ValueError
        with self.assertRaises(ValueError):
            cfg.save_mqtt_config(enabled=True, host="h", port=70000, key=key)

        # Env kill-switch forces disabled
        with patch.dict(os.environ, {"MQTT_ENABLED": "false"}):
            forced = ChargeAmpsCfgParser(self.cfg_file).get_mqtt_config(key)
            self.assertFalse(forced["enabled"])
            self.assertTrue(forced["env_forced_off"])
            self.assertFalse(forced["is_active"])

        # Settings PUT payloads omit read-only `installationCurrent`
        cp_set = ChargePointSettings(
            id="CA-1", dimmer="High", down_light=True, max_current=16.0, installation_current=32
        )
        self.assertNotIn("installationCurrent", cp_set.to_put_dict())
        self.assertEqual(cp_set.to_put_dict()["maxCurrent"], 16.0)
        c_set = ChargePointConnectorSettings(
            charge_point_id="CA-1",
            connector_id=1,
            mode="Schedule",
            rfid_lock=True,
            cable_lock=True,
            max_current=12.0,
            installation_current=32,
        )
        self.assertNotIn("installationCurrent", c_set.to_put_dict())
        self.assertEqual(c_set.to_put_dict()["mode"], "Schedule")
        ovr_v5 = ChargePointScheduleOverrideStatus(connector_id=1, is_overridden=True)
        self.assertTrue(ovr_v5.overridden)

    def test_discovery_payloads_units_and_state_calculations(self):
        cp, cp_settings, c_settings, cp_status, schedules = TestMqttHomeAssistantIntegration._make_sample_hardware(self)
        msgs = build_discovery_messages(
            cp=cp,
            cp_settings=cp_settings,
            connector_settings_map=c_settings,
            base_topic="chargeamps",
            discovery_prefix="homeassistant",
            has_price=True,
        )
        by_topic = dict(msgs)
        components = {t.split("/")[1] for t, _ in msgs}
        self.assertEqual(
            components,
            {"sensor", "binary_sensor", "light", "switch", "select", "number", "button"},
        )

        # Station controls & units
        downlight_cfg = by_topic["homeassistant/light/chargeamps_ca-12345/downlight/config"]
        self.assertEqual(downlight_cfg["schema"], "basic")
        self.assertEqual(downlight_cfg["command_topic"], "chargeamps/ca-12345/set/downlight")
        led_ring_cfg = by_topic["homeassistant/light/chargeamps_ca-12345/led_ring/config"]
        self.assertEqual(led_ring_cfg["schema"], "basic")
        self.assertEqual(led_ring_cfg["brightness_scale"], 3)
        self.assertEqual(led_ring_cfg["brightness_command_topic"], "chargeamps/ca-12345/set/led_ring/brightness")
        for topic, payload in msgs:
            if topic.startswith("homeassistant/light/"):
                self.assertIn(payload.get("schema", "basic"), {"basic", "json", "template"})
        dimmer_cfg = by_topic["homeassistant/select/chargeamps_ca-12345/dimmer/config"]
        self.assertEqual(dimmer_cfg["options"], ["Off", "Low", "Medium", "High"])
        mode_cfg = by_topic["homeassistant/select/chargeamps_ca-12345/c1_mode/config"]
        self.assertEqual(mode_cfg["options"], ["Off", "On", "Schedule"])

        # Accurate HA units, device_class, state_class
        price_cfg = by_topic["homeassistant/sensor/chargeamps_ca-12345/electricity_price/config"]
        self.assertEqual(price_cfg["unit_of_measurement"], "EUR/kWh")
        self.assertNotIn("device_class", price_cfg)  # monetary requires total/total_increasing, not measurement
        self.assertEqual(price_cfg["state_class"], "measurement")

        energy_cfg = by_topic["homeassistant/sensor/chargeamps_ca-12345/c1_session_energy/config"]
        self.assertEqual(energy_cfg["unit_of_measurement"], "kWh")
        self.assertEqual(energy_cfg["device_class"], "energy")
        self.assertEqual(energy_cfg["state_class"], "total_increasing")

        cost_cfg = by_topic["homeassistant/sensor/chargeamps_ca-12345/c1_session_cost/config"]
        self.assertEqual(cost_cfg["unit_of_measurement"], "EUR")
        self.assertEqual(cost_cfg["device_class"], "monetary")
        self.assertEqual(cost_cfg["state_class"], "total")

        pwr_cfg = by_topic["homeassistant/sensor/chargeamps_ca-12345/c1_power/config"]
        self.assertEqual(pwr_cfg["unit_of_measurement"], "kW")
        self.assertEqual(pwr_cfg["device_class"], "power")
        self.assertEqual(pwr_cfg["state_class"], "measurement")

        l1_v_cfg = by_topic["homeassistant/sensor/chargeamps_ca-12345/c1_l1_voltage/config"]
        self.assertEqual(l1_v_cfg["unit_of_measurement"], "V")
        l1_a_cfg = by_topic["homeassistant/sensor/chargeamps_ca-12345/c1_l1_current/config"]
        self.assertEqual(l1_a_cfg["unit_of_measurement"], "A")

        # Schuko connector 2 only creates L1 phase sensors (no L2/L3)
        self.assertIn("homeassistant/sensor/chargeamps_ca-12345/c2_l1_power/config", by_topic)
        self.assertNotIn("homeassistant/sensor/chargeamps_ca-12345/c2_l2_power/config", by_topic)

        # Shared device block
        self.assertEqual(downlight_cfg["device"]["manufacturer"], "Charge Amps")
        self.assertEqual(downlight_cfg["device"]["model"], "Halo")
        self.assertEqual(downlight_cfg["device"]["identifiers"], ["chargeamps_CA-12345"])

        # State payload calculations
        st_state, conn_states = build_state_payloads(
            cp=cp,
            cp_status=cp_status,
            cp_settings=cp_settings,
            connector_settings_map=c_settings,
            override_map={1: True, 2: False},
            schedules=schedules,
            price_kwh=30.0,
        )
        self.assertEqual(st_state["online"], "ON")
        self.assertEqual(st_state["down_light"], "ON")
        self.assertEqual(st_state["dimmer"], "Medium")
        self.assertEqual(st_state["led_ring_state"], "ON")
        self.assertEqual(st_state["led_ring_brightness"], DIMMER_TO_BRIGHTNESS["Medium"])
        self.assertEqual(st_state["schedules_count"], 1)
        self.assertAlmostEqual(st_state["price_eur_kwh"], 0.3)
        self.assertAlmostEqual(st_state["total_power_kw"], 10.35)

        c1 = conn_states[1]
        self.assertEqual(c1["is_charging"], "ON")
        self.assertEqual(c1["is_connected"], "ON")
        self.assertEqual(c1["schedule_overridden"], "ON")
        self.assertEqual(c1["phases"], 3)
        self.assertEqual(c1["mode"], "On")
        self.assertEqual(c1["enabled"], "ON")
        self.assertEqual(c1["rfid_lock"], "ON")
        self.assertEqual(c1["cable_lock"], "OFF")
        self.assertAlmostEqual(c1["session_cost_eur"], 3.7)
        self.assertAlmostEqual(c1["l1_power_kw"], 3.45)

    def test_bridge_poll_and_all_mqtt_control_commands(self):
        cfg = ChargeAmpsCfgParser(self.cfg_file)
        key = flask_app.get_or_create_encryption_key(self.env_file)
        cfg.save_connection_config("ev@example.com", "pw", "api-key-1234", "https://eapi.charge.space", key=key)
        cfg.save_price_kwh("25.0")
        cfg.save_mqtt_config(enabled=True, host="broker.local", key=key)

        cp, cp_settings, c_settings, cp_status, schedules = TestMqttHomeAssistantIntegration._make_sample_hardware(self)

        api_inst = MagicMock()
        api_inst.__aenter__ = AsyncMock(return_value=api_inst)
        api_inst.__aexit__ = AsyncMock(return_value=None)
        api_inst.get_chargepoints = AsyncMock(return_value=[cp])
        api_inst.get_chargepoint_status = AsyncMock(return_value=cp_status)
        current_cp_settings = {"val": cp_settings}
        api_inst.get_chargepoint_settings = AsyncMock(side_effect=lambda _cp_id: current_cp_settings["val"])
        api_inst.get_chargepoint_connector_settings = AsyncMock(
            side_effect=lambda _cp_id, cid: c_settings[cid]
        )
        api_inst.get_chargepoint_override_statuses = AsyncMock(
            return_value=[ChargePointScheduleOverrideStatus(connector_id=1, is_overridden=True)]
        )
        api_inst.get_chargepoint_schedules = AsyncMock(return_value=schedules)
        async def _save_cp_set(s):
            current_cp_settings["val"] = ChargePointSettings(
                id=s.id,
                dimmer=s.dimmer,
                down_light=s.down_light,
                max_current=s.max_current,
                installation_current=32,
            )
        api_inst.set_chargepoint_settings = AsyncMock(side_effect=_save_cp_set)
        api_inst.set_chargepoint_connector_settings = AsyncMock()
        api_inst.set_chargepoint_schedule_override = AsyncMock()
        api_inst.remote_start = AsyncMock()
        api_inst.remote_stop = AsyncMock()
        api_inst.reboot = AsyncMock()

        mock_client_cls = MagicMock(return_value=api_inst)
        published: list[tuple[str, str, bool]] = []

        def _fake_pub(topic: str, payload: str, retain: bool = False):
            published.append((topic, payload, retain))

        bridge = ChargeAmpsMqttBridge(
            flask_app._get_cfg,
            flask_app.get_or_create_encryption_key,
            flask_app._get_telemetry_store,
            mock_client_cls,
        )
        self.assertFalse(bridge.start_if_enabled())  # skipped under unittest

        poll_res = asyncio.run(bridge.poll_and_publish_once(mqtt_publish_fn=_fake_pub))
        self.assertTrue(poll_res["ok"])
        self.assertEqual(poll_res["chargepoints"], 1)
        self.assertGreater(poll_res["entities"], 30)
        self.assertTrue(any(t.startswith("homeassistant/light/") and r for t, _, r in published))
        self.assertTrue(any(t == "chargeamps/ca-12345/state" for t, _, _ in published))

        # Reset counters after initial poll to verify settings commands use cache + immediate publish
        api_inst.get_chargepoints.reset_mock()
        api_inst.get_chargepoint_settings.reset_mock()
        api_inst.get_chargepoint_connector_settings.reset_mock()
        published.clear()

        ok = asyncio.run(
            bridge.handle_command_async("chargeamps/ca-12345/set/downlight", "OFF", mqtt_publish_fn=_fake_pub)
        )
        self.assertTrue(ok)
        self.assertEqual(api_inst.get_chargepoints.await_count, 0)
        self.assertEqual(api_inst.get_chargepoint_settings.await_count, 0)
        st_pubs = [json.loads(pl) for t, pl, r in published if t == "chargeamps/ca-12345/state" and r]
        self.assertEqual(len(st_pubs), 1)
        self.assertEqual(st_pubs[0]["down_light"], "OFF")

        published.clear()
        ok = asyncio.run(
            bridge.handle_command_async("chargeamps/ca-12345/set/dimmer", "High", mqtt_publish_fn=_fake_pub)
        )
        self.assertTrue(ok)
        self.assertEqual(api_inst.get_chargepoints.await_count, 0)
        self.assertEqual(api_inst.get_chargepoint_settings.await_count, 0)
        st_pubs = [json.loads(pl) for t, pl, r in published if t == "chargeamps/ca-12345/state" and r]
        self.assertEqual(len(st_pubs), 1)
        self.assertEqual(st_pubs[0]["dimmer"], "High")
        self.assertEqual(st_pubs[0]["led_ring_brightness"], 3)
        self.assertEqual(st_pubs[0]["led_ring_state"], "ON")

        # Remaining station commands
        cmds = [
            ("chargeamps/ca-12345/set/led_ring/state", "OFF"),
            ("chargeamps/ca-12345/set/led_ring/state", "ON"),
            ("chargeamps/ca-12345/set/led_ring/brightness", "1"),
            ("chargeamps/ca-12345/set/max_current", "20"),
            ("chargeamps/ca-12345/set/reboot", "PRESS"),
        ]
        for topic, payload in cmds:
            ok = asyncio.run(bridge.handle_command_async(topic, payload, mqtt_publish_fn=_fake_pub))
            self.assertTrue(ok, f"Command failed: {topic}={payload}")

        # Connector settings commands must also use cache + immediate publish without full re-poll
        api_inst.get_chargepoints.reset_mock()
        api_inst.get_chargepoint_connector_settings.reset_mock()
        published.clear()
        conn_setting_cmds = [
            ("chargeamps/ca-12345/set/connector/1/mode", "Schedule"),
            ("chargeamps/ca-12345/set/connector/1/enabled", "OFF"),
            ("chargeamps/ca-12345/set/connector/1/rfid_lock", "OFF"),
            ("chargeamps/ca-12345/set/connector/1/cable_lock", "ON"),
            ("chargeamps/ca-12345/set/connector/1/max_current", "14"),
        ]
        for topic, payload in conn_setting_cmds:
            ok = asyncio.run(bridge.handle_command_async(topic, payload, mqtt_publish_fn=_fake_pub))
            self.assertTrue(ok, f"Command failed: {topic}={payload}")
        self.assertEqual(api_inst.get_chargepoints.await_count, 0)
        self.assertEqual(api_inst.get_chargepoint_connector_settings.await_count, 0)
        c1_pubs = [json.loads(pl) for t, pl, r in published if t == "chargeamps/ca-12345/connector/1/state" and r]
        self.assertEqual(len(c1_pubs), 5)
        self.assertEqual(c1_pubs[-1]["mode"], "Off")
        self.assertEqual(c1_pubs[-1]["enabled"], "OFF")
        self.assertFalse(c1_pubs[-1]["rfid_lock"] == "ON")
        self.assertTrue(c1_pubs[-1]["cable_lock"] == "ON")
        self.assertEqual(c1_pubs[-1]["max_current"], 14.0)

        for topic, payload in [
            ("chargeamps/ca-12345/set/connector/1/remote_start", "PRESS"),
            ("chargeamps/ca-12345/set/connector/1/remote_stop", "PRESS"),
            ("chargeamps/ca-12345/set/connector/1/schedule_override", "PRESS"),
        ]:
            ok = asyncio.run(bridge.handle_command_async(topic, payload, mqtt_publish_fn=_fake_pub))
            self.assertTrue(ok, f"Command failed: {topic}={payload}")

        # Verify LED ring state OFF -> ON remembered "High" level
        sent_cp_settings = [call.args[0] for call in api_inst.set_chargepoint_settings.call_args_list]
        self.assertEqual(sent_cp_settings[0].down_light, False)
        self.assertEqual(sent_cp_settings[1].dimmer, "High")
        self.assertEqual(sent_cp_settings[2].dimmer, "Off")
        self.assertEqual(sent_cp_settings[3].dimmer, "High")
        self.assertEqual(sent_cp_settings[4].dimmer, BRIGHTNESS_TO_DIMMER[1])
        self.assertEqual(sent_cp_settings[5].max_current, 20.0)
        api_inst.reboot.assert_awaited_once_with("CA-12345")

        sent_conn_settings = [call.args[0] for call in api_inst.set_chargepoint_connector_settings.call_args_list]
        self.assertEqual(sent_conn_settings[0].mode, "Schedule")
        self.assertEqual(sent_conn_settings[1].mode, "Off")
        self.assertFalse(sent_conn_settings[2].rfid_lock)
        self.assertTrue(sent_conn_settings[3].cable_lock)
        self.assertEqual(sent_conn_settings[4].max_current, 14.0)
        api_inst.remote_start.assert_awaited_once()
        api_inst.remote_stop.assert_awaited_once_with("CA-12345", 1)
        api_inst.set_chargepoint_schedule_override.assert_awaited_once_with("CA-12345", 1)

        # Invalid topics / payloads are rejected cleanly
        self.assertFalse(asyncio.run(bridge.handle_command_async("other/topic", "ON", mqtt_publish_fn=_fake_pub)))
        self.assertFalse(asyncio.run(bridge.handle_command_async("chargeamps/ca-12345/set/downlight", "maybe", mqtt_publish_fn=_fake_pub)))
        self.assertFalse(asyncio.run(bridge.handle_command_async("chargeamps/unknown-cp/set/reboot", "PRESS", mqtt_publish_fn=_fake_pub)))
        self.assertTrue(bridge.get_status()["entities_count"] > 30)

    def test_bridge_async_worker_dispatches_commands_immediately_and_reuses_client(self):
        import threading
        import time
        from types import SimpleNamespace

        cfg = ChargeAmpsCfgParser(self.cfg_file)
        key = flask_app.get_or_create_encryption_key(self.env_file)
        cfg.save_connection_config("ev@example.com", "pw", "api-key-1234", "https://eapi.charge.space", key=key)
        cfg.save_mqtt_config(enabled=True, host="broker.local", poll_interval=60, key=key)
        mqtt_cfg = cfg.get_mqtt_config(key)

        cp, cp_settings, c_settings, cp_status, schedules = TestMqttHomeAssistantIntegration._make_sample_hardware(self)
        api_inst = MagicMock()
        api_inst.init_session = AsyncMock(return_value=None)
        api_inst.close_session = AsyncMock(return_value=None)
        api_inst.get_chargepoints = AsyncMock(return_value=[cp])
        api_inst.get_chargepoint_status = AsyncMock(return_value=cp_status)
        api_inst.get_chargepoint_settings = AsyncMock(return_value=cp_settings)
        api_inst.get_chargepoint_connector_settings = AsyncMock(
            side_effect=lambda _cp_id, cid: c_settings[cid]
        )
        api_inst.get_chargepoint_override_statuses = AsyncMock(return_value=[])
        api_inst.get_chargepoint_schedules = AsyncMock(return_value=schedules)
        api_inst.set_chargepoint_settings = AsyncMock(return_value=None)
        mock_client_cls = MagicMock(return_value=api_inst)

        published: list[tuple[str, str, bool]] = []
        pub_lock = threading.Lock()
        initial_poll_done = threading.Event()
        cmd_state_seen = threading.Event()

        class _FakeMqttClient:
            def __init__(self):
                self.on_connect = None
                self.on_disconnect = None
                self.on_message = None

            def will_set(self, *_args, **_kwargs):
                pass

            def reconnect_delay_set(self, *_args, **_kwargs):
                pass

            def connect_async(self, *_args, **_kwargs):
                pass

            def subscribe(self, *_args, **_kwargs):
                pass

            def publish(self, topic, payload, qos=0, retain=False):
                with pub_lock:
                    published.append((topic, payload, retain))
                    if topic == "chargeamps/ca-12345/state":
                        data = json.loads(payload)
                        if data.get("down_light") == "ON":
                            initial_poll_done.set()
                        elif data.get("down_light") == "OFF":
                            cmd_state_seen.set()

            def loop_start(self):
                if self.on_connect:
                    self.on_connect(self, None, None, SimpleNamespace(is_failure=False), None)

            def disconnect(self):
                pass

            def loop_stop(self):
                pass

        fake_mqtt = _FakeMqttClient()
        bridge = ChargeAmpsMqttBridge(
            flask_app._get_cfg,
            flask_app.get_or_create_encryption_key,
            flask_app._get_telemetry_store,
            mock_client_cls,
        )

        with patch("utils.mqtt_ha._create_paho_client", return_value=fake_mqtt):
            worker = threading.Thread(target=bridge._run_worker, args=(mqtt_cfg,), daemon=True)
            bridge._thread = worker
            worker.start()

            self.assertTrue(initial_poll_done.wait(timeout=2.0), "Initial poll did not finish promptly")
            self.assertGreater(bridge.get_status()["entities_count"], 30)

            t0 = time.monotonic()
            msg = SimpleNamespace(topic="chargeamps/ca-12345/set/downlight", payload=b"OFF")
            fake_mqtt.on_message(fake_mqtt, None, msg)
            self.assertTrue(cmd_state_seen.wait(timeout=2.0), "MQTT command waited for poll_interval instead of running immediately")
            self.assertLess(time.monotonic() - t0, 2.0)

            # Persistent Charge Amps API client must be instantiated only once across poll + command
            self.assertEqual(mock_client_cls.call_count, 1)
            api_inst.init_session.assert_awaited_once()
            api_inst.set_chargepoint_settings.assert_awaited_once()
            self.assertEqual(api_inst.set_chargepoint_settings.call_args.args[0].down_light, False)

            t_stop = time.monotonic()
            bridge.stop()
            self.assertFalse(worker.is_alive())
            self.assertLess(time.monotonic() - t_stop, 2.0)
            api_inst.close_session.assert_awaited_once()

    def test_bridge_transient_status_failure_settings_cache_and_401_retry(self):
        import threading
        from types import SimpleNamespace

        cfg = ChargeAmpsCfgParser(self.cfg_file)
        key = flask_app.get_or_create_encryption_key(self.env_file)
        cfg.save_connection_config("ev@example.com", "pw", "api-key-1234", "https://eapi.charge.space", key=key)
        cfg.save_mqtt_config(enabled=True, host="broker.local", poll_interval=60, key=key)
        mqtt_cfg = cfg.get_mqtt_config(key)
        cp, cp_settings, c_settings, cp_status, schedules = TestMqttHomeAssistantIntegration._make_sample_hardware(self)

        # Fix #1: Transient status failure must NOT emit 0.0 kWh; settings failure keeps cache
        api_inst = MagicMock()
        api_inst.__aenter__ = AsyncMock(return_value=api_inst)
        api_inst.__aexit__ = AsyncMock(return_value=None)
        api_inst.get_chargepoints = AsyncMock(return_value=[cp])
        api_inst.get_chargepoint_status = AsyncMock(return_value=cp_status)
        api_inst.get_chargepoint_settings = AsyncMock(return_value=cp_settings)
        api_inst.get_chargepoint_connector_settings = AsyncMock(side_effect=lambda _cp, cid: c_settings[cid])
        api_inst.get_chargepoint_override_statuses = AsyncMock(return_value=[])
        api_inst.get_chargepoint_schedules = AsyncMock(return_value=schedules)
        published: list[tuple[str, str, bool]] = []
        bridge = ChargeAmpsMqttBridge(
            flask_app._get_cfg,
            flask_app.get_or_create_encryption_key,
            flask_app._get_telemetry_store,
            MagicMock(return_value=api_inst),
        )
        asyncio.run(bridge.poll_and_publish_once(mqtt_publish_fn=lambda t, p, r=False: published.append((t, p, r))))
        published.clear()

        api_inst.get_chargepoint_status = AsyncMock(side_effect=ClientConnectionError("timeout"))
        asyncio.run(bridge.poll_and_publish_once(mqtt_publish_fn=lambda t, p, r=False: published.append((t, p, r))))
        self.assertEqual([t for t, _, _ in published if "/connector/" in t], [])
        self.assertEqual([t for t, _, _ in published if t == "chargeamps/ca-12345/state"], [])

        api_inst.get_chargepoint_status = AsyncMock(return_value=cp_status)
        api_inst.get_chargepoint_settings = AsyncMock(side_effect=ClientConnectionError("settings timeout"))
        asyncio.run(bridge.poll_and_publish_once(mqtt_publish_fn=lambda t, p, r=False: published.append((t, p, r))))
        st_pubs = [json.loads(p) for t, p, _ in published if t == "chargeamps/ca-12345/state"]
        self.assertEqual(len(st_pubs), 1)
        self.assertEqual(st_pubs[0]["down_light"], "ON")
        self.assertEqual(st_pubs[0]["dimmer"], "Medium")

        # Fix #8 & #3: 1x HTTP 401 retry in persistent worker session + is_actively_polling()
        api_401 = MagicMock()
        api_401.init_session = AsyncMock(return_value=None)
        api_401.close_session = AsyncMock(return_value=None)
        api_401.get_chargepoints = AsyncMock(return_value=[cp])
        api_401.get_chargepoint_status = AsyncMock(return_value=cp_status)
        api_401.get_chargepoint_settings = AsyncMock(return_value=cp_settings)
        api_401.get_chargepoint_connector_settings = AsyncMock(side_effect=lambda _cp, cid: c_settings[cid])
        api_401.get_chargepoint_override_statuses = AsyncMock(return_value=[])
        api_401.get_chargepoint_schedules = AsyncMock(return_value=schedules)
        api_401.set_chargepoint_settings = AsyncMock(side_effect=[_make_http_error(401, "expired"), None])

        init_done = threading.Event()
        cmd_ok = threading.Event()

        class _FakeMqtt:
            def __init__(self):
                self.on_connect = None
                self.on_disconnect = None
                self.on_message = None
            def will_set(self, *_a, **_kw): pass
            def reconnect_delay_set(self, *_a, **_kw): pass
            def connect_async(self, *_a, **_kw): pass
            def subscribe(self, *_a, **_kw): pass
            def disconnect(self): pass
            def loop_stop(self): pass
            def loop_start(self):
                self.on_connect(self, None, None, SimpleNamespace(is_failure=False), None)
            def publish(self, topic, payload, qos=0, retain=False):
                if topic == "chargeamps/ca-12345/state":
                    st = json.loads(payload)
                    if st.get("down_light") == "ON":
                        init_done.set()
                    elif st.get("down_light") == "OFF":
                        cmd_ok.set()

        fake_mqtt = _FakeMqtt()
        worker_bridge = ChargeAmpsMqttBridge(
            flask_app._get_cfg,
            flask_app.get_or_create_encryption_key,
            flask_app._get_telemetry_store,
            MagicMock(return_value=api_401),
        )
        self.assertFalse(worker_bridge.is_actively_polling())
        with patch("utils.mqtt_ha._create_paho_client", return_value=fake_mqtt):
            t = threading.Thread(target=worker_bridge._run_worker, args=(mqtt_cfg,), daemon=True)
            worker_bridge._thread = t
            t.start()
            self.assertTrue(init_done.wait(timeout=2.0))
            self.assertTrue(worker_bridge.is_actively_polling())

            fake_mqtt.on_message(fake_mqtt, None, SimpleNamespace(topic="chargeamps/ca-12345/set/downlight", payload=b"OFF"))
            self.assertTrue(cmd_ok.wait(timeout=2.0))
            self.assertEqual(api_401.init_session.await_count, 2)
            self.assertEqual(api_401.set_chargepoint_settings.await_count, 2)

            worker_bridge.stop()
            self.assertFalse(worker_bridge.is_actively_polling())

    def test_mqtt_api_endpoints_and_rbac(self):
        # Missing host when enabling -> 400
        self.assertEqual(self.client.post("/api/config/mqtt", json={"enabled": True, "host": ""}).status_code, 400)
        # Invalid port -> 400
        self.assertEqual(
            self.client.post("/api/config/mqtt", json={"enabled": True, "host": "broker", "port": 99999}).status_code,
            400,
        )
        # Valid save
        r_save = self.client.post(
            "/api/config/mqtt",
            json={
                "enabled": True,
                "host": "mqtt-secret.internal.lan",
                "port": 1883,
                "username": "ha",
                "password": "mqtt-secret-password",
                "use_tls": False,
                "discovery_prefix": "homeassistant",
                "base_topic": "chargeamps",
                "poll_interval": 30,
            },
        )
        self.assertEqual(r_save.status_code, 200)
        mqtt_out = r_save.get_json()["mqtt"]
        self.assertTrue(mqtt_out["is_active"])
        self.assertTrue(mqtt_out["has_password"])
        self.assertNotIn("mqtt-secret-password", json.dumps(mqtt_out))

        # Test endpoint (mocked)
        with patch("app.test_mqtt_connection", return_value=(True, "")):
            r_ok = self.client.post("/api/config/mqtt/test", json={})
            self.assertEqual(r_ok.status_code, 200)
            self.assertIn("mqtt-secret.internal.lan:1883", r_ok.get_json()["message"])
        with patch("app.test_mqtt_connection", return_value=(False, "Refused")):
            self.assertEqual(self.client.post("/api/config/mqtt/test", json={}).status_code, 502)

        # Env kill-switch blocks enabling
        with patch.dict(os.environ, {"MQTT_ENABLED": "false"}):
            self.assertEqual(self.client.post("/api/config/mqtt", json={"enabled": True}).status_code, 400)

        # Direct test_mqtt_connection empty host check + async connect & unique client_id (Fix #5)
        ok, _ = test_mqtt_connection("")
        self.assertFalse(ok)

        seen_client_ids = []
        class _FakeTestClient:
            def __init__(self, cid):
                seen_client_ids.append(cid)
                self.on_connect = None
                self.on_connect_fail = None
            def connect_async(self, *_args, **_kwargs):
                pass
            def loop_start(self):
                self.on_connect_fail(self, None)
            def disconnect(self):
                pass
            def loop_stop(self):
                pass

        with patch("utils.mqtt_ha._create_paho_client", side_effect=lambda client_id, **_kw: _FakeTestClient(client_id)):
            ok_fail, err_fail = test_mqtt_connection("broker.local", 1883, timeout=2.0)
            self.assertFalse(ok_fail)
            self.assertIn("failed", err_fail.lower())
            ok_fail2, _ = test_mqtt_connection("broker.local", 1883, timeout=2.0)
            self.assertFalse(ok_fail2)
        self.assertTrue(seen_client_ids[0].startswith("py-charge-amps-test-"))
        self.assertNotEqual(seen_client_ids[0], seen_client_ids[1])

        # Price & connection saves wake MQTT bridge immediately (Fix #9)
        with patch.object(flask_app.mqtt_bridge, "trigger_sync") as mock_wake:
            self.assertEqual(self.client.post("/api/config/price", json={"price_kwh": "31.5"}).status_code, 200)
            self.assertEqual(
                self.client.post(
                    "/api/config/connection",
                    json={
                        "email": "ev@example.com",
                        "password": "secret",
                        "api_key": "api-1234",
                        "base_url": "https://eapi.charge.space",
                    },
                ).status_code,
                200,
            )
            self.assertEqual(mock_wake.call_count, 2)

        # Admin HTML contains MQTT tab
        admin_html = self.client.get("/").get_data(as_text=True)
        self.assertIn('id="connPaneMqtt"', admin_html)

        # Non-admin user receives 403 and no MQTT credentials in HTML
        self.client.post("/api/users", json={"username": "viewer", "password": "ViewerPassword1!", "role": "user"})
        viewer = flask_app.app.test_client()
        viewer.post("/api/auth/login", json={"username": "viewer", "password": "ViewerPassword1!"})
        self.assertEqual(viewer.post("/api/config/mqtt", json={"enabled": False}).status_code, 403)
        self.assertEqual(viewer.post("/api/config/mqtt/test", json={}).status_code, 403)
        viewer_html = viewer.get("/").get_data(as_text=True)
        self.assertNotIn("mqtt-secret.internal.lan", viewer_html)
        self.assertNotIn('id="connPaneMqtt"', viewer_html)


class TestTariffHistoryAndRfidMqttSensors(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.env_file = os.path.join(self.tmpdir.name, ".env")
        self.cfg_file = os.path.join(self.tmpdir.name, "cfg.ini")
        self.users_file = os.path.join(self.tmpdir.name, "users.json")
        self.telemetry_file = os.path.join(self.tmpdir.name, "power_telemetry.db")
        self.env_patcher = patch.dict(
            os.environ,
            {
                "ENV_PATH": self.env_file,
                "CFG_PATH": self.cfg_file,
                "USERS_PATH": self.users_file,
                "TELEMETRY_PATH": self.telemetry_file,
                "TZ": "Europe/Berlin",
            },
        )
        self.env_patcher.start()
        os.environ.pop("EMAIL_ENCRYPTION_KEY", None)
        flask_app.login_limiter._failures.clear()
        flask_app.app.config["TESTING"] = True
        self.client = flask_app.app.test_client()
        self.client.post(
            "/api/auth/setup",
            json={"username": "admin", "password": "AdminPassword123!"},
        )

    def tearDown(self):
        self.env_patcher.stop()
        self.tmpdir.cleanup()

    def test_resolve_price_for_date_and_cfg_history_crud(self):
        history = [
            {"effective_date": "2025-01-01", "price_kwh": 32.0},
            {"effective_date": "2025-07-01", "price_kwh": 26.5},
        ]
        # Empty history falls back to default
        self.assertEqual(resolve_price_for_date("2025-06-15", 30.0, []), 30.0)
        # Before earliest history falls back to default
        self.assertEqual(resolve_price_for_date("2024-12-31", 30.0, history), 30.0)
        # UTC midnight boundary: 2025-06-30 22:30 UTC is 2025-07-01 00:30 CEST in Europe/Berlin
        self.assertEqual(
            resolve_price_for_date(datetime(2025, 6, 30, 22, 30, tzinfo=timezone.utc), 30.0, history),
            26.5,
        )
        self.assertEqual(
            resolve_price_for_date(datetime(2025, 6, 30, 21, 30, tzinfo=timezone.utc), 30.0, history),
            32.0,
        )
        self.assertEqual(resolve_price_for_date("2025-07-01", 30.0, history), 26.5)

        cfg = ChargeAmpsCfgParser(self.cfg_file)
        self.assertEqual(cfg.get_price_history(), [])
        self.assertIsNone(cfg.get_effective_price_kwh(datetime(2025, 7, 5, tzinfo=timezone.utc)))

        saved = cfg.save_price_history_entry("2025-07-01", "26,5")
        self.assertEqual(saved, [{"effective_date": "2025-07-01", "price_kwh": 26.5}])
        cfg.save_price_history_entry("2025-01-01", 32)
        sorted_hist = cfg.get_price_history()
        self.assertEqual([h["effective_date"] for h in sorted_hist], ["2025-01-01", "2025-07-01"])
        self.assertEqual(cfg.get_effective_price_kwh(datetime(2025, 8, 1, tzinfo=timezone.utc)), 26.5)

        with self.assertRaises(ValueError):
            cfg.save_price_history_entry("2025-13-01", 30.0)
        with self.assertRaises(ValueError):
            cfg.save_price_history_entry("01.07.2025", 30.0)
        with self.assertRaises(ValueError):
            cfg.save_price_history_entry("2025-08-01", -2.0)

        after_del = cfg.delete_price_history_entry("2025-07-01")
        self.assertEqual(len(after_del), 1)
        self.assertEqual(after_del[0]["effective_date"], "2025-01-01")

    def test_exports_and_api_apply_tariff_history(self):
        sessions = [
            ChargingSession(
                id=1,
                charge_point_id="CP1",
                connector_id=1,
                user_id="U1",
                rfid="9C8BE8DF",
                rfidDec="1",
                rfidDecReverse="1",
                organisationId=None,
                session_type="RFID",
                total_consumption_kwh=10.0,
                externalTransactionId=None,
                externalId=None,
                start_time=datetime(2025, 6, 10, 8, 0, tzinfo=timezone.utc),
                end_time=datetime(2025, 6, 10, 9, 0, tzinfo=timezone.utc),
            ),
            ChargingSession(
                id=2,
                charge_point_id="CP1",
                connector_id=1,
                user_id="U1",
                rfid="9C8BE8DF",
                rfidDec="1",
                rfidDecReverse="1",
                organisationId=None,
                session_type="RFID",
                total_consumption_kwh=20.0,
                externalTransactionId=None,
                externalId=None,
                start_time=datetime(2025, 7, 10, 8, 0, tzinfo=timezone.utc),
                end_time=datetime(2025, 7, 10, 10, 0, tzinfo=timezone.utc),
            ),
        ]
        history = [
            {"effective_date": "2025-01-01", "price_kwh": 30.0},
            {"effective_date": "2025-07-01", "price_kwh": 25.0},
        ]
        # Total = 10*0.30 + 20*0.25 = 3.00 + 5.00 = 8.00 EUR
        csv_text = CsvResult().gen_output_file(
            sessions, 40.0, lang="de", price_history=history
        ).getvalue().decode("utf-8")
        self.assertIn("30.00;3.00", csv_text)
        self.assertIn("25.00;5.00", csv_text)
        self.assertIn("30.000;;8.00", csv_text)

        xlsx_io = XlsxResult().gen_output_file(
            sessions, 40.0, lang="en", price_history=history
        )
        with zipfile.ZipFile(xlsx_io, "r") as zf:
            sheet_xml = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
        self.assertIn("<v>30</v>", sheet_xml)
        self.assertIn("<v>25</v>", sheet_xml)

        pdf_raw = PdfResult().gen_output_file(
            sessions, 40.0, lang="de", price_history=history
        ).getvalue()
        self.assertIn(b"Tarifhistorie \\(25.00", pdf_raw)
        self.assertIn(b"8.00 ", pdf_raw)

        # Admin API CRUD + RBAC
        self.assertEqual(
            self.client.post("/api/config/price-history", json={"effective_date": "bad", "price_kwh": "30"}).status_code,
            400,
        )
        self.assertEqual(
            self.client.post("/api/config/price-history", json={"effective_date": "2025-01-01", "price_kwh": "-1"}).status_code,
            400,
        )
        with patch.object(flask_app.mqtt_bridge, "trigger_sync") as mock_wake:
            r_add1 = self.client.post(
                "/api/config/price-history",
                json={"effective_date": "2025-01-01", "price_kwh": "30,0"},
            )
            r_add2 = self.client.post(
                "/api/config/price-history",
                json={"effective_date": "2025-07-01", "price_kwh": "25.0"},
            )
            self.assertEqual(r_add1.status_code, 200)
            self.assertEqual(r_add2.status_code, 200)
            self.assertEqual(len(r_add2.get_json()["price_history"]), 2)
            self.assertEqual(mock_wake.call_count, 2)

            r_del = self.client.delete("/api/config/price-history/2025-07-01")
            self.assertEqual(r_del.status_code, 200)
            self.assertEqual(len(r_del.get_json()["price_history"]), 1)
            self.assertEqual(mock_wake.call_count, 3)

        self.assertEqual(self.client.delete("/api/config/price-history/not-a-date").status_code, 400)
        cfg_api = self.client.get("/api/config").get_json()
        self.assertEqual(len(cfg_api["pricing"]["history"]), 1)

        # Viewer gets 403 on tariff history mutations
        self.client.post("/api/users", json={"username": "viewer", "password": "ViewerPassword1!", "role": "user"})
        viewer = flask_app.app.test_client()
        viewer.post("/api/auth/login", json={"username": "viewer", "password": "ViewerPassword1!"})
        self.assertEqual(
            viewer.post("/api/config/price-history", json={"effective_date": "2025-08-01", "price_kwh": "20"}).status_code,
            403,
        )
        self.assertEqual(viewer.delete("/api/config/price-history/2025-01-01").status_code, 403)

    def test_mqtt_offline_session_kwh_guard_rfid_last_session_and_monthly_sensors(self):
        cp = ChargePoint(
            id="CA-HALO",
            name="Zuhause",
            password="x",
            type="Halo",
            is_loadbalanced=False,
            firmware_version="v120",
            hardware_version="rev3",
            connectors=[ChargePointConnector("CA-HALO", 1, "Charger")],
            owner_read_only=False,
            ocpp_version=None,
        )
        prev_c1 = {
            1: {
                "session_kwh": 40.82,
                "session_id": "555",
                "start_time": "2026-12-24T18:00:00+00:00",
                "is_charging": "OFF",
            }
        }
        # 1. Offline station with empty connector_statuses -> keeps 40.82 (NO 0.0 spike!)
        offline_status = ChargePointStatus(id="CA-HALO", status="Offline", connector_statuses=[])
        _, conn_off = build_state_payloads(
            cp=cp,
            cp_status=offline_status,
            cp_settings=None,
            connector_settings_map={},
            override_map={},
            schedules=[],
            price_kwh=30.0,
            previous_connector_states=prev_c1,
        )
        self.assertAlmostEqual(conn_off[1]["session_kwh"], 40.82)

        # 2. Available with same session_id and 0.0 kWh -> keeps 40.82
        avail_zero = ChargePointStatus(
            id="CA-HALO",
            status="Online",
            connector_statuses=[
                ChargePointConnectorStatus(
                    charge_point_id="CA-HALO",
                    connector_id=1,
                    total_consumption_kwh=0.0,
                    status="Available",
                    measurements=None,
                    session_id=555,
                    start_time=datetime(2026, 12, 24, 18, 0, tzinfo=timezone.utc),
                )
            ],
        )
        _, conn_av = build_state_payloads(
            cp=cp,
            cp_status=avail_zero,
            cp_settings=None,
            connector_settings_map={},
            override_map={},
            schedules=[],
            price_kwh=30.0,
            previous_connector_states=prev_c1,
        )
        self.assertAlmostEqual(conn_av[1]["session_kwh"], 40.82)

        # 3. Genuine new charging session (new session_id + Charging + 0.0 kWh) -> resets cleanly to 0.0!
        new_sess_status = ChargePointStatus(
            id="CA-HALO",
            status="Online",
            connector_statuses=[
                ChargePointConnectorStatus(
                    charge_point_id="CA-HALO",
                    connector_id=1,
                    total_consumption_kwh=0.0,
                    status="Charging",
                    measurements=[ChargePointMeasurement(phase="L1", current=16.0, voltage=230.0)],
                    session_id=556,
                    start_time=datetime(2026, 12, 25, 16, 0, tzinfo=timezone.utc),
                )
            ],
        )
        aliases = {"9C8BE8DF": "Dienstwagen", "AABB1122": "Privat"}
        history = [
            {"effective_date": "2026-12-01", "price_kwh": 30.0},
            {"effective_date": "2026-12-20", "price_kwh": 25.0},
        ]
        cloud_sessions = [
            # Prior month session (excluded from month_kwh)
            ChargingSession(
                id=500, charge_point_id="CA-HALO", connector_id=1, user_id="U1",
                rfid="9C8BE8DF", rfidDec="1", rfidDecReverse="1", organisationId=None,
                session_type="RFID", total_consumption_kwh=50.0,
                externalTransactionId=None, externalId=None,
                start_time=datetime(2026, 11, 20, 10, 0, tzinfo=timezone.utc),
                end_time=datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc),
            ),
            # Current month session @ 30 ct
            ChargingSession(
                id=554, charge_point_id="CA-HALO", connector_id=1, user_id="U1",
                rfid="9C8BE8DF", rfidDec="1", rfidDecReverse="1", organisationId=None,
                session_type="RFID", total_consumption_kwh=20.0,
                externalTransactionId=None, externalId=None,
                start_time=datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc),
                end_time=datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc),
            ),
            # Latest completed session @ 25 ct (2h 30m = 150 min)
            ChargingSession(
                id=555, charge_point_id="CA-HALO", connector_id=1, user_id="U1",
                rfid="9C8BE8DF", rfidDec="1", rfidDecReverse="1", organisationId=None,
                session_type="RFID", total_consumption_kwh=40.82,
                externalTransactionId=None, externalId=None,
                start_time=datetime(2026, 12, 24, 18, 0, tzinfo=timezone.utc),
                end_time=datetime(2026, 12, 24, 20, 30, tzinfo=timezone.utc),
            ),
            # Active ongoing session
            ChargingSession(
                id=556, charge_point_id="CA-HALO", connector_id=1, user_id="U1",
                rfid="AABB1122", rfidDec="2", rfidDecReverse="2", organisationId=None,
                session_type="RFID", total_consumption_kwh=5.0,
                externalTransactionId=None, externalId=None,
                start_time=datetime(2026, 12, 25, 16, 0, tzinfo=timezone.utc),
                end_time=None,
            ),
        ]

        _, conn_new = build_state_payloads(
            cp=cp,
            cp_status=new_sess_status,
            cp_settings=None,
            connector_settings_map={},
            override_map={},
            schedules=[],
            price_kwh=30.0,
            price_history=history,
            cloud_sessions=cloud_sessions,
            rfid_aliases=aliases,
            previous_connector_states=prev_c1,
        )
        c1 = conn_new[1]
        self.assertEqual(c1["session_kwh"], 0.0)
        self.assertEqual(c1["active_rfid"], "Privat")
        self.assertEqual(c1["last_session_rfid"], "Dienstwagen")
        self.assertAlmostEqual(c1["last_session_kwh"], 40.82)
        self.assertAlmostEqual(c1["last_session_cost_eur"], 10.21)  # 40.82 * 0.25 = 10.205 -> 10.21
        self.assertEqual(c1["last_session_duration_min"], 150)
        self.assertEqual(c1["last_session_end"], "2026-12-24T20:30:00+00:00")

        # Per-RFID monthly aggregation (no double counting of session 556!)
        rfid_entries, rfid_states = build_rfid_month_payloads(
            cloud_sessions=cloud_sessions,
            rfid_aliases=aliases,
            price_kwh=30.0,
            price_history=history,
            connector_states=conn_new,
            now_local=datetime(2026, 12, 25, 16, 30),
        )
        self.assertEqual(rfid_entries, [("9C8BE8DF", "Dienstwagen"), ("AABB1122", "Privat")])
        dw = rfid_states["9c8be8df"]
        self.assertAlmostEqual(dw["month_kwh"], 60.82)  # 20.0 + 40.82 (Nov 50.0 excluded)
        self.assertAlmostEqual(dw["month_cost_eur"], 16.20, places=2)  # round(20*0.30 + 40.82*0.25, 2) = round(16.205, 2)
        self.assertEqual(dw["month_sessions"], 2)
        priv = rfid_states["aabb1122"]
        self.assertAlmostEqual(priv["month_kwh"], 5.0)
        self.assertEqual(priv["month_sessions"], 1)

        # Discovery includes all new active RFID, last-session, and per-RFID monthly sensors
        msgs = dict(build_discovery_messages(cp=cp, rfid_entries=rfid_entries))
        for oid in (
            "homeassistant/sensor/chargeamps_ca-halo/c1_active_rfid/config",
            "homeassistant/sensor/chargeamps_ca-halo/c1_last_session_rfid/config",
            "homeassistant/sensor/chargeamps_ca-halo/c1_last_session_energy/config",
            "homeassistant/sensor/chargeamps_ca-halo/c1_last_session_cost/config",
            "homeassistant/sensor/chargeamps_ca-halo/c1_last_session_duration/config",
            "homeassistant/sensor/chargeamps_ca-halo/c1_last_session_end/config",
            "homeassistant/sensor/chargeamps_ca-halo/rfid_9c8be8df_month_energy/config",
            "homeassistant/sensor/chargeamps_ca-halo/rfid_9c8be8df_month_cost/config",
            "homeassistant/sensor/chargeamps_ca-halo/rfid_9c8be8df_month_sessions/config",
        ):
            self.assertIn(oid, msgs)
        self.assertEqual(
            msgs["homeassistant/sensor/chargeamps_ca-halo/rfid_9c8be8df_month_energy/config"]["state_class"],
            "total_increasing",
        )
        self.assertEqual(
            msgs["homeassistant/sensor/chargeamps_ca-halo/rfid_9c8be8df_month_cost/config"]["state_class"],
            "total",
        )

        # Smart session fetching inside ChargeAmpsMqttBridge caches sessions for 300s
        cfg = ChargeAmpsCfgParser(self.cfg_file)
        key = flask_app.get_or_create_encryption_key(self.env_file)
        cfg.save_connection_config("ev@example.com", "pw", "api-1234", "https://eapi.charge.space", key=key)
        cfg.save_price_kwh("30")
        cfg.save_rfid_alias("9C8BE8DF", "Dienstwagen")

        api_inst = MagicMock()
        api_inst.__aenter__ = AsyncMock(return_value=api_inst)
        api_inst.__aexit__ = AsyncMock(return_value=None)
        api_inst.get_chargepoints = AsyncMock(return_value=[cp])
        api_inst.get_chargepoint_status = AsyncMock(return_value=new_sess_status)
        api_inst.get_chargepoint_settings = AsyncMock(return_value=None)
        api_inst.get_chargepoint_connector_settings = AsyncMock(return_value=None)
        api_inst.get_chargepoint_override_statuses = AsyncMock(return_value=[])
        api_inst.get_chargepoint_schedules = AsyncMock(return_value=[])
        api_inst.get_chargingsessions = AsyncMock(return_value=cloud_sessions)

        bridge = ChargeAmpsMqttBridge(
            flask_app._get_cfg,
            flask_app.get_or_create_encryption_key,
            flask_app._get_telemetry_store,
            MagicMock(return_value=api_inst),
        )
        pub_log: list[tuple[str, str, bool]] = []
        asyncio.run(bridge.poll_and_publish_once(mqtt_publish_fn=lambda t, p, r=False: pub_log.append((t, p, r))))
        self.assertEqual(api_inst.get_chargingsessions.await_count, 1)
        self.assertTrue(any(t == "chargeamps/ca-halo/rfid/9c8be8df/state" for t, _, _ in pub_log))

        # Second poll with unchanged session marker skips redundant get_chargingsessions call
        asyncio.run(bridge.poll_and_publish_once(mqtt_publish_fn=lambda t, p, r=False: pub_log.append((t, p, r))))
        self.assertEqual(api_inst.get_chargingsessions.await_count, 1)

        # force_discovery triggers immediate refresh
        asyncio.run(
            bridge.poll_and_publish_once(
                mqtt_publish_fn=lambda t, p, r=False: pub_log.append((t, p, r)),
                force_discovery=True,
            )
        )
        self.assertEqual(api_inst.get_chargingsessions.await_count, 2)

    def test_mqtt_connector_status_localization_and_language_sync(self):
        expected_de = {
            "Available": "Verfügbar",
            "Preparing": "Vorbereitung",
            "Charging": "Lädt",
            "SuspendedEVSE": "Pausiert (Wallbox)",
            "SuspendedEV": "Pausiert (Fahrzeug)",
            "Finishing": "Wird beendet",
            "Reserved": "Reserviert",
            "Unavailable": "Nicht verfügbar",
            "Faulted": "Störung",
            "Connected": "Verbunden",
            "Disconnected": "Getrennt",
            "Unknown": "Unbekannt",
        }
        expected_en = {
            "Available": "Available",
            "Preparing": "Preparing",
            "Charging": "Charging",
            "SuspendedEVSE": "Suspended (EVSE)",
            "SuspendedEV": "Suspended (EV)",
            "Finishing": "Finishing",
            "Reserved": "Reserved",
            "Unavailable": "Unavailable",
            "Faulted": "Faulted",
            "Connected": "Connected",
            "Disconnected": "Disconnected",
            "Unknown": "Unknown",
        }
        expected_sv = {
            "Available": "Tillgänglig",
            "Preparing": "Förbereder",
            "Charging": "Laddar",
            "SuspendedEVSE": "Pausad (Laddbox)",
            "SuspendedEV": "Pausad (Fordon)",
            "Finishing": "Avslutar",
            "Reserved": "Reserverad",
            "Unavailable": "Otillgänglig",
            "Faulted": "Fel",
            "Connected": "Ansluten",
            "Disconnected": "Frånkopplad",
            "Unknown": "Okänd",
        }
        for raw, de_val in expected_de.items():
            self.assertEqual(translate_connector_status(raw, "de"), de_val)
            self.assertEqual(translate_connector_status(raw, "en"), expected_en[raw])
            self.assertEqual(translate_connector_status(raw, "sv"), expected_sv[raw])
        self.assertEqual(translate_connector_status("CustomFutureState", "de"), "CustomFutureState")
        self.assertEqual(translate_connector_status("", "de"), "Unbekannt")

        cp = ChargePoint(
            id="CA-HALO",
            name="Zuhause",
            password="x",
            type="Halo",
            is_loadbalanced=False,
            firmware_version="v120",
            hardware_version="rev3",
            connectors=[ChargePointConnector("CA-HALO", 1, "Charger")],
            owner_read_only=False,
            ocpp_version=None,
        )
        msgs = dict(build_discovery_messages(cp=cp))
        status_cfg = msgs["homeassistant/sensor/chargeamps_ca-halo/c1_status/config"]
        self.assertEqual(status_cfg["json_attributes_topic"], "chargeamps/ca-halo/connector/1/state")
        self.assertIn("raw_status", status_cfg["json_attributes_template"])

        # CAPI "Connected" maps to localized "Verbunden" + raw_status="Connected" + is_connected="ON"
        capi_status = ChargePointStatus(
            id="CA-HALO",
            status="Online",
            connector_statuses=[
                ChargePointConnectorStatus(
                    charge_point_id="CA-HALO",
                    connector_id=1,
                    total_consumption_kwh=1.0,
                    status="Connected",
                    measurements=None,
                )
            ],
        )
        _, conn_de = build_state_payloads(
            cp=cp,
            cp_status=capi_status,
            cp_settings=None,
            connector_settings_map={},
            override_map={},
            schedules=[],
            price_kwh=30.0,
            lang="de",
        )
        self.assertEqual(conn_de[1]["status"], "Verbunden")
        self.assertEqual(conn_de[1]["raw_status"], "Connected")
        self.assertEqual(conn_de[1]["is_connected"], "ON")

        # poll_and_publish_once respects configured language ("sv")
        cfg = ChargeAmpsCfgParser(self.cfg_file)
        key = flask_app.get_or_create_encryption_key(self.env_file)
        cfg.save_connection_config("ev@example.com", "pw", "api-1234", "https://eapi.charge.space", key=key)
        cfg.save_language("sv")
        api_inst = MagicMock()
        api_inst.__aenter__ = AsyncMock(return_value=api_inst)
        api_inst.__aexit__ = AsyncMock(return_value=None)
        api_inst.get_chargepoints = AsyncMock(return_value=[cp])
        api_inst.get_chargepoint_status = AsyncMock(return_value=capi_status)
        api_inst.get_chargepoint_settings = AsyncMock(return_value=None)
        api_inst.get_chargepoint_connector_settings = AsyncMock(return_value=None)
        api_inst.get_chargepoint_override_statuses = AsyncMock(return_value=[])
        api_inst.get_chargepoint_schedules = AsyncMock(return_value=[])
        api_inst.get_chargingsessions = AsyncMock(return_value=[])

        bridge = ChargeAmpsMqttBridge(
            flask_app._get_cfg,
            flask_app.get_or_create_encryption_key,
            flask_app._get_telemetry_store,
            MagicMock(return_value=api_inst),
        )
        pub_log: list[tuple[str, str, bool]] = []
        asyncio.run(bridge.poll_and_publish_once(mqtt_publish_fn=lambda t, p, r=False: pub_log.append((t, p, r))))
        c1_payload = json.loads(next(p for t, p, _ in pub_log if t == "chargeamps/ca-halo/connector/1/state"))
        self.assertEqual(c1_payload["status"], "Ansluten")
        self.assertEqual(c1_payload["raw_status"], "Connected")

        # POST /api/config/language as admin wakes MQTT bridge immediately
        with patch.object(flask_app.mqtt_bridge, "trigger_sync") as mock_wake:
            r_lang = self.client.post("/api/config/language", json={"language": "en"})
            self.assertEqual(r_lang.status_code, 200)
            mock_wake.assert_called_once()

    def test_mqtt_remote_start_rfid_expand_settings_schedules_and_readonly_isolation(self):
        cfg = ChargeAmpsCfgParser(self.cfg_file)
        key = flask_app.get_or_create_encryption_key(self.env_file)
        cfg.save_connection_config("ev@example.com", "pw", "api-1234", "https://eapi.charge.space", key=key)
        cfg.save_rfid_alias("04A1B2C3", "Skoda Enyaq 85x")
        cfg.save_rfid_alias("04D1E2F3", "Renault Zoe")
        cfg.save_mqtt_config(enabled=True, host="broker.local", key=key)

        cp, cp_settings, c_settings, cp_status, schedules = TestMqttHomeAssistantIntegration._make_sample_hardware(self)
        expanded_cp = ChargePoint(
            id=cp.id,
            name=cp.name,
            password=cp.password,
            type=cp.type,
            is_loadbalanced=cp.is_loadbalanced,
            firmware_version=cp.firmware_version,
            hardware_version=cp.hardware_version,
            connectors=[
                ChargePointConnector(
                    cp.id,
                    1,
                    "Charger",
                    settings=ChargePointConnectorSettings(
                        charge_point_id=cp.id,
                        connector_id=1,
                        mode="On",
                        rfid_lock=True,
                        cable_lock=False,
                        max_current=15.0,
                    ),
                    connector_user_id="USER-99",
                ),
                ChargePointConnector(
                    cp.id,
                    2,
                    "Schuko",
                    settings=ChargePointConnectorSettings(
                        charge_point_id=cp.id,
                        connector_id=2,
                        mode="Off",
                        rfid_lock=False,
                        cable_lock=False,
                        max_current=10.0,
                    ),
                ),
            ],
            owner_read_only=False,
            ocpp_version="1.6",
            settings=ChargePointSettings(
                id=cp.id,
                dimmer="High",
                down_light=False,
                max_current=22.0,
            ),
        )

        api_inst = MagicMock()
        api_inst.__aenter__ = AsyncMock(return_value=api_inst)
        api_inst.__aexit__ = AsyncMock(return_value=None)
        api_inst.get_chargepoints = AsyncMock(return_value=[cp])
        api_inst.get_chargepoint = AsyncMock(return_value=expanded_cp)
        api_inst.get_chargepoint_status = AsyncMock(return_value=cp_status)
        api_inst.get_chargepoint_settings = AsyncMock(return_value=cp_settings)
        api_inst.get_chargepoint_connector_settings = AsyncMock(side_effect=lambda _cp, cid: c_settings[cid])
        api_inst.get_chargepoint_override_statuses = AsyncMock(return_value=[])
        api_inst.get_chargepoint_schedules = AsyncMock(return_value=schedules)
        api_inst.get_chargepoint_schedule = AsyncMock(return_value=schedules[0])
        api_inst.get_chargingsessions = AsyncMock(return_value=[])
        api_inst.remote_start = AsyncMock()
        api_inst.update_schedule = AsyncMock()

        # Guard: none of the B2B / Enterprise / Auth-Register endpoints may be called for private wallboxes
        forbidden_methods = (
            "register_user",
            "get_partner_rfids",
            "create_partner_rfid",
            "get_partner_rfid",
            "revoke_partner_rfid",
            "get_organisations",
            "get_organisation",
            "get_organisation_chargepoints",
            "get_organisation_chargepoint_statuses",
            "get_organisation_chargingsessions",
            "get_organisation_users",
            "create_organisation_user",
            "get_organisation_user",
            "get_organisation_partner",
            "get_organisation_rfids",
            "create_organisation_rfid",
            "get_organisation_rfid",
            "revoke_organisation_rfid",
        )
        for m_name in forbidden_methods:
            setattr(api_inst, m_name, AsyncMock(side_effect=AssertionError(f"Unexpected enterprise call: {m_name}")))

        published: list[tuple[str, str, bool]] = []
        pub = lambda t, p, r=False: published.append((t, p, r))

        bridge = ChargeAmpsMqttBridge(
            flask_app._get_cfg,
            flask_app.get_or_create_encryption_key,
            flask_app._get_telemetry_store,
            MagicMock(return_value=api_inst),
        )

        # Poll 1: learns installationCurrent via dedicated /settings endpoints
        res1 = asyncio.run(bridge.poll_and_publish_once(mqtt_publish_fn=pub))
        self.assertTrue(res1["ok"])
        self.assertEqual(api_inst.get_chargepoint_settings.await_count, 1)
        self.assertEqual(api_inst.get_chargepoint_connector_settings.await_count, 2)
        self.assertEqual(api_inst.get_chargepoint.await_count, 0)

        disc_map = {t: json.loads(p) for t, p, _ in published if t.startswith("homeassistant/")}
        # Remote Start RFID select options include None + aliases
        rfid_sel = disc_map["homeassistant/select/chargeamps_ca-12345/remote_start_rfid/config"]
        self.assertIn("None", rfid_sel["options"])
        self.assertIn("Skoda Enyaq 85x", rfid_sel["options"])
        self.assertIn("Renault Zoe", rfid_sel["options"])

        # Diagnostic sensors present
        self.assertIn("homeassistant/sensor/chargeamps_ca-12345/ocpp_version/config", disc_map)
        self.assertIn("homeassistant/binary_sensor/chargeamps_ca-12345/owner_read_only/config", disc_map)
        # No connector_user_id on sample hardware (None)
        self.assertNotIn("homeassistant/sensor/chargeamps_ca-12345/c1_connector_user_id/config", disc_map)

        # CAPI schedule switch discovered and state published
        sched_id = int(schedules[0].id)
        sched_disc = disc_map[f"homeassistant/switch/chargeamps_ca-12345/schedule_{sched_id}/config"]
        self.assertEqual(sched_disc["command_topic"], f"chargeamps/ca-12345/set/schedule/{sched_id}")
        sched_states = [json.loads(p) for t, p, r in published if t == f"chargeamps/ca-12345/schedule/{sched_id}/state" and r]
        self.assertTrue(sched_states)
        self.assertEqual(sched_states[-1]["active"], "ON")

        # Poll 2: uses single expand=settings call instead of 3 /settings calls, keeping installationCurrent
        api_inst.get_chargepoint_settings.reset_mock()
        api_inst.get_chargepoint_connector_settings.reset_mock()
        published.clear()
        res2 = asyncio.run(bridge.poll_and_publish_once(mqtt_publish_fn=pub))
        self.assertTrue(res2["ok"])
        api_inst.get_chargepoint.assert_awaited_once_with(cp.id, expand="settings")
        self.assertEqual(api_inst.get_chargepoint_settings.await_count, 0)
        self.assertEqual(api_inst.get_chargepoint_connector_settings.await_count, 0)
        st2 = json.loads(next(p for t, p, _ in published if t == "chargeamps/ca-12345/state"))
        self.assertEqual(st2["dimmer"], "High")
        self.assertEqual(st2["down_light"], "OFF")
        self.assertEqual(st2["max_current"], 22.0)
        self.assertEqual(st2["installation_current"], 32)
        c1_st2 = json.loads(next(p for t, p, _ in published if t == "chargeamps/ca-12345/connector/1/state"))
        self.assertEqual(c1_st2["max_current"], 15.0)
        self.assertEqual(c1_st2["installation_current"], 32)

        # Poll 3: transient expand=settings error falls back gracefully to /settings
        api_inst.get_chargepoint = AsyncMock(side_effect=ClientConnectionError("expand failed"))
        api_inst.get_chargepoint_settings.reset_mock()
        api_inst.get_chargepoint_connector_settings.reset_mock()
        res3 = asyncio.run(bridge.poll_and_publish_once(mqtt_publish_fn=pub))
        self.assertTrue(res3["ok"])
        self.assertEqual(api_inst.get_chargepoint_settings.await_count, 1)
        self.assertEqual(api_inst.get_chargepoint_connector_settings.await_count, 2)

        # Remote Start RFID selection via alias + PRESS uses 4-byte Hex StartAuth
        published.clear()
        self.assertTrue(asyncio.run(bridge.handle_command_async("chargeamps/ca-12345/set/remote_start_rfid", "Skoda Enyaq 85x", mqtt_publish_fn=pub)))
        st_rfid = json.loads(next(p for t, p, r in published if t == "chargeamps/ca-12345/state" and r))
        self.assertEqual(st_rfid["remote_start_rfid"], "Skoda Enyaq 85x")

        self.assertTrue(asyncio.run(bridge.handle_command_async("chargeamps/ca-12345/set/connector/1/remote_start", "PRESS", mqtt_publish_fn=pub)))
        sent_auth = api_inst.remote_start.call_args.args[2]
        self.assertEqual(sent_auth.rfid, "04A1B2C3")
        self.assertEqual(sent_auth.rfid_format, "Hex")
        self.assertEqual(sent_auth.rfid_length, 4)

        # Direct RFID payload override (7-byte Hex)
        self.assertTrue(asyncio.run(bridge.handle_command_async("chargeamps/ca-12345/set/connector/1/remote_start", "04a1b2c3d4e5f6", mqtt_publish_fn=pub)))
        sent_auth2 = api_inst.remote_start.call_args.args[2]
        self.assertEqual(sent_auth2.rfid, "04A1B2C3D4E5F6")
        self.assertEqual(sent_auth2.rfid_format, "Hex")
        self.assertEqual(sent_auth2.rfid_length, 7)

        # Decimal RFID fallback
        self.assertTrue(asyncio.run(bridge.handle_command_async("chargeamps/ca-12345/set/connector/1/remote_start", "1234567", mqtt_publish_fn=pub)))
        sent_auth_dec = api_inst.remote_start.call_args.args[2]
        self.assertEqual(sent_auth_dec.rfid, "1234567")
        self.assertEqual(sent_auth_dec.rfid_format, "Dec")
        self.assertEqual(sent_auth_dec.rfid_length, 7)

        # Reset selection to None -> empty StartAuth
        self.assertTrue(asyncio.run(bridge.handle_command_async("chargeamps/ca-12345/set/remote_start_rfid", "None", mqtt_publish_fn=pub)))
        self.assertTrue(asyncio.run(bridge.handle_command_async("chargeamps/ca-12345/set/connector/1/remote_start", "PRESS", mqtt_publish_fn=pub)))
        sent_auth_empty = api_inst.remote_start.call_args.args[2]
        self.assertEqual(sent_auth_empty.rfid, "")
        self.assertEqual(sent_auth_empty.rfid_length, 0)

        # CAPI Schedule toggle OFF + invalid payload rejected
        published.clear()
        self.assertFalse(asyncio.run(bridge.handle_command_async(f"chargeamps/ca-12345/set/schedule/{sched_id}", "maybe", mqtt_publish_fn=pub)))
        self.assertTrue(asyncio.run(bridge.handle_command_async(f"chargeamps/ca-12345/set/schedule/{sched_id}", "OFF", mqtt_publish_fn=pub)))
        updated_sched = api_inst.update_schedule.call_args.args[1]
        self.assertFalse(updated_sched.active)
        self.assertEqual(updated_sched.name, schedules[0].name)
        sc_pub = json.loads(next(p for t, p, r in published if t == f"chargeamps/ca-12345/schedule/{sched_id}/state" and r))
        self.assertEqual(sc_pub["active"], "OFF")

        # Diagnostic connector_user_id emitted when present, and owner_read_only hides & blocks all writes
        ro_cp = ChargePoint(
            id="CA-RO",
            name="Shared Garage",
            password="x",
            type="Aura",
            is_loadbalanced=True,
            firmware_version="2.0",
            hardware_version="1.0",
            connectors=[ChargePointConnector("CA-RO", 1, "Charger", connector_user_id="USR-SHARED")],
            owner_read_only=True,
            ocpp_version="1.6",
        )
        ro_disc = dict(build_discovery_messages(cp=ro_cp, cp_settings=cp_settings, schedules=schedules))
        self.assertIn("homeassistant/sensor/chargeamps_ca-ro/c1_connector_user_id/config", ro_disc)
        self.assertIn("homeassistant/sensor/chargeamps_ca-ro/ocpp_version/config", ro_disc)
        self.assertIn("homeassistant/binary_sensor/chargeamps_ca-ro/owner_read_only/config", ro_disc)
        for t in ro_disc:
            comp = t.split("/")[1]
            self.assertNotIn(comp, {"light", "switch", "select", "number", "button"}, f"Writable entity leaked on read-only CP: {t}")

        ro_api = MagicMock()
        ro_api.__aenter__ = AsyncMock(return_value=ro_api)
        ro_api.__aexit__ = AsyncMock(return_value=None)
        ro_api.get_chargepoints = AsyncMock(return_value=[ro_cp])
        ro_api.get_chargepoint_status = AsyncMock(return_value=None)
        ro_api.get_chargepoint_settings = AsyncMock(return_value=None)
        ro_api.get_chargepoint_connector_settings = AsyncMock(return_value=None)
        ro_api.get_chargepoint_override_statuses = AsyncMock(return_value=[])
        ro_api.get_chargepoint_schedules = AsyncMock(return_value=schedules)
        ro_api.get_chargingsessions = AsyncMock(return_value=[])
        ro_api.set_chargepoint_settings = AsyncMock()
        ro_bridge = ChargeAmpsMqttBridge(
            flask_app._get_cfg,
            flask_app.get_or_create_encryption_key,
            flask_app._get_telemetry_store,
            MagicMock(return_value=ro_api),
        )
        asyncio.run(ro_bridge.poll_and_publish_once(mqtt_publish_fn=pub))
        self.assertFalse(asyncio.run(ro_bridge.handle_command_async("chargeamps/ca-ro/set/downlight", "OFF", mqtt_publish_fn=pub)))
        self.assertFalse(asyncio.run(ro_bridge.handle_command_async("chargeamps/ca-ro/set/schedule/7", "OFF", mqtt_publish_fn=pub)))
        ro_api.set_chargepoint_settings.assert_not_awaited()

        # Verify web API endpoints also never invoke enterprise/partner/register methods on private wallbox
        api_inst.get_registered_rfid_tags = AsyncMock(return_value=["04A1B2C3"])
        with patch.object(flask_app, "Client", MagicMock(return_value=api_inst)):
            self.assertEqual(self.client.get("/api/status").status_code, 200)
            self.assertEqual(self.client.get("/api/metadata").status_code, 200)
        for m_name in forbidden_methods:
            getattr(api_inst, m_name).assert_not_awaited()

    def test_organisations_opt_in_isolation_api_and_admin_management(self):
        cfg = ChargeAmpsCfgParser(self.cfg_file)
        key = flask_app.get_or_create_encryption_key(self.env_file)
        cfg.save_connection_config("fleet@example.com", "pw", "api-1234", "https://eapi.charge.space", key=key)
        cfg.save_price_kwh("30.0")

        # 1. Config persistence & ORG_ENABLED kill switch / env default
        self.assertEqual(cfg.get_organisations_config(), {"enabled": False, "env_forced_off": False})
        with patch.dict(os.environ, {"ORG_ENABLED": "true"}):
            self.assertEqual(cfg.get_organisations_config(), {"enabled": True, "env_forced_off": False})
        cfg.save_organisations_config(True)
        self.assertTrue(cfg.get_organisations_config()["enabled"])
        with patch.dict(os.environ, {"ORG_ENABLED": "false"}):
            self.assertEqual(cfg.get_organisations_config(), {"enabled": False, "env_forced_off": True})
        cfg.save_organisations_config(False)
        self.assertFalse(cfg.get_organisations_config()["enabled"])

        # Prepare mocked Client with both private and org responses
        org_cp = ChargePoint(
            id="CP-ORG-1",
            name="Depot 1",
            password="p",
            type="Aura",
            is_loadbalanced=True,
            firmware_version="2.0",
            hardware_version="1.0",
            connectors=[ChargePointConnector("CP-ORG-1", 1, "Charger"), ChargePointConnector("CP-ORG-1", 2, "Charger")],
        )
        org_status = ChargePointStatus(
            id="CP-ORG-1",
            status="Online",
            connector_statuses=[
                ChargePointConnectorStatus(
                    charge_point_id="CP-ORG-1",
                    connector_id=1,
                    total_consumption_kwh=12.0,
                    status="Charging",
                    measurements=[ChargePointMeasurement("L1", 16.0, 230.0)],
                    start_time=datetime(2025, 6, 10, 10, 0, tzinfo=timezone.utc),
                )
            ],
        )
        org_sess = ChargingSession(
            id=501,
            charge_point_id="CP-ORG-1",
            connector_id=1,
            user_id="usr-1",
            rfid="AABBCCDD",
            rfidDec="123",
            rfidDecReverse="321",
            organisationId="org-1",
            session_type="ThreePhase",
            total_consumption_kwh=20.0,
            externalTransactionId=None,
            externalId=None,
            start_time=datetime(2025, 6, 10, 10, 0, tzinfo=timezone.utc),
            end_time=datetime(2025, 6, 10, 12, 0, tzinfo=timezone.utc),
        )
        priv_cp = ChargePoint(
            id="CP-PRIV",
            name="Home",
            password="p",
            type="Halo",
            is_loadbalanced=False,
            firmware_version="1.0",
            hardware_version="1.0",
            connectors=[ChargePointConnector("CP-PRIV", 1, "Charger")],
        )
        org_user = ChargeAmpsUser(
            id="usr-1",
            firstName="Eve",
            lastName="Fleet",
            email="eve@example.com",
            mobile="+49123",
            rfidTags=[RFIDTag(True, "AABBCCDD", "1", "1")],
            userStatus="Valid",
        )
        org_rfid = RFIDTag(True, "AABBCCDD", "123", "321")
        org_partner = ChargePointPartner(7, "Partner AG", "Fleet partner", "p@example.com", "+49999")

        mock_api = MagicMock()
        mock_api.__aenter__ = AsyncMock(return_value=mock_api)
        mock_api.__aexit__ = AsyncMock(return_value=None)
        mock_api.get_chargepoints = AsyncMock(return_value=[priv_cp])
        mock_api.get_chargepoint_status = AsyncMock(return_value=ChargePointStatus("CP-PRIV", "Online", []))
        mock_api.get_registered_rfid_tags = AsyncMock(return_value=[])
        mock_api.get_chargingsessions = AsyncMock(return_value=[])
        mock_api.get_organisations = AsyncMock(return_value=[Organisation("org-1", "Acme Fleet", "Test fleet")])
        mock_api.get_organisation = AsyncMock(return_value=Organisation("org-1", "Acme Fleet", "Test fleet"))
        mock_api.get_organisation_chargepoints = AsyncMock(return_value=[org_cp])
        mock_api.get_organisation_chargepoint_statuses = AsyncMock(return_value=[org_status])
        mock_api.get_organisation_chargingsessions = AsyncMock(return_value=[org_sess])
        mock_api.get_organisation_users = AsyncMock(return_value=[org_user])
        mock_api.get_organisation_rfids = AsyncMock(return_value=[org_rfid])
        mock_api.get_organisation_partner = AsyncMock(return_value=org_partner)
        mock_api.create_organisation_rfid = AsyncMock(return_value=RFIDTag(True, "04A1B2C3", "111", "222"))
        mock_api.revoke_organisation_rfid = AsyncMock(return_value=None)
        mock_api.create_organisation_user = AsyncMock(return_value=org_user)

        with patch.object(flask_app, "Client", MagicMock(return_value=mock_api)):
            # 2. Private wallbox isolation while Organisations mode is OFF (default)
            r_home = self.client.get("/")
            self.assertEqual(r_home.status_code, 200)
            self.assertIn(b'"enabled": false', r_home.data)
            self.assertEqual(self.client.get("/api/organisations").status_code, 403)
            self.assertEqual(self.client.get("/api/metadata?organisation_id=org-1").status_code, 403)
            self.assertEqual(self.client.get("/api/status?organisation_id=org-1").status_code, 403)
            self.assertEqual(
                self.client.post("/api/sessions", json={"organisation_id": "org-1", "start_date": "2025-06-01", "end_date": "2025-06-30"}).status_code,
                403,
            )
            self.assertEqual(
                self.client.post("/api/export", json={"organisation_id": "org-1", "start_date": "2025-06-01", "end_date": "2025-06-30"}).status_code,
                403,
            )
            self.assertEqual(self.client.get("/api/organisations/org-1/overview").status_code, 403)
            self.assertEqual(self.client.post("/api/organisations/org-1/rfids", json={"rfid": "04A1B2C3"}).status_code, 403)
            self.assertEqual(self.client.put("/api/organisations/org-1/rfids/AABBCCDD/revoke").status_code, 403)
            self.assertEqual(
                self.client.post("/api/organisations/org-1/users", json={"first_name": "A", "last_name": "B", "email": "a@b.de"}).status_code,
                403,
            )
            mock_api.get_organisations.assert_not_awaited()
            mock_api.get_organisation_chargepoints.assert_not_awaited()

            # Private endpoints keep working untouched
            self.assertEqual(self.client.get("/api/metadata").status_code, 200)
            self.assertEqual(self.client.get("/api/status").status_code, 200)

            # 3. Admin enables Organisations mode
            self.assertEqual(self.client.get("/api/config/organisations").get_json()["organisations"]["enabled"], False)
            r_enable = self.client.post("/api/config/organisations", json={"enabled": True})
            self.assertEqual(r_enable.status_code, 200)
            self.assertTrue(r_enable.get_json()["organisations"]["enabled"])

            # Invalid org ID rejected cleanly
            self.assertEqual(self.client.get("/api/metadata?organisation_id=bad!id").status_code, 400)
            self.assertEqual(self.client.get("/api/status?organisation_id=bad!id").status_code, 400)
            self.assertEqual(
                self.client.post("/api/sessions", json={"organisation_id": "bad!id", "start_date": "2025-06-01", "end_date": "2025-06-30"}).status_code,
                400,
            )

            # List organisations, metadata, live status
            r_orgs = self.client.get("/api/organisations")
            self.assertEqual(r_orgs.status_code, 200)
            self.assertEqual(r_orgs.get_json()["organisations"][0]["name"], "Acme Fleet")

            r_meta = self.client.get("/api/metadata?organisation_id=org-1")
            self.assertEqual(r_meta.status_code, 200)
            self.assertEqual(r_meta.get_json()["chargepoints"][0]["id"], "CP-ORG-1")
            self.assertEqual(r_meta.get_json()["tags"], ["AABBCCDD"])

            r_st = self.client.get("/api/status?organisation_id=org-1")
            self.assertEqual(r_st.status_code, 200)
            self.assertEqual(r_st.get_json()["stations"][0]["status"], "Online")
            self.assertGreater(r_st.get_json()["stations"][0]["total_power_kw"], 3.0)

            # Sessions & Exports: fleet-wide + station/connector filtered
            r_sess = self.client.post(
                "/api/sessions",
                json={
                    "organisation_id": "org-1",
                    "charge_point_id": "all",
                    "start_date": "2025-06-01",
                    "end_date": "2025-06-30",
                    "rfid": "AABBCCDD",
                },
            )
            self.assertEqual(r_sess.status_code, 200)
            self.assertEqual(r_sess.get_json()["count"], 1)

            r_sess_filt = self.client.post(
                "/api/sessions",
                json={
                    "organisation_id": "org-1",
                    "charge_point_id": "CP-ORG-1",
                    "connector_id": "1",
                    "start_date": "2025-06-01",
                    "end_date": "2025-06-30",
                },
            )
            self.assertEqual(r_sess_filt.status_code, 200)
            self.assertEqual(r_sess_filt.get_json()["count"], 1)
            self.assertEqual(
                self.client.post(
                    "/api/sessions",
                    json={"organisation_id": "org-1", "connector_id": "bad", "start_date": "2025-06-01", "end_date": "2025-06-30"},
                ).status_code,
                400,
            )

            for exp_path in ("/api/export", "/api/export/pdf", "/api/export/csv"):
                r_exp = self.client.post(
                    exp_path,
                    json={
                        "organisation_id": "org-1",
                        "charge_point_id": "all",
                        "start_date": "2025-06-01",
                        "end_date": "2025-06-30",
                        "price_kwh": "30",
                    },
                )
                self.assertEqual(r_exp.status_code, 200, exp_path)

            # Admin overview, RFID create/revoke, User create + validation
            r_ov = self.client.get("/api/organisations/org-1/overview")
            self.assertEqual(r_ov.status_code, 200)
            ov_data = r_ov.get_json()
            self.assertEqual(ov_data["counts"]["stations"], 1)
            self.assertEqual(ov_data["counts"]["online"], 1)
            self.assertEqual(ov_data["counts"]["users"], 1)
            self.assertEqual(ov_data["counts"]["active_rfids"], 1)
            self.assertEqual(ov_data["partner"]["name"], "Partner AG")

            # RFID validation & create
            self.assertEqual(self.client.post("/api/organisations/org-1/rfids", json={"rfid": "bad!!"}).status_code, 400)
            self.assertEqual(
                self.client.post("/api/organisations/org-1/rfids", json={"rfid": "04A1B2C3", "rfid_format": "Octal"}).status_code,
                400,
            )
            r_rfid = self.client.post(
                "/api/organisations/org-1/rfids",
                json={"rfid": "04a1b2c3", "rfid_format": "Hex"},
            )
            self.assertEqual(r_rfid.status_code, 201)
            sent_tag = mock_api.create_organisation_rfid.call_args.args[1]
            self.assertEqual(sent_tag.rfid, "04A1B2C3")
            self.assertEqual(sent_tag.rfid_length, 4)

            # RFID revoke validation & success
            self.assertEqual(self.client.put("/api/organisations/org-1/rfids/bad!/revoke").status_code, 400)
            r_rev = self.client.put("/api/organisations/org-1/rfids/AABBCCDD/revoke")
            self.assertEqual(r_rev.status_code, 200)
            mock_api.revoke_organisation_rfid.assert_awaited_once_with("org-1", "AABBCCDD")

            # User validation & create
            self.assertEqual(
                self.client.post("/api/organisations/org-1/users", json={"first_name": "A"}).status_code,
                400,
            )
            r_usr = self.client.post(
                "/api/organisations/org-1/users",
                json={"first_name": "Max", "last_name": "Fleet", "email": "max@example.com", "mobile": "+49111"},
            )
            self.assertEqual(r_usr.status_code, 201)
            mock_api.create_organisation_user.assert_awaited_once()

            # 4. Standard `user` role can list/query orgs when enabled, cannot toggle config or mutate orgs
            store = flask_app._get_user_store()
            store.create_user("viewer", "ViewerPass123!", role="user")
            self.client.post("/api/auth/logout")
            r_login = self.client.post("/api/auth/login", json={"username": "viewer", "password": "ViewerPass123!"})
            self.assertEqual(r_login.status_code, 200)
            self.assertEqual(self.client.get("/api/organisations").status_code, 200)
            self.assertEqual(self.client.post("/api/config/organisations", json={"enabled": False}).status_code, 403)
            self.assertEqual(self.client.get("/api/organisations/org-1/overview").status_code, 403)
            self.assertEqual(self.client.post("/api/organisations/org-1/rfids", json={"rfid": "04A1B2C3"}).status_code, 403)
            self.assertEqual(self.client.put("/api/organisations/org-1/rfids/AABBCCDD/revoke").status_code, 403)
            self.assertEqual(
                self.client.post("/api/organisations/org-1/users", json={"first_name": "A", "last_name": "B", "email": "a@b.de"}).status_code,
                403,
            )

    def test_mqtt_instant_price_publish_without_cloud_wait(self):
        cfg = ChargeAmpsCfgParser(self.cfg_file)
        key = flask_app.get_or_create_encryption_key(self.env_file)
        cfg.save_connection_config("ev@example.com", "pw", "api-1234", "https://eapi.charge.space", key=key)
        cfg.save_price_kwh("28.0")
        cfg.save_rfid_alias("04A1B2C3", "Enyaq")
        cfg.save_mqtt_config(enabled=True, host="broker.local", key=key)

        cp, cp_settings, c_settings, cp_status, schedules = TestMqttHomeAssistantIntegration._make_sample_hardware(self)
        now_utc = datetime.now(timezone.utc)
        month_sess = ChargingSession(
            id=801,
            charge_point_id=cp.id,
            connector_id=1,
            user_id="u1",
            rfid="04A1B2C3",
            rfidDec="1",
            rfidDecReverse="1",
            organisationId=None,
            session_type="ThreePhase",
            total_consumption_kwh=10.0,
            externalTransactionId=None,
            externalId=None,
            start_time=now_utc - timedelta(hours=2),
            end_time=now_utc - timedelta(hours=1),
        )

        api_inst = MagicMock()
        api_inst.__aenter__ = AsyncMock(return_value=api_inst)
        api_inst.__aexit__ = AsyncMock(return_value=None)
        api_inst.get_chargepoints = AsyncMock(return_value=[cp])
        api_inst.get_chargepoint_status = AsyncMock(return_value=cp_status)
        api_inst.get_chargepoint_settings = AsyncMock(return_value=cp_settings)
        api_inst.get_chargepoint_connector_settings = AsyncMock(side_effect=lambda _cp, cid: c_settings[cid])
        api_inst.get_chargepoint_override_statuses = AsyncMock(return_value=[])
        api_inst.get_chargepoint_schedules = AsyncMock(return_value=schedules)
        api_inst.get_chargingsessions = AsyncMock(return_value=[month_sess])

        bridge = ChargeAmpsMqttBridge(
            flask_app._get_cfg,
            flask_app.get_or_create_encryption_key,
            flask_app._get_telemetry_store,
            MagicMock(return_value=api_inst),
        )
        # Disconnected without publish override -> safe no-op returning 0
        self.assertEqual(bridge.publish_price_update(), 0)

        published: list[tuple[str, str, bool]] = []
        pub = lambda t, p, r=False: published.append((t, p, r))
        asyncio.run(bridge.poll_and_publish_once(mqtt_publish_fn=pub))

        # Reset API call counters and update price -> immediate retained MQTT publish with 0 Cloud calls
        api_inst.get_chargepoints.reset_mock()
        api_inst.get_chargepoint_status.reset_mock()
        published.clear()
        cfg.save_price_kwh("34.5")
        updated = bridge.publish_price_update(mqtt_publish_fn=pub)
        self.assertEqual(updated, 1)
        self.assertEqual(api_inst.get_chargepoints.await_count, 0)
        self.assertEqual(api_inst.get_chargepoint_status.await_count, 0)

        st_pub = json.loads(next(p for t, p, r in published if t == "chargeamps/ca-12345/state" and r))
        self.assertAlmostEqual(st_pub["price_eur_kwh"], 0.345)
        c1_pub = json.loads(next(p for t, p, r in published if t == "chargeamps/ca-12345/connector/1/state" and r))
        self.assertAlmostEqual(c1_pub["session_cost_eur"], round(c1_pub["session_kwh"] * 0.345, 2))
        rfid_pub = json.loads(next(p for t, p, r in published if t == "chargeamps/ca-12345/rfid/04a1b2c3/state" and r))
        self.assertAlmostEqual(rfid_pub["month_cost_eur"], 3.45)

        # Verify all price/tariff API routes trigger instant MQTT publish
        with patch.object(flask_app.mqtt_bridge, "publish_price_update") as mock_pub:
            self.assertEqual(self.client.post("/api/config/price", json={"price_kwh": "31.0"}).status_code, 200)
            self.assertEqual(
                self.client.post("/api/config/price-history", json={"effective_date": "2026-01-01", "price_kwh": "29.0"}).status_code,
                200,
            )
            self.assertEqual(self.client.delete("/api/config/price-history/2026-01-01").status_code, 200)
            self.assertEqual(mock_pub.call_count, 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
