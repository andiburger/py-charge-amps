import configparser
from datetime import datetime, timezone
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, mock_open, patch

import xml.etree.ElementTree as ET
import zipfile

import app as flask_app
from chargeampscfgparser import ChargeAmpsCfgParser, DEFAULT_BASE_URL
from chargeampsclient import Client
from chargeampsdata import ChargePoint, ChargePointConnector, ChargingSession
from utils.cfg_file_generator import prompt_cfg_interactive
from utils.utils import decrypt, generate_key, get_or_create_encryption_key
from xlsxresultwriter import XlsxResult


class TestCfgFileGenerator(unittest.TestCase):

    @patch("builtins.input")
    @patch("getpass.getpass")
    @patch("utils.cfg_file_generator.encrypt")
    @patch("utils.cfg_file_generator.get_or_create_encryption_key")
    @patch("builtins.open", new_callable=mock_open)
    def test_prompt_cfg_interactive(
        self, mock_file, mock_get_key, mock_encrypt, mock_getpass, mock_input
    ):
        mock_input.side_effect = [
            "test@example.com",  # email
            "",                  # baseUrl -> default
            "27,43",             # price per kWh with comma
            "test_cfg.ini",      # file path
        ]
        mock_getpass.side_effect = [
            "supersecret",
            "apikey123",
        ]

        mock_get_key.return_value = b"fakekey"
        mock_encrypt.side_effect = lambda val, key: f"ENCRYPTED({val})"

        prompt_cfg_interactive()

        handle = mock_file()
        written_content = "".join(
            call.args[0] for call in handle.write.call_args_list
        )
        config = configparser.ConfigParser()
        config.optionxform = str
        config.read_string(written_content)

        self.assertEqual(config["USERDATA"]["email"], "ENCRYPTED(test@example.com)")
        self.assertEqual(config["USERDATA"]["password"], "ENCRYPTED(supersecret)")
        self.assertEqual(config["USERDATA"]["apiKey"], "ENCRYPTED(apikey123)")
        self.assertEqual(config["GENERAL"]["baseUrl"], DEFAULT_BASE_URL)
        self.assertEqual(config["GENERAL"]["pricekWh"], "27.43")


