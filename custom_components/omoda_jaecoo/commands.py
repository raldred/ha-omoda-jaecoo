"""Explicit EU vehicle commands; never automatically retry a write.

The caller owns opt-in, persistent PIN blocking, and account-wide serialization.
No request occurs at import, construction, or argument validation time.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import math
import re
import time
from collections.abc import Callable
from typing import Any

import aiohttp
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .api import (
    _VEHICLE_LIST_KEYS,
    BFF,
    REALTIME_PATH,
    TSP,
    TSP_SECRET,
    VEHICLES_PATH,
    ApiError,
    ControlSession,
    JaecooApi,
    Vehicle,
    _bff_headers,
    _payload,
    _retry_after,
    _signed_tsp_body,
    _signed_tsp_headers,
    _valid_vin,
)

# Public application protocol key, not an account credential.
SM4_KEY = b"mHU80av2zFtf4OY6"
COMMAND_ROUTES = {
    "authority": (BFF, "/tsp/v1/app/vmc/queryVehicleAuthority"),
    "vehicles": (BFF, VEHICLES_PATH),
    "default": (BFF, "/tsp/v1/app/vmc/setVecDefault"),
    "pin": (BFF, "/tsp/v1/app/cpm/checkPassword"),
    "lock": (TSP, "/asc/vehicleControl/lockControl"),
    "climate": (TSP, "/asc/vehicleControl/airControl"),
    # Separate official routes; heating takes "duration", rear defrost takes "times".
    "rapid_heat": (TSP, "/asc/vehicleControl/heatingControl"),
    "rear_defrost": (TSP, "/asc/vehicleControl/backDefrostingControl"),
    "wake": (TSP, "/asc/vehicleControl/smsAwaken"),
    "climate_probe": (TSP, REALTIME_PATH),
    "climate_locate": (TSP, "/asc/vehicleControl/vehicleLocation"),
}
_WAKE_ROUTES = frozenset({"wake", "climate_locate"})
# Routes that can physically act on the car: an ambiguous outcome is never a failure.
_PHYSICAL_ROUTES = frozenset({"lock", "climate", "rapid_heat", "rear_defrost"}) | _WAKE_ROUTES
_CLIMATE_WAKE_DELAYS = (2, 3, 5)
_CLIMATE_PROBE_TIMEOUT = 5
_ACCEPTED = frozenset({"000000", "A00079"})
_PREPARATION_SUCCESS = frozenset({"000000", "0", "200"})
_REJECTED = frozenset(
    {
        "A00082",
        "A00084",
        "A07312",
        "A07900",
        "A00089",
        "A00546",
        "A00567",
        "A00000",
        "A00374",
        "A00554",
        "A00604",
        "A00643",
        "A00757",
        "A00285",
        "A00282",
        # Definitive parameter rejections published in the official app's own code
        # table for the conditioning routes: invalid/empty duration, air type and
        # the individual heating switches. A wrong field value is reported, never
        # silently retried with another encoding.
        "A00606",
        "A00613",
        "A00615",
        "A00616",
        "A00617",
        "A00618",
        "A00619",
        "A00620",
        "A00621",
        "A00637",
        "A00638",
        "A00639",
        "A00640",
        "A00769",
        "A00770",
        "A00772",
    }
)


class CommandError(ApiError):
    """Command was not sent or was definitively rejected; safe fixed text only."""


class PinVerificationError(CommandError):
    """PIN check failed or was inconclusive; no physical command was sent."""


class CommandOutcomeUnknown(CommandError):
    """Submission outcome is ambiguous; the caller must not retry automatically."""


class WakeRejected(CommandError):
    """The wake was definitively rejected by the backend."""


class WakeQuotaExceeded(WakeRejected):
    """The backend imposed a wake rate limit or quota."""

    def __init__(self, retry_after: float | None) -> None:
        super().__init__("The backend limited wake requests. Try again later.")
        self.retry_after = retry_after


class PinVerificationCancelled(asyncio.CancelledError):
    """Cancelled during PIN checking; locally block controls before re-raising."""


class CommandCancelled(asyncio.CancelledError):
    """Cancelled during submission; record unknown outcome before re-raising."""


def _encode_pin(pin: str) -> str:
    digest = hashlib.md5(pin.encode("utf-8"), usedforsecurity=False).hexdigest()
    padder = padding.PKCS7(128).padder()
    padded = padder.update(digest.encode("ascii")) + padder.finalize()
    encryptor = Cipher(algorithms.SM4(SM4_KEY), modes.ECB()).encryptor()
    return base64.b64encode(encryptor.update(padded) + encryptor.finalize()).decode(
        "ascii"
    )


def _command_body(
    vin: str, task_id: str, fields: dict[str, str], timestamp: int
) -> dict[str, str]:
    body = {
        **fields,
        "clientType": "1",
        "seq": f"{vin}-{timestamp}",
        "taskId": task_id,
        "vin": vin,
        "appId": "eu-1",
    }
    canonical = "".join(f"{key}={body[key]}&" for key in sorted(body))
    canonical += f"secretKey={TSP_SECRET[::2]}&timestamp={timestamp}"
    body["sign"] = (
        base64.b64encode(hashlib.sha256(canonical.encode()).digest()).decode().upper()
    )
    return body


def _successful(result: dict[str, Any]) -> bool:
    code = result.get("code")
    return (
        not isinstance(code, bool)
        and str(code) in _PREPARATION_SUCCESS
        and result.get("success") is not False
        and result.get("ok") is not False
        and not result.get("error")
    )


def _discovery_contains(result: dict[str, Any], vin: str) -> bool:
    """Require fresh successful discovery to include the explicitly selected VIN."""
    data = result.get("data")
    candidates: list[Any] = []
    if isinstance(data, list):
        candidates.extend(data)
    elif isinstance(data, dict):
        if data.get("vin") or data.get("VIN"):
            candidates.append(data)
        for key in _VEHICLE_LIST_KEYS:
            if isinstance(data.get(key), list):
                candidates.extend(data[key])
    return any(
        isinstance(item, dict) and _valid_vin(item.get("vin") or item.get("VIN")) == vin
        for item in candidates
    )


def valid_control_pin(pin: Any) -> bool:
    return isinstance(pin, str) and re.fullmatch(r"[0-9]{4,8}", pin) is not None


def _permission_integer(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,10}", value):
        return int(value)
    return None


class CommandClient:
    """Narrow explicit commands. A None return means accepted, never completed."""

    def __init__(
        self, api: JaecooApi, session: aiohttp.ClientSession, country_code: str
    ) -> None:
        if not isinstance(country_code, str) or not re.fullmatch(
            r"[1-9][0-9]{0,3}", country_code
        ):
            raise CommandError("Invalid account country code.")
        self._api = api
        self._session = session
        self._country_code = country_code

    def _validate(self, vin: str, pin: str, flag: bool) -> Vehicle:
        if type(flag) is not bool:
            raise CommandError("Command state must be a boolean.")
        if not valid_control_pin(pin):
            raise CommandError(
                "A control PIN of 4 to 8 digits is required; no command was sent."
            )
        try:
            return self._api.get_vehicle(vin)
        except ApiError:
            raise CommandError(
                "Controls require a discovered account vehicle."
            ) from None

    async def _post(
        self, route: str, headers: dict[str, str], body: dict[str, Any]
    ) -> dict[str, Any]:
        if route not in COMMAND_ROUTES:
            raise CommandError("Endpoint is not in the command allowlist.")
        host, path = COMMAND_ROUTES[route]
        physical = route in _PHYSICAL_ROUTES
        failure = CommandOutcomeUnknown if physical else CommandError
        try:
            async with self._session.post(
                host + path,
                headers=headers,
                data=json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode(
                    "utf-8"
                ),
                timeout=aiohttp.ClientTimeout(
                    total=_CLIMATE_PROBE_TIMEOUT if route == "climate_probe" else 40,
                    connect=10,
                ),
                allow_redirects=False,
                ssl=True,
                raise_for_status=False,
            ) as response:
                if route in _WAKE_ROUTES and response.status == 429:
                    raise WakeQuotaExceeded(
                        _retry_after(getattr(response, "headers", {}).get("Retry-After"))
                    )
                if not 200 <= response.status < 300:
                    raise failure(
                        "Backend response did not establish command acceptance."
                    )
                try:
                    result = await response.json()
                except (ValueError, aiohttp.ContentTypeError):
                    raise failure(
                        "Backend returned an unreadable command response."
                    ) from None
                if not isinstance(result, dict):
                    raise failure("Backend returned an unexpected command response.")
                if route in _WAKE_ROUTES and result.get("code") in ("A07312", "429", 429):
                    raise WakeQuotaExceeded(
                        _retry_after(getattr(response, "headers", {}).get("Retry-After"))
                    )
                return result
        except asyncio.CancelledError:
            if physical:
                raise CommandCancelled(
                    "Command submission was cancelled; outcome is unknown."
                ) from None
            raise
        except (aiohttp.ClientError, TimeoutError, ValueError):
            raise failure("Command request outcome could not be established.") from None

    async def _bff(
        self, route: str, credentials: ControlSession, body: dict[str, Any]
    ) -> dict[str, Any]:
        _, path = COMMAND_ROUTES[route]
        return await self._post(
            route,
            _bff_headers(path, self._country_code, credentials.account.access_token),
            body,
        )

    async def _authority(
        self,
        vin: str,
        credentials: ControlSession,
        category: int,
        required: tuple[int, ...] = (),
    ) -> None:
        """Unknown or denied authority sends nothing and never checks the PIN.

        Route-specific required children must be explicitly allowed, not absent.
        The legacy climate gate also respects core 2041 whenever reported.
        """
        result = await self._bff(
            "authority",
            credentials,
            {
                "vin": vin,
                "tUserId": credentials.tuser_id,
                "channelId": "1",
            },
        )
        if not _successful(result):
            raise CommandError("Vehicle control authority could not be established.")
        data = result.get("data")
        permissions = data.get("permissionList") if isinstance(data, dict) else None
        if not isinstance(permissions, list):
            raise CommandError(
                "Vehicle control authority is unknown; no command was sent."
            )
        states: dict[int, int | None] = {}
        for item in permissions:
            if not isinstance(item, dict):
                continue
            identifier = _permission_integer(item.get("id"))
            state = _permission_integer(item.get("state"))
            if identifier is not None:
                # Conflicting duplicates cannot establish permission.
                states[identifier] = (
                    state
                    if identifier not in states or states[identifier] == state
                    else None
                )
        if states.get(category) is None or states[category] <= 0:
            if category == 232:
                raise CommandError(
                    "Dedicated rear defrost requires permission 232 and 2321; authority is denied or unknown. "
                    "No command was sent. The separate rear_defrost_with_climate action requires "
                    "204, 2041 and 20411 and also starts or stops cabin climate."
                )
            raise CommandError(
                "Vehicle control is not known to be authorized; no command was sent."
            )
        if any((states.get(child) or 0) <= 0 for child in required):
            raise CommandError(
                f"Required vehicle permissions {category}/{','.join(str(child) for child in required)} "
                "are denied or unknown; no command was sent."
            )
        if (
            category == 204
            and 2041 in states
            and (states[2041] is None or states[2041] <= 0)
        ):
            raise CommandError(
                "Climate control is not authorized; no command was sent."
            )

    async def _task_id(self, vin: str, pin: str, credentials: ControlSession) -> str:
        for route, body in (("vehicles", {}), ("default", {"vin": vin})):
            result = await self._bff(route, credentials, body)
            if not _successful(result):
                raise CommandError("Vehicle selection failed; no command was sent.")
            if route == "vehicles" and not _discovery_contains(result, vin):
                raise CommandError(
                    "Selected vehicle is absent from current discovery; no command was sent."
                )
        try:
            result = await self._bff(
                "pin",
                credentials,
                {
                    "vin": vin,
                    "tUserId": credentials.tuser_id,
                    "channelId": "1",
                    "password": _encode_pin(pin),
                    "needDecode": 0,
                    "scene": 0,
                    "type": 0,
                },
            )
            data = result.get("data")
            task_id = data.get("taskId") if isinstance(data, dict) else None
            if task_id is None:
                task_id = result.get("taskId")
            if (
                not _successful(result)
                or not isinstance(task_id, str)
                or not task_id.strip()
            ):
                raise PinVerificationError(
                    "PIN verification failed or was inconclusive; no command was sent."
                )
            return task_id
        except asyncio.CancelledError:
            raise PinVerificationCancelled(
                "PIN verification was cancelled; no command was sent."
            ) from None
        except ApiError:
            raise PinVerificationError(
                "PIN verification failed or was inconclusive; no command was sent."
            ) from None

    async def _control_session(self, vin: str) -> ControlSession:
        try:
            return await self._api.async_control_session(vin)
        except ApiError:
            raise CommandError(
                "Control session is unavailable; no command was sent."
            ) from None

    async def async_wake(self, vin: str, *, on_send: Callable[[], None]) -> None:
        """Send one signed wake to a current, explicitly authorized vehicle."""
        credentials = await self._control_session(vin)
        # No dedicated wake permission is established. Require the same positive
        # body-control authority as lock, plus current account discovery; neither
        # a telemetry snapshot nor a token alone establishes write permission.
        await self._authority(vin, credentials, 203)
        discovery = await self._bff("vehicles", credentials, {})
        if not _successful(discovery) or not _discovery_contains(discovery, vin):
            raise CommandError(
                "Current discovery did not establish vehicle access; no wake request was sent."
            )
        timestamp = int(time.time() * 1000)
        headers = _signed_tsp_headers(credentials.user_token, timestamp)
        headers["Accept"] = "application/json, text/plain, */*"
        body = _signed_tsp_body(vin, timestamp)
        on_send()
        result = await self._post("wake", headers, body)
        code = result.get("code")
        if code == "A00084":
            raise WakeRejected("The backend denied the wake request (A00084).")
        if (
            code != "000000"
            or result.get("success") is False
            or result.get("ok") is False
            or result.get("error")
        ):
            raise CommandOutcomeUnknown(
                "Wake acceptance is unknown; do not retry automatically."
            )

    async def _climate_probe(
        self, vin: str, credentials: ControlSession
    ) -> dict[str, Any]:
        timestamp = int(time.time() * 1000)
        return await self._post(
            "climate_probe",
            _signed_tsp_headers(credentials.user_token, timestamp),
            _signed_tsp_body(vin, timestamp),
        )

    @staticmethod
    def _climate_probe_succeeded(result: dict[str, Any]) -> bool:
        # Realtime reads can also return telemetry without an envelope code.
        if result.get("code") is None and _payload(result):
            result = {**result, "code": "000000"}
        return _successful(result)

    async def _wake_for_climate(
        self,
        vin: str,
        credentials: ControlSession,
        task_id: str,
        reserve_wake: Callable[[float | None], None],
    ) -> None:
        probe = await self._climate_probe(vin, credentials)
        # Only the explicit offline response triggers location. Zero HV,
        # absent data, and an old timestamp aren't proof of sleep.
        if probe.get("code") != "A07900":
            if not self._climate_probe_succeeded(probe):
                raise CommandError("Vehicle status check failed; climate was not sent.")
            return
        await self._authority(vin, credentials, 211)
        reserve_wake(None)
        try:
            await self._send_control("climate_locate", vin, credentials, task_id, {})
        except WakeQuotaExceeded as err:
            if err.retry_after is not None:
                reserve_wake(err.retry_after)
            raise CommandError("Wake was rate limited; climate was not sent.") from None
        except CommandOutcomeUnknown:
            raise CommandError(
                "Wake acceptance is unknown; climate was not sent. Do not retry blindly."
            ) from None
        for delay in _CLIMATE_WAKE_DELAYS:
            await asyncio.sleep(delay)
            report = await self._climate_probe(vin, credentials)
            if report.get("code") == "A07900":
                continue
            if not self._climate_probe_succeeded(report):
                raise CommandError("Vehicle status check failed; climate was not sent.")
            if _permission_integer(_payload(report).get("hVoltageState")) in (0, 1):
                # The backend reports vehicle telemetry again. This does not
                # prove that HV is on or that the climate command will work.
                return
        raise CommandError("No vehicle telemetry after wake; climate was not sent.")

    async def _submit(
        self,
        vin: str,
        pin: str,
        category: int,
        route: str,
        fields: dict[str, str],
        *,
        required: tuple[int, ...] = (),
        reserve_wake: Callable[[float | None], None] | None = None,
    ) -> None:
        credentials = await self._control_session(vin)
        await self._authority(vin, credentials, category, required)
        task_id = await self._task_id(vin, pin, credentials)
        if reserve_wake is not None:
            await self._wake_for_climate(vin, credentials, task_id, reserve_wake)
        await self._send_control(route, vin, credentials, task_id, fields)

    async def _send_control(
        self,
        route: str,
        vin: str,
        credentials: ControlSession,
        task_id: str,
        fields: dict[str, str],
    ) -> None:
        timestamp = int(time.time() * 1000)
        result = await self._post(
            route,
            {
                "Authorization": credentials.user_token,
                "timestamp": str(timestamp),
                "Content-Type": "application/json; charset=utf-8",
                "User-Agent": "okhttp/4.9.2",
            },
            _command_body(vin, task_id, fields, timestamp),
        )
        code = result.get("code")
        if isinstance(code, str) and code in _REJECTED:
            raise CommandError(
                f"Vehicle command was rejected ({code}); no automatic retry will be made."
            )
        if (
            not isinstance(code, str)
            or code not in _ACCEPTED
            or result.get("success") is False
            or result.get("ok") is False
            or result.get("error")
        ):
            raise CommandOutcomeUnknown(
                "Vehicle command acceptance is unknown; do not retry automatically."
            )

    def _check_temperature(self, vehicle: Vehicle, temperature: float) -> None:
        """Only discovered bounds; the E5 reports 16-30 and must not be widened."""
        low, high, step = (
            vehicle.min_temperature,
            vehicle.max_temperature,
            vehicle.temperature_step,
        )
        if (
            low is None
            or high is None
            or step not in (0.5, 1.0)
            or not 14 <= low < high <= 33
            or isinstance(temperature, bool)
            or not isinstance(temperature, (int, float))
            or not math.isfinite(temperature)
            or not low <= temperature <= high
            or not math.isclose(
                temperature, round(temperature, 1), rel_tol=0, abs_tol=1e-8
            )
            or not math.isclose(
                (temperature - low) / step,
                round((temperature - low) / step),
                abs_tol=1e-8,
            )
        ):
            raise CommandError(
                "Climate temperature is outside discovered vehicle capabilities."
            )

    def _check_duration(self, vehicle: Vehicle, duration: int) -> None:
        """maxAirDuration is the set of allowed values, so membership, not clamping.

        Discovery publishes no separate heating/defrost duration, so the same
        reported set gates every conditioning route and absence fails closed.
        """
        allowed = vehicle.allowed_air_durations
        if (
            type(duration) is not int
            or not 1 <= duration <= 60
            or not isinstance(allowed, tuple)
            or duration not in allowed
        ):
            raise CommandError(
                "Climate duration is not allowed by discovered vehicle capabilities."
            )

    async def async_lock(self, vin: str, pin: str, locked: bool) -> None:
        self._validate(vin, pin, locked)
        await self._submit(vin, pin, 203, "lock", {"lockType": "0" if locked else "1"})

    async def async_climate(
        self,
        vin: str,
        pin: str,
        on: bool,
        temperature: float,
        duration: int,
        *,
        reserve_wake: Callable[[float | None], None] | None = None,
    ) -> None:
        vehicle = self._validate(vin, pin, on)
        self._check_temperature(vehicle, temperature)
        self._check_duration(vehicle, duration)
        await self._submit(
            vin,
            pin,
            204,
            "climate",
            {
                "airControlType": "1" if on else "0",
                "airType": "1",
                "temperature": f"{temperature:.1f}",
                "times": str(duration),
            },
            reserve_wake=reserve_wake if on else None,
        )

    async def async_rapid_heat(
        self, vin: str, pin: str, on: bool, temperature: float, duration: int
    ) -> None:
        """Official one-touch heating route; its request field is duration, not times.

        The official request also declares optional seat, steering-wheel and
        windscreen/rear-window switches. They are deliberately omitted: this
        integration must not actuate hardware it cannot confirm exists, nor clear
        a switch the driver set in the car. A backend that requires them answers
        with a documented parameter rejection, which is surfaced, never retried.
        """
        vehicle = self._validate(vin, pin, on)
        self._check_temperature(vehicle, temperature)
        self._check_duration(vehicle, duration)
        await self._submit(
            vin,
            pin,
            204,
            "rapid_heat",
            {
                "airControlType": "1" if on else "0",
                "airType": "1",
                "temperature": f"{temperature:.1f}",
                "duration": str(duration),
            },
        )

    async def async_rear_defrost(
        self, vin: str, pin: str, on: bool, duration: int
    ) -> None:
        """Independent rear-window route; its request is backDefrosting plus times."""
        vehicle = self._validate(vin, pin, on)
        self._check_duration(vehicle, duration)
        await self._submit(
            vin,
            pin,
            232,
            "rear_defrost",
            {
                "backDefrosting": "1" if on else "0",
                "times": str(duration),
            },
            required=(2321,),
        )

    async def async_rear_defrost_with_climate(
        self,
        vin: str,
        pin: str,
        on: bool,
        temperature: float,
        duration: int,
        *,
        acknowledge_climate_change: bool,
    ) -> None:
        """Explicit coupled action, never an automatic fallback for the switch.

        Upstream only establishes coupled ON/ON and OFF/OFF semantics. OFF stops
        cabin HVAC too. Do not invent an independent OFF encoding or infer HVAC
        state from stale telemetry.
        """
        vehicle = self._validate(vin, pin, on)
        if acknowledge_climate_change is not True:
            raise CommandError(
                "This route also starts or stops cabin climate; explicit acknowledgement is required."
            )
        self._check_temperature(vehicle, temperature)
        self._check_duration(vehicle, duration)
        await self._submit(
            vin,
            pin,
            204,
            "climate",
            {
                "airControlType": "1" if on else "0",
                "airType": "1",
                "temperature": f"{temperature:.1f}",
                "times": str(duration),
                "backDefrosting": "1" if on else "0",
            },
            required=(2041, 20411),
        )
