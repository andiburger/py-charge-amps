"""
Python client class for charge amps.
This module holds the connection to the cloud backend and
refreshes the connection when needed.
"""
from aiohttp import ClientError, ClientResponse, ClientSession, ClientTimeout

import os
import time
import jwt

from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin

from chargeampsdata import (
    UserStatus, ChargePoint, ChargingSession,
    ChargePointSettings, ChargePointConnectorSettings, ChargePointPartner,
    ChargePointStatus,
    ChargePointScheduleOverrideStatus, ChargePointSchedule, ChargeAmpsUser,
    StartAuth, ChargePointAuth, ChargePointRegistrationInfo, ChargePointIds,
    RFIDTag, RfidTagCreate, UserCreate, Organisation)
from utils.logging_setup import get_logger

API_BASE_URL = "https://eapi.charge.space"
API_VERSION = "v5"
UNUSED_RFID_SLOT = "00000000000000"


class User:
    """
    User class for charge amps API"""

    def __init__(self, username: str, password: str, apiKey: str):
        """
        User object for authentication
        :param username: email address of the user
        :param password: password of the user
        :param apiKey: API key of the user
        """
        self._userid = None
        self._firstName = None
        self._lastName = None
        self._email = username
        self._password = password
        self._apiKey = apiKey
        self._mobile = None
        self._rfidTags = None
        self._userStatus = None
        return None

    def print_user_info(self) -> None:
        """Print user information"""
        status_name = self._userStatus.name if self._userStatus else "Undef"
        print(
            f"username: {self._email or ''}\n"
            f"firstname: {self._firstName or ''}\n"
            f"lastname: {self._lastName or ''}\n"
            f"userstatus: {status_name}"
        )

    def update_user_info(self, user_info: dict | None) -> bool:
        """Update user information
        :param user_info: dictionary with user information
        :return: True if user information is updated successfully, False otherwise
        """
        if not user_info:
            return False
        self._userid = user_info.get("id")
        self._firstName = user_info.get("firstName")
        self._lastName = user_info.get("lastName")
        self._mobile = user_info.get("mobile")
        self._rfidTags = user_info.get("rfidTags") or []
        status_key = user_info.get("userStatus", "Undef")
        self._userStatus = UserStatus.__members__.get(status_key, UserStatus.Undef)
        return True


