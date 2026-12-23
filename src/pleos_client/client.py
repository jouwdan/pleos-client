"""Async client for the official personal API. Tokens stay in memory."""

import json
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any, NoReturn, cast
from urllib.parse import quote, urlencode

import aiohttp

API = "https://api.pleos.ai"
# Observed personal tokens last an hour. Allow a minute for requests in flight.
TOKEN_CACHE_SECONDS = 59 * 60
TOKEN_ERRORS = {"401", "4011", "40003", "40004"}
TRIP_ENDPOINTS = frozenset({"powertrains/data", "speed", "driving/data", "status/data"})
VEHICLE_ENDPOINTS = TRIP_ENDPOINTS | {
    "batteries",
    "powertrains",
    "locations",
    "driving",
    "status",
    "freezer",
}


def reject_nonfinite(value: str) -> NoReturn:
    raise ValueError("Nonfinite value in JSON response")


class ApiError(Exception):
    """An HTTP, transport or response-validation error without private request data."""

    def __init__(self, status: int, code: str) -> None:
        super().__init__(f"Pleos HTTP {status}, code {code}")
        self.status, self.code = status, code
        self.query: dict[str, str] | None = None


class AuthError(Exception):
    """The personal key needs replacement."""


@dataclass(frozen=True)
class VehicleData:
    """Vehicle payload, metadata and the date range actually requested."""

    data: Any
    metadata: dict[str, Any]
    query: dict[str, str] | None