class TestDecoupledConfiguration(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.cfg_path = os.path.join(self.tmpdir.name, "cfg.ini")
        self.key = generate_key()

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_price_saved_independently_without_credentials(self):
        cfg = ChargeAmpsCfgParser(self.cfg_path)
        saved = cfg.save_price_kwh("28,95")
        self.assertAlmostEqual(saved, 28.95)

        reloaded = ChargeAmpsCfgParser(self.cfg_path)
        self.assertAlmostEqual(reloaded.get_price_kwh(), 28.95)
        conn = reloaded.get_connection_config(self.key)
        self.assertFalse(conn["is_configured"])

    def test_connection_and_price_do_not_overwrite_each_other(self):
        cfg = ChargeAmpsCfgParser(self.cfg_path)
        cfg.save_price_kwh(31.5)

        # Save connection -> price must stay 31.5
        cfg.save_connection_config(
            email="user@example.com",
            password="secret-password",
            api_key="my-api-token-9999",
            base_url="https://eapi.charge.space",
            key=self.key,
        )

        reloaded = ChargeAmpsCfgParser(self.cfg_path)
        self.assertAlmostEqual(reloaded.get_price_kwh(), 31.5)
        conn = reloaded.get_connection_config(self.key)
        self.assertTrue(conn["is_configured"])
        self.assertEqual(conn["email"], "user@example.com")
        self.assertEqual(conn["password"], "secret-password")
        self.assertEqual(conn["api_key"], "my-api-token-9999")

        # Update price -> connection credentials must remain intact
        reloaded.save_price_kwh("24,10")
        after_price = ChargeAmpsCfgParser(self.cfg_path)
        self.assertAlmostEqual(after_price.get_price_kwh(), 24.10)
        conn2 = after_price.get_connection_config(self.key)
        self.assertEqual(conn2["password"], "secret-password")
        self.assertEqual(conn2["api_key"], "my-api-token-9999")

        # Partial connection update (empty password/api_key keeps existing secrets)
        after_price.save_connection_config(
            email="new@example.com",
            password="",
            api_key="",
            base_url="https://custom.charge.space",
            key=self.key,
        )
        after_partial = ChargeAmpsCfgParser(self.cfg_path)
        conn3 = after_partial.get_connection_config(self.key)
        self.assertEqual(conn3["email"], "new@example.com")
        self.assertEqual(conn3["password"], "secret-password")
        self.assertEqual(conn3["api_key"], "my-api-token-9999")
        self.assertEqual(conn3["base_url"], "https://custom.charge.space")
        self.assertAlmostEqual(after_partial.get_price_kwh(), 24.10)


class TestXlsxExport(unittest.TestCase):

    def test_xlsx_sum_formula_includes_all_rows_and_handles_tz(self):
        sessions = [
            ChargingSession(
                id=i,
                charge_point_id="CP1",
                connector_id=1,
                user_id="U1",
                rfid="AABBCCDD",
                rfidDec="1",
                rfidDecReverse="1",
                organisationId=None,
                session_type="RFID",
                total_consumption_kwh=10.0 * i,
                externalTransactionId=None,
                externalId=None,
                start_time=datetime(2025, 5, i, 8, 0, tzinfo=timezone.utc),
                end_time=datetime(2025, 5, i, 10, 0, tzinfo=timezone.utc),
            )
            for i in (1, 2, 3)
        ]
        xlsx_io = XlsxResult().gen_output_file(sessions, "30,0")
        with zipfile.ZipFile(xlsx_io, "r") as zf:
            sheet_xml = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")

        root = ET.fromstring(sheet_xml)
        ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
        formulas = {
            cell.attrib["r"]: cell.find("s:f", ns).text
            for cell in root.findall(".//s:c", ns)
            if cell.find("s:f", ns) is not None
        }

        # 3 sessions in rows 2, 3, 4; summary in row 5 must sum E2:E4 and G2:G4
        self.assertEqual(formulas.get("E5"), "SUM(E2:E4)")
        self.assertEqual(formulas.get("G5"), "SUM(G2:G4)")
        self.assertEqual(formulas.get("G2"), "E2*F2/100")
        self.assertEqual(formulas.get("G4"), "E4*F4/100")


class TestFlaskEndpoints(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.env_file = os.path.join(self.tmpdir.name, ".env")
        self.cfg_file = os.path.join(self.tmpdir.name, "cfg.ini")
        self.env_patcher = patch.dict(
            os.environ,
            {"ENV_PATH": self.env_file, "CFG_PATH": self.cfg_file},
        )
        self.env_patcher.start()
        os.environ.pop("EMAIL_ENCRYPTION_KEY", None)
        flask_app.app.config["TESTING"] = True
        self.client = flask_app.app.test_client()

    def tearDown(self):
        self.env_patcher.stop()
        self.tmpdir.cleanup()

    def test_pages_render(self):
        res_home = self.client.get("/")
        self.assertEqual(res_home.status_code, 200)
        self.assertIn("Strompreis", res_home.get_data(as_text=True))

        res_cfg = self.client.get("/config")
        self.assertEqual(res_cfg.status_code, 200)
        self.assertIn("Verbindung", res_cfg.get_data(as_text=True))

    def test_api_price_and_connection_endpoints_are_independent(self):
        # 1. Set price alone
        r1 = self.client.post("/api/config/price", json={"price_kwh": "29,50"})
        self.assertEqual(r1.status_code, 200)
        self.assertAlmostEqual(r1.get_json()["price_kwh"], 29.50)

        # 2. Save connection
        r2 = self.client.post(
            "/api/config/connection",
            json={
                "email": "ev@example.com",
                "password": "pw123",
                "api_key": "tok_abcdef1234",
                "base_url": "https://eapi.charge.space",
            },
        )
        self.assertEqual(r2.status_code, 200)
        self.assertTrue(r2.get_json()["connection"]["is_configured"])

        # 3. Verify GET /api/config still has price 29.50 and never leaks raw secrets
        r3 = self.client.get("/api/config")
        payload = r3.get_json()
        self.assertAlmostEqual(payload["pricing"]["price_kwh"], 29.50)
        self.assertEqual(payload["connection"]["email"], "ev@example.com")
        self.assertNotIn("password", payload["connection"])
        self.assertNotIn("api_key", payload["connection"])

    @patch("app.Client")
    def test_sessions_and_export_endpoints(self, mock_client_cls):
        self.client.post(
            "/api/config/connection",
            json={
                "email": "ev@example.com",
                "password": "pw123",
                "api_key": "tok_abcdef1234",
                "base_url": "https://eapi.charge.space",
            },
        )
        self.client.post("/api/config/price", json={"price_kwh": "25"})

        fake_instance = MagicMock()
        fake_instance.__aenter__ = AsyncMock(return_value=fake_instance)
        fake_instance.__aexit__ = AsyncMock(return_value=None)
        fake_instance.get_chargepoints = AsyncMock(
            return_value=[
                ChargePoint(
                    id="CP-100",
                    name="Garage",
                    password="x",
                    type="Aura",
                    is_loadbalanced=False,
                    firmware_version="1.0",
                    hardware_version="1.0",
                    connectors=[
                        ChargePointConnector(
                            charge_point_id="CP-100", connector_id=1, type="Type2"
                        )
                    ],
                )
            ]
        )
        fake_instance.get_chargingsessions = AsyncMock(
            return_value=[
                ChargingSession(
                    id=42,
                    charge_point_id="CP-100",
                    connector_id=1,
                    user_id="U1",
                    rfid="9C8BE8DF",
                    rfidDec="1",
                    rfidDecReverse="1",
                    organisationId=None,
                    session_type="RFID",
                    total_consumption_kwh=18.5,
                    externalTransactionId=None,
                    externalId=None,
                    start_time=datetime(2025, 6, 10, 14, 0, tzinfo=timezone.utc),
                    end_time=datetime(2025, 6, 10, 16, 30, tzinfo=timezone.utc),
                )
            ]
        )
        mock_client_cls.return_value = fake_instance

        res_preview = self.client.post(
            "/api/sessions",
            json={
                "start_date": "2025-06-01",
                "end_date": "2025-06-30",
                "rfid": "9C8BE8DF",
            },
        )
        self.assertEqual(res_preview.status_code, 200)
        preview_json = res_preview.get_json()
        self.assertEqual(preview_json["count"], 1)
        self.assertAlmostEqual(preview_json["total_kwh"], 18.5)

        # Export with custom price override (32.5 ct/kWh) without altering saved default
        res_xlsx = self.client.post(
            "/api/export",
            json={
                "start_date": "2025-06-01",
                "end_date": "2025-06-30",
                "rfid": "9C8BE8DF",
                "price_kwh": "32,5",
            },
        )
        self.assertEqual(res_xlsx.status_code, 200)
        self.assertIn("spreadsheetml", res_xlsx.mimetype)


@unittest.skipUnless(
    os.path.exists("../mycfg.ini"),
    "Skipping live Charge Amps integration test because ../mycfg.ini is not present",
)
class TestPyChargeAmpsLiveAPI(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self.key = get_or_create_encryption_key()

    async def testAPI(self):
        cfgParser = ChargeAmpsCfgParser("../mycfg.ini")
        userData = cfgParser.get_user_data()
        general_data = cfgParser.get_general_data()
        async with Client(
            decrypt(userData["email"], self.key),
            decrypt(userData["password"], self.key),
            userData["apiKey"],
            general_data["baseUrl"],
        ) as myclient:
            chargePoints = await myclient.get_chargepoints()
            self.assertGreater(len(chargePoints), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