class Client:
    """
    Client class for charge amps API"""

    def __init__(
        self,
        email: str,
        password: str,
        apiKey: str,
        api_url: str,
        verify_ssl: bool | None = None,
    ):
        """
        Client class for charge amps API
        :param email: email address of the user
        :param password: password of the user
        :param apiKey: API key of the user
        :param api_url: API URL of the charge amps backend
        :param verify_ssl: Whether to verify TLS certificates (defaults to True)"""
        self._logger = get_logger("client")
        self._user = User(username=email, password=password, apiKey=apiKey)
        self._session = Session(api_url, self._user, verify_ssl=verify_ssl)
        return None

    async def __aenter__(self):
        await self.init_session()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.close_session()

    async def init_session(self) -> None:
        """Initialize session"""
        await self._session.init_session()
        self._user.update_user_info(self._session.get_user_info())

    async def close_session(self) -> None:
        """Close session"""
        await self._session.shutdown()

    async def get_chargepoints(self) -> list[ChargePoint]:
        """Get all owned chargepoints
       :return: list of ChargePoint objects"""
        return await self._session.get_chargepoints()

    async def get_chargepoint(
            self, charge_point_id: str, expand: str | None = None) -> ChargePoint:
        """Get a single charge point (optionally with `expand='settings'`)."""
        return await self._session.get_chargepoint(
            charge_point_id=charge_point_id, expand=expand)

    async def get_chargepoint_status(
            self, charge_point_id: str) -> ChargePointStatus:
        """Get charge point status
        :param charge_point_id: ID of the charge point
        :return: ChargePointStatus object"""
        return await self._session.get_chargepoint_status(charge_point_id)

    async def get_connector_chargingsessions(
            self,
            charge_point_id: str,
            connector_id: int,
            start_time: datetime | None = None,
            end_time: datetime | None = None,
            max_count: int | None = None,
            rfid_decimal_format_length: int | None = None) -> list[ChargingSession]:
        """Get all charging sessions of a specific connector."""
        return await self._session.get_connector_chargingsessions(
            charge_point_id=charge_point_id,
            connector_id=connector_id,
            start_time=start_time,
            end_time=end_time,
            max_count=max_count,
            rfid_decimal_format_length=rfid_decimal_format_length)

    async def get_chargingsessions(
            self,
            charge_point_id: str,
            start_time: datetime | None = None,
            end_time: datetime | None = None,
            max_count: int | None = None,
            rfid_decimal_format_length: int | None = None) -> list[ChargingSession]:
        """Get all charging sessions for a charge point."""
        return await self._session.get_chargingsessions(
            charge_point_id=charge_point_id,
            start_time=start_time,
            end_time=end_time,
            max_count=max_count,
            rfid_decimal_format_length=rfid_decimal_format_length)

    async def get_specific_chargingsession(
            self,
            charge_point_id: str,
            session_id: int,
            start_time: datetime | None = None,
            end_time: datetime | None = None,
            rfid_decimal_format_length: int | None = None) -> list[ChargingSession]:
        """Get a specific charging session by ID."""
        return await self._session.get_specific_chargingsession(
            charge_point_id=charge_point_id,
            session_id=session_id,
            start_time=start_time,
            end_time=end_time,
            rfid_decimal_format_length=rfid_decimal_format_length)

    async def get_rfid_chargingsessions(
            self,
            charge_point_id: str,
            connector_id: int,
            rfid: str,
            start_time: datetime | None = None,
            end_time: datetime | None = None,
            max_count: int | None = None,
            rfid_decimal_format_length: int | None = None) -> list[ChargingSession]:
        """Get charging sessions of a specific connector filtered by RFID tag."""
        return await self._session.get_rfid_chargingsessions(
            charge_point_id=charge_point_id,
            connector_id=connector_id,
            rfid=rfid,
            start_time=start_time,
            end_time=end_time,
            max_count=max_count,
            rfid_decimal_format_length=rfid_decimal_format_length)

    async def get_chargepoint_connector_settings(
            self, charge_point_id: str,
            connector_id: int) -> ChargePointConnectorSettings:
        """Get all owned chargepoints
        :param charge_point_id: ID of the charge point
        :param connector_id: ID of the connector
        :return: ChargePointConnectorSettings object"""
        return await self._session.get_chargepoint_connector_settings(
            charge_point_id=charge_point_id, connector_id=connector_id)

    async def get_chargepoint_settings(
            self, charge_point_id: str) -> ChargePointSettings:
        """Get chargepoint settings
        :param charge_point_id: ID of the charge point
        :return: ChargePointSettings object"""
        return await self._session.get_chargepoint_settings(
            charge_point_id=charge_point_id)

    async def get_chargepoint_partner(
            self, charge_point_id: str) -> ChargePointPartner:
        """Get chargepoint partner
        :param charge_point_id: ID of the charge point
        :return: ChargePointPartner object"""
        return await self._session.get_chargepoint_partner(
            charge_point_id=charge_point_id)

    async def get_chargepoint_override_status(
            self, charge_point_id: str) -> ChargePointScheduleOverrideStatus:
        """Get chargepoint override status
        :param charge_point_id: ID of the charge point
        :return: ChargePointScheduleOverrideStatus object"""
        return await self._session.get_chargepoint_override_status(
            charge_point_id=charge_point_id)

    async def get_chargepoint_override_statuses(
            self, charge_point_id: str) -> list[ChargePointScheduleOverrideStatus]:
        """Get schedule override statuses for all connectors of a charge point.
        :param charge_point_id: ID of the charge point
        :return: list of ChargePointScheduleOverrideStatus objects"""
        return await self._session.get_chargepoint_override_statuses(
            charge_point_id=charge_point_id)

    async def set_chargepoint_settings(self, settings: ChargePointSettings) -> None:
        """Update charge point settings (dimmer, downLight, maxCurrent)."""
        await self._session.set_chargepoint_settings(settings)

    async def set_chargepoint_connector_settings(
            self, settings: ChargePointConnectorSettings) -> None:
        """Update connector settings (mode, rfidLock, cableLock, maxCurrent)."""
        await self._session.set_chargepoint_connector_settings(settings)

    async def set_chargepoint_schedule_override(
            self, charge_point_id: str, connector_id: int) -> None:
        """Override schedule for ongoing charging session on a connector."""
        await self._session.set_chargepoint_schedule_override(charge_point_id, connector_id)

    async def remote_start(
            self, charge_point_id: str, connector_id: int, start_auth: StartAuth) -> None:
        """Remote start charging on a connector."""
        await self._session.remote_start(charge_point_id, connector_id, start_auth)

    async def remote_stop(self, charge_point_id: str, connector_id: int) -> None:
        """Remote stop charging on a connector."""
        await self._session.remote_stop(charge_point_id, connector_id)

    async def reboot(self, charge_point_id: str) -> None:
        """Reboot a charge point."""
        await self._session.reboot(charge_point_id)

    async def get_chargepoint_schedules(
            self, charge_point_id: str) -> list[ChargePointSchedule]:
        """Get chargepoint schedules
        :param charge_point_id: ID of the charge point
        :return: list of ChargePointSchedule objects"""
        return await self._session.get_chargepoint_schedules(
            charge_point_id=charge_point_id)

    async def get_chargepoint_schedule(
            self, charge_point_id: str,
            schedule_id: int) -> ChargePointSchedule:
        """Get chargepoint schedule
        :param charge_point_id: ID of the charge point
        :param schedule_id: ID of the schedule
        :return: ChargePointSchedule object"""
        return await self._session.get_chargepoint_schedule(
            charge_point_id=charge_point_id, schedule_id=schedule_id)

    async def get_user(self, user_id: str) -> ChargeAmpsUser:
        """Get user information
        :param user_id: ID of the user
        :return: ChargeAmpsUser object"""
        return await self._session.get_user(user_id=user_id)

    async def update_schedule(
            self, charge_point_id: str, chrg_schedule: ChargePointSchedule) -> None:
        """Update charge schedule (CAPI chargers only)."""
        await self._session.update_schedule(charge_point_id, chrg_schedule)

    async def create_schedule(
            self, charge_point_id: str, chrg_schedule: ChargePointSchedule) -> None:
        """Create charge schedule (CAPI chargers only)."""
        await self._session.create_schedule(charge_point_id, chrg_schedule)

    async def delete_schedule(
            self, charge_point_id: str, schedule_id: int) -> None:
        """Delete charge schedule (CAPI chargers only)."""
        await self._session.delete_schedule(charge_point_id, schedule_id)

    async def register(
            self,
            charge_point_id: str,
            chrg_point_auth: ChargePointRegistrationInfo | ChargePointAuth) -> None:
        """Register charge point to authenticated user."""
        await self._session.register(charge_point_id, chrg_point_auth)

    async def unregister(
            self,
            charge_point_id: str,
            chrg_point_auth: ChargePointAuth | ChargePointRegistrationInfo) -> None:
        """Unregister charge point from authenticated user."""
        await self._session.unregister(charge_point_id, chrg_point_auth)

    async def enable_callbacks(self, chrg_point_ids: ChargePointIds) -> None:
        """Enable callbacks on charge points."""
        await self._session.enable(chrg_point_ids)

    async def disable_callbacks(self, chrg_point_ids: ChargePointIds) -> None:
        """Disable callbacks on charge points."""
        await self._session.disable(chrg_point_ids)

    async def get_registered_rfid_tags(
        self, charge_point_id: str, lookback_days: int = 365
    ) -> list:
        """Get all registered RFID tags for a specific charge point.
        :param charge_point_id: ID of the charge point
        :param lookback_days: Max history window (days) scanned for ad-hoc RFID tags
        :return: list of RFID tags"""
        return await self._session.get_registered_rfid_tags(
            charge_point_id=charge_point_id, lookback_days=lookback_days)

    # --- Opt-in Swagger v5 Auth/Register, Partner & Enterprise Organisation APIs ---
    # Not invoked automatically by the private wallbox UI, MQTT bridge, or poller.

    async def register_user(self, user: UserCreate) -> None:
        """Register a new Charge Amps user account (`POST /api/v5/auth/register`)."""
        await self._session.register_user(user)

    async def get_partner_rfids(self, partner_id: int) -> list[RFIDTag]:
        """List partner RFID tags (`GET /api/v5/partners/{partnerId}/rfids`)."""
        return await self._session.get_partner_rfids(partner_id)

    async def create_partner_rfid(
            self, partner_id: int, rfid_tag: RfidTagCreate) -> RFIDTag:
        """Create a partner RFID tag (`POST /api/v5/partners/{partnerId}/rfids`)."""
        return await self._session.create_partner_rfid(partner_id, rfid_tag)

    async def get_partner_rfid(
            self,
            partner_id: int,
            rfid: str,
            rfid_format: str | None = None,
            rfid_length: int | None = None,
            rfid_decimal_format_length: int | None = None) -> RFIDTag:
        """Get a partner RFID tag (`GET /api/v5/partners/{partnerId}/rfids/{rfid}`)."""
        return await self._session.get_partner_rfid(
            partner_id,
            rfid,
            rfid_format=rfid_format,
            rfid_length=rfid_length,
            rfid_decimal_format_length=rfid_decimal_format_length,
        )

    async def revoke_partner_rfid(self, partner_id: int, rfid: str) -> None:
        """Revoke a partner RFID tag (`PUT /api/v5/partners/{partnerId}/rfids/{rfid}/revoke`)."""
        await self._session.revoke_partner_rfid(partner_id, rfid)

    async def get_organisations(self) -> list[Organisation]:
        """List organisations (`GET /api/v5/organisations`)."""
        return await self._session.get_organisations()

    async def get_organisation(self, organisation_id: str) -> Organisation:
        """Get organisation details (`GET /api/v5/organisations/{organisationId}`)."""
        return await self._session.get_organisation(organisation_id)

    async def get_organisation_chargepoints(
            self, organisation_id: str) -> list[ChargePoint]:
        """List organisation charge points (`GET /api/v5/organisations/{organisationId}/chargepoints`)."""
        return await self._session.get_organisation_chargepoints(organisation_id)

    async def get_organisation_chargepoint_statuses(
            self, organisation_id: str) -> list[ChargePointStatus]:
        """List organisation charge point statuses (`GET /api/v5/organisations/{organisationId}/chargepoints/statuses`)."""
        return await self._session.get_organisation_chargepoint_statuses(organisation_id)

    async def get_organisation_chargingsessions(
            self,
            organisation_id: str,
            start_time: datetime | None = None,
            end_time: datetime | None = None,
            rfid: str | None = None,
            rfid_format: str | None = None,
            rfid_length: int | None = None,
            rfid_decimal_format_length: int | None = None) -> list[ChargingSession]:
        """List organisation charging sessions (`GET /api/v5/organisations/{organisationId}/chargingsessions`)."""
        return await self._session.get_organisation_chargingsessions(
            organisation_id,
            start_time=start_time,
            end_time=end_time,
            rfid=rfid,
            rfid_format=rfid_format,
            rfid_length=rfid_length,
            rfid_decimal_format_length=rfid_decimal_format_length,
        )

    async def get_organisation_users(
            self,
            organisation_id: str,
            expand: str | None = None,
            rfid_decimal_format_length: int | None = None) -> list[ChargeAmpsUser]:
        """List organisation users (`GET /api/v5/organisations/{organisationId}/users`)."""
        return await self._session.get_organisation_users(
            organisation_id,
            expand=expand,
            rfid_decimal_format_length=rfid_decimal_format_length,
        )

    async def create_organisation_user(
            self, organisation_id: str, user: UserCreate) -> ChargeAmpsUser:
        """Create an organisation user (`POST /api/v5/organisations/{organisationId}/users`)."""
        return await self._session.create_organisation_user(organisation_id, user)

    async def get_organisation_user(
            self,
            organisation_id: str,
            user_id: str,
            expand: str | None = None,
            rfid_decimal_format_length: int | None = None) -> ChargeAmpsUser:
        """Get an organisation user (`GET /api/v5/organisations/{organisationId}/users/{userId}`)."""
        return await self._session.get_organisation_user(
            organisation_id,
            user_id,
            expand=expand,
            rfid_decimal_format_length=rfid_decimal_format_length,
        )

    async def get_organisation_partner(
            self, organisation_id: str) -> ChargePointPartner:
        """Get organisation partner (`GET /api/v5/organisations/{organisationId}/partner`)."""
        return await self._session.get_organisation_partner(organisation_id)

    async def get_organisation_rfids(
            self,
            organisation_id: str,
            rfid_decimal_format_length: int | None = None) -> list[RFIDTag]:
        """List organisation RFID tags (`GET /api/v5/organisations/{organisationId}/rfids`)."""
        return await self._session.get_organisation_rfids(
            organisation_id,
            rfid_decimal_format_length=rfid_decimal_format_length,
        )

    async def create_organisation_rfid(
            self,
            organisation_id: str,
            rfid_tag: RfidTagCreate,
            rfid_decimal_format_length: int | None = None) -> RFIDTag:
        """Create an organisation RFID tag (`POST /api/v5/organisations/{organisationId}/rfids`)."""
        return await self._session.create_organisation_rfid(
            organisation_id,
            rfid_tag,
            rfid_decimal_format_length=rfid_decimal_format_length,
        )

    async def get_organisation_rfid(
            self,
            organisation_id: str,
            rfid: str,
            rfid_format: str | None = None,
            rfid_length: int | None = None,
            rfid_decimal_format_length: int | None = None) -> RFIDTag:
        """Get an organisation RFID tag (`GET /api/v5/organisations/{organisationId}/rfids/{rfid}`)."""
        return await self._session.get_organisation_rfid(
            organisation_id,
            rfid,
            rfid_format=rfid_format,
            rfid_length=rfid_length,
            rfid_decimal_format_length=rfid_decimal_format_length,
        )

    async def revoke_organisation_rfid(
            self, organisation_id: str, rfid: str) -> None:
        """Revoke an organisation RFID tag (`PUT /api/v5/organisations/{organisationId}/rfids/{rfid}/revoke`)."""
        await self._session.revoke_organisation_rfid(organisation_id, rfid)