class PleosClient:
    """A personal API account using a caller-owned aiohttp session.

    Reuse one client per account and await each request before starting another.
    The caller owns session cleanup and decides when to poll again after an error.
    """

    def __init__(
        self, session: aiohttp.ClientSession, brand: str, client_id: str, client_secret: str
    ) -> None:
        self.session, self.brand = session, brand
        self.credentials = {"clientId": client_id, "clientSecret": client_secret}
        self.token: str | None = None
        self._refresh_at: float | None = None
        self.last_error: dict[str, str | int | None] | None = None
        self.last_renewal: dict[str, str | int | None] | None = None
        self.retry_at: float = 0
        self.response_meta: dict[str, dict[str, Any]] = {}
        self.trip_max_days: int | None = None

    @property
    def vehicles_metadata(self) -> dict[str, Any]:
        """Metadata from the most recent successful vehicle-list request."""
        return self.response_meta.get("/v1/vehicles/consent", {})

    async def vehicle_data(
        self, vin: str, endpoint: str, date_range: Mapping[str, str] | None = None
    ) -> VehicleData:
        """Fetch a common endpoint, retrying a refused long trip range once."""
        if not vin or vin in {".", ".."} or endpoint not in VEHICLE_ENDPOINTS:
            raise ValueError("A VIN and a supported vehicle endpoint are required")
        query = None
        if date_range is not None:
            keys = set(date_range)
            if (
                endpoint not in TRIP_ENDPOINTS
                or not {"startDate", "endDate"} <= keys
                or not keys <= {"startDate", "endDate", "zoneId"}
            ):
                raise ValueError("Trip queries require startDate and endDate")
            if any(
                len(date_range[key]) != 8
                or not date_range[key].isascii()
                or not date_range[key].isdigit()
                for key in ("startDate", "endDate")
            ):
                raise ValueError("Trip dates must use YYYYMMDD")
            if "zoneId" in date_range and (
                not isinstance(date_range["zoneId"], str) or not date_range["zoneId"].strip()
            ):
                raise ValueError("Trip zoneId must be a nonempty string")
            start, end = (
                datetime.strptime(date_range[key], "%Y%m%d") for key in ("startDate", "endDate")
            )
            if start > end:
                raise ValueError("Trip startDate must not be after endDate")
            if self.trip_max_days is not None:
                start = max(start, end - timedelta(days=self.trip_max_days - 1))
            query = {"startDate": start.strftime("%Y%m%d"), "endDate": end.strftime("%Y%m%d")}
            if "zoneId" in date_range:
                query["zoneId"] = date_range["zoneId"]
        path = f"/v1/vehicles/{quote(vin, safe='')}/{endpoint}"
        try:
            try:
                data = await self.get(path + ("?" + urlencode(query) if query else ""))
            except ApiError as error:
                if (
                    query is None
                    or error.status not in (400, 422)
                    or error.code == "4045"
                    or (end - start).days <= 1
                ):
                    raise
                query = query | {"startDate": (end - timedelta(days=1)).strftime("%Y%m%d")}
                data = await self.get(path + "?" + urlencode(query))
                self.trip_max_days = 2
        except ApiError as error:
            error.query = query
            raise
        return VehicleData(data, self.response_meta.get(path, {}), query)

    async def _request(self, path: str, body: dict[str, str] | None = None) -> Any:
        if time.monotonic() < self.retry_at:
            raise ApiError(429, "rate_limited")
        headers = {"Brand": self.brand}
        if body is None:
            headers["Authorization"] = "Bearer " + cast(str, self.token)
        try:
            async with self.session.request(
                "GET" if body is None else "POST",
                API + path,
                headers=headers,
                json=body,
                timeout=aiohttp.ClientTimeout(total=30),
                allow_redirects=False,
            ) as response:
                raw = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    raw.extend(chunk)
                    if len(raw) > 16 * 1024 * 1024:
                        raise ApiError(response.status, "oversized_response")
                if response.status == 429:
                    retry = response.headers.get("Retry-After", "300")
                    try:
                        seconds: float = int(retry)
                    except ValueError:
                        try:
                            seconds = (
                                parsedate_to_datetime(retry) - datetime.now(UTC)
                            ).total_seconds()
                        except (TypeError, ValueError):
                            seconds = 300
                    self.retry_at = time.monotonic() + max(300, seconds)
                try:
                    payload = json.loads(raw, parse_constant=reject_nonfinite)
                except (ValueError, UnicodeDecodeError):
                    raise ApiError(response.status, "invalid_response") from None
                if not isinstance(payload, dict):
                    raise ApiError(response.status, "invalid_response")
                meta = payload.get("meta") or {}
                if not isinstance(meta, dict):
                    raise ApiError(response.status, "invalid_response")
                error = payload.get("error") or meta
                if (
                    response.status >= 300
                    or payload.get("error")
                    or meta.get("success") in (False, "false")
                ):
                    code = (
                        str(error.get("code", "unknown")) if isinstance(error, dict) else "unknown"
                    )
                    raise ApiError(response.status, code if code.isdigit() else "unknown")
                self.response_meta[path.split("?")[0]] = {
                    key: meta[key]
                    for key in ("code", "message", "success", "timestamp", "requestId")
                    if key in meta
                }
                return payload.get("data")
        except (TimeoutError, aiohttp.ClientError):
            # Do not include request URLs (VINs), headers or bodies in exceptions.
            raise ApiError(0, "connection_failed") from None

    def _record_error(self, operation: str, error: ApiError) -> dict[str, str | int | None]:
        """Keep a bounded diagnostic without request paths, server text or identifiers."""
        code = error.code
        if not (code.isascii() and code.isdecimal() and len(code) <= 6) and code not in {
            "rate_limited",
            "invalid_response",
            "oversized_response",
            "connection_failed",
            "missing_token",
            "invalid_vehicle_list",
        }:
            code = "unknown"
        self.last_error = {
            "at": datetime.now(UTC).isoformat(timespec="seconds"),
            "operation": operation,
            "status": error.status,
            "code": code,
            "token_age_s": (
                int(time.monotonic() - self._refresh_at + TOKEN_CACHE_SECONDS)
                if self._refresh_at is not None
                else None
            ),
        }
        return self.last_error

    async def _authenticate(self) -> None:
        requested_at = time.monotonic()
        try:
            data = await self._request("/v1/auth/personal-token", self.credentials)
            if (
                not isinstance(data, dict)
                or not isinstance(data.get("accessToken"), str)
                or not data["accessToken"]
            ):
                raise ApiError(200, "missing_token")
        except ApiError as error:
            if self.last_renewal and self.last_renewal["outcome"] == "pending":
                self.last_renewal["outcome"] = "authentication_failed"
            self._record_error("authentication", error)
            if error.status in (401, 403) or error.code in TOKEN_ERRORS | {"40404", "40001"}:
                raise AuthError("Personal API key expired, revoked or invalid") from None
            raise
        self.token = data["accessToken"]
        self._refresh_at = requested_at + TOKEN_CACHE_SECONDS

    async def get(self, path: str) -> Any:
        """Fetch an API path, renewing an expired access token at most once."""
        operation = "vehicles" if path == "/v1/vehicles/consent" else "data"
        if self._refresh_at is not None and time.monotonic() >= self._refresh_at:
            if self.token:
                self.last_renewal = {
                    "at": datetime.now(UTC).isoformat(timespec="seconds"),
                    "operation": operation,
                    "status": None,
                    "code": "scheduled",
                    "token_age_s": int(time.monotonic() - self._refresh_at + TOKEN_CACHE_SECONDS),
                    "outcome": "pending",
                }
            self.token = None
            self._refresh_at = None
        had_token = bool(self.token)
        for attempt in range(2):
            if not self.token:
                await self._authenticate()
                if not attempt and self.last_renewal and self.last_renewal["outcome"] == "pending":
                    self.last_renewal["outcome"] = "renewed"
            try:
                result = await self._request(path)
            except ApiError as error:
                failure = self._record_error(operation, error)
                forbidden = error.status == 403 or error.code == "403"
                rejected = error.status == 401 or error.code in TOKEN_ERRORS
                # A second sign-in can displace a cached token. The vehicle list
                # then returns HTTP 404 with code 404. Code 4045 means no data.
                displaced = (
                    had_token
                    and path == "/v1/vehicles/consent"
                    and error.status == 404
                    and error.code == "404"
                )
                if attempt == 0 and (forbidden or rejected or displaced):
                    self.last_renewal = {**failure, "outcome": "pending"}
                    self.token = None
                    self._refresh_at = None
                    continue
                if attempt and self.last_renewal:
                    self.last_renewal["outcome"] = "retry_failed"
                if rejected:
                    self.token = None
                    self._refresh_at = None
                    raise AuthError("Personal API key is no longer accepted") from None
                raise
            if attempt and self.last_renewal:
                self.last_renewal["outcome"] = "recovered"
            return result

    async def vehicles(self) -> list[dict[str, Any]]:
        """Return the vehicles authorised for this personal key."""
        data = await self.get("/v1/vehicles/consent")
        vehicles = data.get("vehicles") if isinstance(data, dict) else None
        if not isinstance(vehicles, list) or any(
            not isinstance(v, dict) or not isinstance(v.get("vin"), str) or not v["vin"]
            for v in vehicles
        ):
            error = ApiError(200, "invalid_vehicle_list")
            self._record_error("vehicles", error)
            raise error
        return cast(list[dict[str, Any]], vehicles)