class Session:
    """
    Session class for charge amps API"""

    def __init__(self, api_url: str, user: User, verify_ssl: bool | None = None):
        """
        Session class for charge amps API
        :param api_url: API URL of the charge amps backend
        :param user: User object for authentication
        :param verify_ssl: Whether to verify TLS certificates (defaults to True)"""
        self._logger = get_logger("session")
        self._token = None
        self._refreshToken = None
        self._headers = {}
        self.__lastresponse = {}
        self._base_url = api_url or API_BASE_URL
        if verify_ssl is None:
            verify_ssl = os.getenv("CHARGEAMPS_VERIFY_SSL", "true").lower() not in (
                "0",
                "false",
                "no",
            )
        self._ssl = bool(verify_ssl)
        self._token_expire = 0
        self._user = user
        self._csession = None

    @staticmethod
    def _release_response(response: ClientResponse | None) -> None:
        if response is not None and callable(getattr(response, "release", None)):
            response.release()

    async def shutdown(self) -> None:
        """Close the session and release resources."""
        if self._csession is not None and not self._csession.closed:
            await self._csession.close()

    async def init_session(self) -> None:
        """Initialize session"""
        timeout = ClientTimeout(total=25)
        self._csession = ClientSession(raise_for_status=True, timeout=timeout)
        self._logger.debug("Opening session to %s (tls_verify=%s)", self._base_url, self._ssl)
        try:
            await self._get_token()
        except Exception as exc:
            self._logger.warning(
                "Session init failed against %s: %s", self._base_url, type(exc).__name__
            )
            await self.shutdown()
            raise
        return None

    def get_user_info(self) -> dict | None:
        """Get user information"""
        if self.__lastresponse and "user" in self.__lastresponse:
            return self.__lastresponse["user"]
        return None

    async def _get_token(self) -> None:
        """Get token from the server"""
        if self._token and self._token_expire > time.time() + 30:
            return

        if self._token is None:
            self._logger.info("Token not found")
        elif self._token_expire > 0:
            self._logger.info("Token expired")

        response = None

        if self._refreshToken:
            try:
                self._logger.info("Found refresh token, try refresh")
                response = await self._csession.post(
                    urljoin(self._base_url,
                            f"/api/{API_VERSION}/auth/refreshtoken"),
                    ssl=self._ssl,
                    headers={"apiKey": self._user._apiKey},
                    json={
                        "token": self._token,
                        "refreshToken": self._refreshToken
                    },
                )
                self._logger.debug("Refresh successful")
            except ClientError as exc:
                self._logger.warning("Token refresh failed: %s", type(exc).__name__)
                self._token = None
                self._refreshToken = None
        else:
            self._token = None

        if self._token is None:
            try:
                self._logger.debug("Try login")
                response = await self._csession.post(
                    urljoin(self._base_url, f"/api/{API_VERSION}/auth/login"),
                    ssl=self._ssl,
                    headers={"apiKey": self._user._apiKey},
                    json={
                        "email": self._user._email,
                        "password": self._user._password
                    },
                )
                self._logger.debug("Login successful")
            except ClientError as exc:
                self._logger.error(
                    "Login failed: %s (HTTP %s)",
                    type(exc).__name__,
                    getattr(exc, "status", "n/a"),
                )
                self._token = None
                self._refreshToken = None
                self._token_expire = 0
                raise exc

        if response is None:
            self._logger.error("No response")
            return

        try:
            response_payload = await response.json()
        finally:
            self._release_response(response)
        if not isinstance(response_payload, dict) or not response_payload.get("token"):
            raise ClientError("Upstream login response did not contain a valid token.")
        self.__lastresponse = response_payload

        self._token = response_payload["token"]
        self._refreshToken = response_payload.get("refreshToken")

        try:
            token_payload = jwt.decode(self._token,
                                       options={"verify_signature": False})
        except jwt.PyJWTError as exc:
            self._token = None
            self._refreshToken = None
            raise ClientError("Upstream API returned a malformed JWT.") from exc
        self._token_expire = token_payload.get("exp", 0)

        self._headers["Authorization"] = f"Bearer {self._token}"

    async def _post(self, path, **kwargs) -> ClientResponse:
        """Post request to the server
        :param path: path of the request
        :param kwargs: additional parameters for the request
        :return: response from the server"""
        await self._get_token()
        headers = kwargs.pop("headers", self._headers)
        return await self._csession.post(urljoin(self._base_url, path),
                                         ssl=self._ssl,
                                         headers=headers,
                                         **kwargs)

    async def _get(self, path, **kwargs) -> ClientResponse:
        """Get request to the server
        :param path: path of the request
        :param kwargs: additional parameters for the request
        :return: response from the server"""
        await self._get_token()
        headers = kwargs.pop("headers", self._headers)
        return await self._csession.get(urljoin(self._base_url, path),
                                        ssl=self._ssl,
                                        headers=headers,
                                        **kwargs)

    async def _get_json(self, path, **kwargs):
        response = await self._get(path, **kwargs)
        try:
            return await response.json()
        finally:
            self._release_response(response)

    async def _post_json(self, path, **kwargs):
        response = await self._post(path, **kwargs)
        try:
            return await response.json()
        finally:
            self._release_response(response)

    async def _put(self, path, **kwargs) -> ClientResponse:
        """Put request to the server
        :param path: path of the request
        :param kwargs: additional parameters for the request
        :return: response from the server"""
        await self._get_token()
        headers = kwargs.pop("headers", self._headers)
        return await self._csession.put(urljoin(self._base_url, path),
                                        ssl=self._ssl,
                                        headers=headers,
                                        **kwargs)

    async def _delete(self, path, **kwargs) -> ClientResponse:
        """Delete request to the server
        :param path: path of the request
        :param kwargs: additional parameters for the request
        :return: response from the server"""
        await self._get_token()
        headers = kwargs.pop("headers", self._headers)
        return await self._csession.delete(urljoin(self._base_url, path),
                                           ssl=self._ssl,
                                           headers=headers,
                                           **kwargs)

    async def get_chargepoints(self) -> list[ChargePoint]:
        """Get all owned chargepoints
        :return: list of ChargePoint objects"""
        request_uri = f"/api/{API_VERSION}/chargepoints/owned"
        payload = await self._get_json(request_uri)
        res = []
        for chargepoint in payload:
            res.append(ChargePoint.from_dict(chargepoint))
        return res

    async def get_chargepoint(
            self, charge_point_id: str, expand: str | None = None) -> ChargePoint:
        """Get a single charge point (supports `expand='settings'`)."""
        query_params = {}
        if expand:
            query_params["expand"] = expand
        request_uri = f"/api/{API_VERSION}/chargepoints/{charge_point_id}"
        payload = await self._get_json(request_uri, params=query_params)
        return ChargePoint.from_dict(payload)

    async def get_registered_rfid_tags(
        self, charge_point_id: str, lookback_days: int = 365
    ) -> list:
        """Get all registered RFID tags for a specific charge point.
        :param charge_point_id: ID of the charge point
        :param lookback_days: Max history window (days) scanned for ad-hoc RFID tags
        :return: list of RFID tags"""
        rfid_tags = []
        if self._user._rfidTags:
            for tag_entry in self._user._rfidTags:
                tag_val = tag_entry.get("rfid") if isinstance(tag_entry, dict) else getattr(tag_entry, "rfid", None)
                if tag_val and tag_val != UNUSED_RFID_SLOT and tag_val not in rfid_tags:
                    rfid_tags.append(tag_val)
        end_dt = datetime.now(timezone.utc)
        start_dt = end_dt - timedelta(days=max(1, lookback_days))
        charging_sessions = await self.get_chargingsessions(
            charge_point_id, start_time=start_dt, end_time=end_dt
        )
        for c_session in charging_sessions:
            if c_session.rfid and c_session.rfid not in rfid_tags and c_session.rfid != UNUSED_RFID_SLOT:
                rfid_tags.append(c_session.rfid)
        return rfid_tags

    async def get_chargepoint_status(
            self, charge_point_id: str) -> ChargePointStatus:
        """Get charge point status
        :param charge_point_id: ID of the charge point
        :return: ChargePointStatus object"""
        request_uri = f"/api/{API_VERSION}/chargepoints/{charge_point_id}/status"
        payload = await self._get_json(request_uri)
        return ChargePointStatus.from_dict(payload)

    async def get_connector_chargingsessions(
            self,
            charge_point_id: str,
            connector_id: int,
            start_time: datetime | None = None,
            end_time: datetime | None = None,
            max_count: int | None = None,
            rfid_decimal_format_length: int | None = None) -> list[ChargingSession]:
        """Get all charging sessions of a specific connector."""
        query_params: dict = {}
        if start_time:
            query_params["startTime"] = start_time.isoformat()
        if end_time:
            query_params["endTime"] = end_time.isoformat()
        if max_count is not None:
            query_params["maxCount"] = int(max_count)
        if rfid_decimal_format_length is not None:
            query_params["rfidDecimalFormatLength"] = int(rfid_decimal_format_length)
        request_uri = f"/api/{API_VERSION}/chargepoints/{charge_point_id}/connectors/{connector_id}/chargingsessions"
        payload = await self._get_json(request_uri, params=query_params)
        return [ChargingSession.from_dict(session) for session in payload]

    async def get_rfid_chargingsessions(
            self,
            charge_point_id: str,
            connector_id: int,
            rfid: str,
            start_time: datetime | None = None,
            end_time: datetime | None = None,
            max_count: int | None = None,
            rfid_decimal_format_length: int | None = None) -> list[ChargingSession]:
        """Get charging sessions of a specific connector filtered by RFID tag."""
        sessions = await self.get_connector_chargingsessions(
            charge_point_id=charge_point_id,
            connector_id=connector_id,
            start_time=start_time,
            end_time=end_time,
            max_count=max_count,
            rfid_decimal_format_length=rfid_decimal_format_length,
        )
        return [chrg_session for chrg_session in sessions if chrg_session.rfid == rfid]

    async def get_chargingsessions(
            self,
            charge_point_id: str,
            start_time: datetime | None = None,
            end_time: datetime | None = None,
            max_count: int | None = None,
            rfid_decimal_format_length: int | None = None) -> list[ChargingSession]:
        """Get all charging sessions for a charge point."""
        query_params: dict = {}
        if start_time:
            query_params["startTime"] = start_time.isoformat()
        if end_time:
            query_params["endTime"] = end_time.isoformat()
        if max_count is not None:
            query_params["maxCount"] = int(max_count)
        if rfid_decimal_format_length is not None:
            query_params["rfidDecimalFormatLength"] = int(rfid_decimal_format_length)
        request_uri = f"/api/{API_VERSION}/chargepoints/{charge_point_id}/chargingsessions"
        payload = await self._get_json(request_uri, params=query_params)
        return [ChargingSession.from_dict(session) for session in payload]

    async def get_specific_chargingsession(
            self,
            charge_point_id: str,
            session_id: int,
            start_time: datetime | None = None,
            end_time: datetime | None = None,
            rfid_decimal_format_length: int | None = None) -> list[ChargingSession]:
        """Get a specific charging session by ID (Swagger only accepts `rfidDecimalFormatLength`)."""
        query_params: dict = {}
        if rfid_decimal_format_length is not None:
            query_params["rfidDecimalFormatLength"] = int(rfid_decimal_format_length)
        request_uri = f"/api/{API_VERSION}/chargepoints/{charge_point_id}/chargingsessions/{session_id}"
        payload = await self._get_json(request_uri, params=query_params)
        items = payload if isinstance(payload, list) else ([payload] if payload else [])
        return [ChargingSession.from_dict(session) for session in items]

    async def get_chargepoint_connector_settings(
            self, charge_point_id: str,
            connector_id: int) -> ChargePointConnectorSettings:
        """Get all owned chargepoints
        :param charge_point_id: ID of the charge point
        :param connector_id: ID of the connector
        :return: ChargePointConnectorSettings object"""
        request_uri = f"/api/{API_VERSION}/chargepoints/{charge_point_id}/connectors/{connector_id}/settings"
        payload = await self._get_json(request_uri)
        return ChargePointConnectorSettings.from_dict(payload)

    async def get_chargepoint_settings(
            self, charge_point_id: str) -> ChargePointSettings:
        """Get chargepoint settings
        :param charge_point_id: ID of the charge point
        :return: ChargePointSettings object"""
        request_uri = f"/api/{API_VERSION}/chargepoints/{charge_point_id}/settings"
        payload = await self._get_json(request_uri)
        return ChargePointSettings.from_dict(payload)

    async def get_chargepoint_partner(
            self, charge_point_id: str) -> ChargePointPartner:
        """Get chargepoint settings
        :param charge_point_id: ID of the charge point
        :return: ChargePointPartner object"""
        request_uri = f"/api/{API_VERSION}/chargepoints/{charge_point_id}/partner"
        payload = await self._get_json(request_uri)
        return ChargePointPartner.from_dict(payload)

    async def get_chargepoint_override_statuses(
            self, charge_point_id: str) -> list[ChargePointScheduleOverrideStatus]:
        """Get schedule override statuses for all connectors of a charge point."""
        request_uri = f"/api/{API_VERSION}/chargepoints/{charge_point_id}/schedule/override/status"
        payload = await self._get_json(request_uri)
        if isinstance(payload, list):
            return [ChargePointScheduleOverrideStatus.from_dict(item) for item in payload]
        if isinstance(payload, dict):
            return [ChargePointScheduleOverrideStatus.from_dict(payload)]
        return []

    async def get_chargepoint_override_status(
            self, charge_point_id: str) -> ChargePointScheduleOverrideStatus:
        """Get chargepoint schedule override status (first connector if API returns a list)."""
        statuses = await self.get_chargepoint_override_statuses(charge_point_id)
        if statuses:
            return statuses[0]
        return ChargePointScheduleOverrideStatus(connector_id=1, is_overriden=False, is_overridden=False)

    async def get_chargepoint_schedules(
            self, charge_point_id: str) -> list[ChargePointSchedule]:
        """Get chargepoint settings
        :param charge_point_id: ID of the charge point
        :return: list of ChargePointSchedule objects"""
        request_uri = f"/api/{API_VERSION}/chargepoints/{charge_point_id}/schedules"
        payload = await self._get_json(request_uri)
        res = []
        for session in payload:
            res.append(ChargePointSchedule.from_dict(session))
        return res

    async def get_chargepoint_schedule(
            self, charge_point_id: str,
            schedule_id: int) -> ChargePointSchedule:
        """Get chargepoint settings
        :param charge_point_id: ID of the charge point
        :param schedule_id: ID of the schedule
        :return: ChargePointSchedule object"""
        request_uri = f"/api/{API_VERSION}/chargepoints/{charge_point_id}/schedules/{schedule_id}"
        payload = await self._get_json(request_uri)
        return ChargePointSchedule.from_dict(payload)

    async def get_user(self, user_id: str) -> ChargeAmpsUser:
        """Get chargepoint settings
        :param user_id: ID of the user
        :return: ChargeAmpsUser object"""
        request_uri = f"/api/{API_VERSION}/users/{user_id}"
        payload = await self._get_json(request_uri)
        return ChargeAmpsUser.from_dict(payload)

    async def set_chargepoint_settings(self,
                                       settings: ChargePointSettings) -> None:
        """Set chargepoint settings
        :param settings: ChargePointSettings object
        :return: None"""
        payload = settings.to_put_dict()
        charge_point_id = settings.id
        request_uri = f"/api/{API_VERSION}/chargepoints/{charge_point_id}/settings"
        self._release_response(await self._put(request_uri, json=payload))

    async def set_chargepoint_connector_settings(
            self, settings: ChargePointConnectorSettings) -> None:
        """Set connector settings
        :param settings: ChargePointConnectorSettings object
        :return: None"""
        payload = settings.to_put_dict()
        charge_point_id = settings.charge_point_id
        connector_id = settings.connector_id
        request_uri = f"/api/{API_VERSION}/chargepoints/{charge_point_id}/connectors/{connector_id}/settings"
        self._release_response(await self._put(request_uri, json=payload))

    async def set_chargepoint_schedule_override(self, charge_point_id: str,
                                                connector_id: int) -> None:
        """override chargepoint schedule
        :param charge_point_id: ID of the charge point
        :param connector_id: ID of the connector
        :return: None"""
        request_uri = f"/api/{API_VERSION}/chargepoints/{charge_point_id}/connectors/{connector_id}/schedule/override"
        self._release_response(await self._put(request_uri, json={}))

    async def remote_start(self, charge_point_id: str, connector_id: int,
                           start_auth: StartAuth) -> None:
        """Remote start chargepoint
        :param charge_point_id: ID of the charge point
        :param connector_id: ID of the connector
        :param start_auth: StartAuth object
        :return: None"""
        payload = start_auth.to_dict()
        request_uri = f"/api/{API_VERSION}/chargepoints/{charge_point_id}/connectors/{connector_id}/remotestart"
        self._release_response(await self._put(request_uri, json=payload))

    async def remote_stop(self, charge_point_id: str,
                          connector_id: int) -> None:
        """Remote stop chargepoint
        :param charge_point_id: ID of the charge point
        :param connector_id: ID of the connector
        :return: None"""
        request_uri = f"/api/{API_VERSION}/chargepoints/{charge_point_id}/connectors/{connector_id}/remotestop"
        self._release_response(await self._put(request_uri, json={}))

    async def reboot(self, charge_point_id: str) -> None:
        """Reboot chargepoint
        :param charge_point_id: ID of the charge point
        :return: None"""
        request_uri = f"/api/{API_VERSION}/chargepoints/{charge_point_id}/reboot"
        self._release_response(await self._put(request_uri, json={}))

    async def register(
            self,
            charge_point_id: str,
            chrg_point_auth: ChargePointRegistrationInfo | ChargePointAuth) -> None:
        """Register chargepoint to auth user (Swagger `ChargePointRegistrationInfo`)."""
        payload = chrg_point_auth.to_dict()
        request_uri = f"/api/{API_VERSION}/chargepoints/{charge_point_id}/register"
        self._release_response(await self._put(request_uri, json=payload))

    async def update_schedule(self, charge_point_id: str,
                              chrg_schedule: ChargePointSchedule) -> None:
        """Update charge schedules. For CAPI charger only
        :param charge_point_id: ID of the charge point
        :param chrg_schedule: ChargePointSchedule object
        :return: None"""
        payload = chrg_schedule.to_dict()
        request_uri = f"/api/{API_VERSION}/chargepoints/{charge_point_id}/schedules"
        self._release_response(await self._put(request_uri, json=payload))

    async def unregister(
            self,
            charge_point_id: str,
            chrg_point_auth: ChargePointAuth | ChargePointRegistrationInfo) -> None:
        """Unregister chargepoint from user (strictly Swagger `ChargePointAuth`)."""
        payload = {
            "chargePointId": chrg_point_auth.chargePointId,
            "password": chrg_point_auth.password,
        }
        request_uri = f"/api/{API_VERSION}/chargepoints/{charge_point_id}/unregister"
        self._release_response(await self._put(request_uri, json=payload))

    async def disable(self, chrg_point_ids: ChargePointIds) -> None:
        """Disable callback on chargepoints
        :param chrg_point_ids: ChargePointIds object
        :return: None"""
        payload = chrg_point_ids.to_dict()
        request_uri = f"/api/{API_VERSION}/chargepoints/callbacks/disable"
        self._release_response(await self._put(request_uri, json=payload))

    async def enable(self, chrg_point_ids: ChargePointIds) -> None:
        """Enable callback on chargepoints
        :param chrg_point_ids: ChargePointIds object
        :return: None"""
        payload = chrg_point_ids.to_dict()
        request_uri = f"/api/{API_VERSION}/chargepoints/callbacks/enable"
        self._release_response(await self._put(request_uri, json=payload))

    async def create_schedule(self, charge_point_id: str,
                              chrg_schedule: ChargePointSchedule) -> None:
        """create charge schedules. For CAPI charger only
        :param charge_point_id: ID of the charge point
        :param chrg_schedule: ChargePointSchedule object
        :return: None"""
        payload = chrg_schedule.to_dict()
        request_uri = f"/api/{API_VERSION}/chargepoints/{charge_point_id}/schedules"
        self._release_response(await self._post(request_uri, json=payload))

    async def delete_schedule(self, charge_point_id: str,
                              schedule_id: int) -> None:
        """Delete charge schedules. For CAPI charger only
        :param charge_point_id: ID of the charge point
        :param schedule_id: ID of the schedule
        :return: None"""
        request_uri = f"/api/{API_VERSION}/chargepoints/{charge_point_id}/schedules/{schedule_id}"
        self._release_response(await self._delete(request_uri, json={}))

    # --- Opt-in Swagger v5 Auth/Register, Partner & Enterprise Organisation APIs ---

    async def register_user(self, user: UserCreate) -> None:
        """Register a new Charge Amps user account (`POST /api/v5/auth/register`)."""
        request_uri = f"/api/{API_VERSION}/auth/register"
        headers = {"apiKey": self._user._apiKey}
        payload = user.to_post_dict()
        if self._csession is not None and not self._csession.closed:
            response = await self._csession.post(
                urljoin(self._base_url, request_uri),
                ssl=self._ssl,
                headers=headers,
                json=payload,
            )
            self._release_response(response)
            return
        timeout = ClientTimeout(total=25)
        async with ClientSession(raise_for_status=True, timeout=timeout) as tmp_sess:
            response = await tmp_sess.post(
                urljoin(self._base_url, request_uri),
                ssl=self._ssl,
                headers=headers,
                json=payload,
            )
            self._release_response(response)

    async def get_partner_rfids(self, partner_id: int) -> list[RFIDTag]:
        """List partner RFID tags (`GET /api/v5/partners/{partnerId}/rfids`)."""
        request_uri = f"/api/{API_VERSION}/partners/{partner_id}/rfids"
        payload = await self._get_json(request_uri)
        return [RFIDTag.from_dict(item) for item in payload]

    async def create_partner_rfid(
            self, partner_id: int, rfid_tag: RfidTagCreate) -> RFIDTag:
        """Create a partner RFID tag (`POST /api/v5/partners/{partnerId}/rfids`)."""
        request_uri = f"/api/{API_VERSION}/partners/{partner_id}/rfids"
        payload = await self._post_json(request_uri, json=rfid_tag.to_dict())
        return RFIDTag.from_dict(payload)

    async def get_partner_rfid(
            self,
            partner_id: int,
            rfid: str,
            rfid_format: str | None = None,
            rfid_length: int | None = None,
            rfid_decimal_format_length: int | None = None) -> RFIDTag:
        """Get a partner RFID tag (`GET /api/v5/partners/{partnerId}/rfids/{rfid}`)."""
        query_params: dict = {}
        if rfid_format is not None:
            query_params["rfidFormat"] = rfid_format
        if rfid_length is not None:
            query_params["rfidLength"] = int(rfid_length)
        if rfid_decimal_format_length is not None:
            query_params["rfidDecimalFormatLength"] = int(rfid_decimal_format_length)
        request_uri = f"/api/{API_VERSION}/partners/{partner_id}/rfids/{rfid}"
        payload = await self._get_json(request_uri, params=query_params)
        return RFIDTag.from_dict(payload)

    async def revoke_partner_rfid(self, partner_id: int, rfid: str) -> None:
        """Revoke a partner RFID tag (`PUT /api/v5/partners/{partnerId}/rfids/{rfid}/revoke`)."""
        request_uri = f"/api/{API_VERSION}/partners/{partner_id}/rfids/{rfid}/revoke"
        self._release_response(await self._put(request_uri, json={}))

    async def get_organisations(self) -> list[Organisation]:
        """List organisations (`GET /api/v5/organisations`)."""
        request_uri = f"/api/{API_VERSION}/organisations"
        payload = await self._get_json(request_uri)
        return [Organisation.from_dict(item) for item in payload]

    async def get_organisation(self, organisation_id: str) -> Organisation:
        """Get organisation details (`GET /api/v5/organisations/{organisationId}`)."""
        request_uri = f"/api/{API_VERSION}/organisations/{organisation_id}"
        payload = await self._get_json(request_uri)
        return Organisation.from_dict(payload)

    async def get_organisation_chargepoints(
            self, organisation_id: str) -> list[ChargePoint]:
        """List organisation charge points (`GET /api/v5/organisations/{organisationId}/chargepoints`)."""
        request_uri = f"/api/{API_VERSION}/organisations/{organisation_id}/chargepoints"
        payload = await self._get_json(request_uri)
        return [ChargePoint.from_dict(item) for item in payload]

    async def get_organisation_chargepoint_statuses(
            self, organisation_id: str) -> list[ChargePointStatus]:
        """List organisation charge point statuses (`GET /api/v5/organisations/{organisationId}/chargepoints/statuses`)."""
        request_uri = f"/api/{API_VERSION}/organisations/{organisation_id}/chargepoints/statuses"
        payload = await self._get_json(request_uri)
        return [ChargePointStatus.from_dict(item) for item in payload]

    async def get_organisation_chargingsessions(
            self,
            organisation_id: str,
            start_time: datetime | None = None,
            end_time: datetime | None = None,
            rfid: str | None = None,
            rfid_format: str | None = None,
            rfid_length: int | None = None,
            rfid_decimal_format_length: int | None = None) -> list[ChargingSession]:
        """List organisation charging sessions (`GET /api/v5/organisations/{organisationId}/chargingsessions`)."""
        query_params: dict = {}
        if start_time:
            query_params["startTime"] = start_time.isoformat()
        if end_time:
            query_params["endTime"] = end_time.isoformat()
        if rfid is not None:
            query_params["rfid"] = rfid
        if rfid_format is not None:
            query_params["rfidFormat"] = rfid_format
        if rfid_length is not None:
            query_params["rfidLength"] = int(rfid_length)
        if rfid_decimal_format_length is not None:
            query_params["rfidDecimalFormatLength"] = int(rfid_decimal_format_length)
        request_uri = f"/api/{API_VERSION}/organisations/{organisation_id}/chargingsessions"
        payload = await self._get_json(request_uri, params=query_params)
        return [ChargingSession.from_dict(item) for item in payload]

    async def get_organisation_users(
            self,
            organisation_id: str,
            expand: str | None = None,
            rfid_decimal_format_length: int | None = None) -> list[ChargeAmpsUser]:
        """List organisation users (`GET /api/v5/organisations/{organisationId}/users`)."""
        query_params: dict = {}
        if expand:
            query_params["expand"] = expand
        if rfid_decimal_format_length is not None:
            query_params["rfidDecimalFormatLength"] = int(rfid_decimal_format_length)
        request_uri = f"/api/{API_VERSION}/organisations/{organisation_id}/users"
        payload = await self._get_json(request_uri, params=query_params)
        return [ChargeAmpsUser.from_dict(item) for item in payload]

    async def create_organisation_user(
            self, organisation_id: str, user: UserCreate) -> ChargeAmpsUser:
        """Create an organisation user (`POST /api/v5/organisations/{organisationId}/users`)."""
        request_uri = f"/api/{API_VERSION}/organisations/{organisation_id}/users"
        payload = await self._post_json(request_uri, json=user.to_post_dict())
        return ChargeAmpsUser.from_dict(payload)

    async def get_organisation_user(
            self,
            organisation_id: str,
            user_id: str,
            expand: str | None = None,
            rfid_decimal_format_length: int | None = None) -> ChargeAmpsUser:
        """Get an organisation user (`GET /api/v5/organisations/{organisationId}/users/{userId}`)."""
        query_params: dict = {}
        if expand:
            query_params["expand"] = expand
        if rfid_decimal_format_length is not None:
            query_params["rfidDecimalFormatLength"] = int(rfid_decimal_format_length)
        request_uri = f"/api/{API_VERSION}/organisations/{organisation_id}/users/{user_id}"
        payload = await self._get_json(request_uri, params=query_params)
        return ChargeAmpsUser.from_dict(payload)

    async def get_organisation_partner(
            self, organisation_id: str) -> ChargePointPartner:
        """Get organisation partner (`GET /api/v5/organisations/{organisationId}/partner`)."""
        request_uri = f"/api/{API_VERSION}/organisations/{organisation_id}/partner"
        payload = await self._get_json(request_uri)
        return ChargePointPartner.from_dict(payload)

    async def get_organisation_rfids(
            self,
            organisation_id: str,
            rfid_decimal_format_length: int | None = None) -> list[RFIDTag]:
        """List organisation RFID tags (`GET /api/v5/organisations/{organisationId}/rfids`)."""
        query_params: dict = {}
        if rfid_decimal_format_length is not None:
            query_params["rfidDecimalFormatLength"] = int(rfid_decimal_format_length)
        request_uri = f"/api/{API_VERSION}/organisations/{organisation_id}/rfids"
        payload = await self._get_json(request_uri, params=query_params)
        return [RFIDTag.from_dict(item) for item in payload]

    async def create_organisation_rfid(
            self,
            organisation_id: str,
            rfid_tag: RfidTagCreate,
            rfid_decimal_format_length: int | None = None) -> RFIDTag:
        """Create an organisation RFID tag (`POST /api/v5/organisations/{organisationId}/rfids`)."""
        query_params: dict = {}
        if rfid_decimal_format_length is not None:
            query_params["rfidDecimalFormatLength"] = int(rfid_decimal_format_length)
        request_uri = f"/api/{API_VERSION}/organisations/{organisation_id}/rfids"
        payload = await self._post_json(
            request_uri, json=rfid_tag.to_dict(), params=query_params
        )
        return RFIDTag.from_dict(payload)

    async def get_organisation_rfid(
            self,
            organisation_id: str,
            rfid: str,
            rfid_format: str | None = None,
            rfid_length: int | None = None,
            rfid_decimal_format_length: int | None = None) -> RFIDTag:
        """Get an organisation RFID tag (`GET /api/v5/organisations/{organisationId}/rfids/{rfid}`)."""
        query_params: dict = {}
        if rfid_format is not None:
            query_params["rfidFormat"] = rfid_format
        if rfid_length is not None:
            query_params["rfidLength"] = int(rfid_length)
        if rfid_decimal_format_length is not None:
            query_params["rfidDecimalFormatLength"] = int(rfid_decimal_format_length)
        request_uri = f"/api/{API_VERSION}/organisations/{organisation_id}/rfids/{rfid}"
        payload = await self._get_json(request_uri, params=query_params)
        return RFIDTag.from_dict(payload)

    async def revoke_organisation_rfid(
            self, organisation_id: str, rfid: str) -> None:
        """Revoke an organisation RFID tag (`PUT /api/v5/organisations/{organisationId}/rfids/{rfid}/revoke`)."""
        request_uri = f"/api/{API_VERSION}/organisations/{organisation_id}/rfids/{rfid}/revoke"
        self._release_response(await self._put(request_uri, json={}))
