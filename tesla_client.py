"""Everything that talks to Tesla: wake handling and signed command sends.

Two outbound paths, and the split is load-bearing:

  * Direct to the Fleet API, bearer token only, no signing -- GET /vehicles and
    POST /wake_up. Reads and wake do not need signatures.
  * Through the local tesla-http-proxy on loopback -- every actual command. The
    2021 Model 3 will not accept an unsigned command, and the proxy is what
    holds the private key that signs it.

No web framework in here. It is requests and a poll loop, so it can be driven
from a script, a test, or the Flask endpoint without changing.
"""

from __future__ import annotations

import logging
import ssl
import time
from typing import Any

import requests
from requests.adapters import HTTPAdapter

from config import Settings

log = logging.getLogger(__name__)

# The literal the Fleet API reports for a car that is awake and ready. A 200
# from wake_up means "wake started", not "awake" -- only this value confirms it.
ONLINE_STATE = "online"


class TeslaError(Exception):
    """Base for anything that went wrong talking to Tesla."""


class AuthExpired(TeslaError):
    """Tesla rejected the access token (401). Refresh and retry once."""


class VehicleWakeError(TeslaError):
    """The car never reached `online` within the poll ceiling."""


class ProxyTimeout(TeslaError):
    """The local proxy did not answer within the timeout."""


class CommandFailed(TeslaError):
    """A command step was rejected by the proxy or by Tesla."""

    def __init__(self, command: str, status: int | None, detail: Any) -> None:
        super().__init__(f"{command} failed: HTTP {status} {detail}")
        self.command = command
        self.status = status
        self.detail = detail


class _PinnedCertAdapter(HTTPAdapter):
    """Trust exactly one self-signed certificate, and skip hostname matching.

    Tesla's documented command for the proxy cert produces CN=localhost with no
    subjectAltName, and urllib3 v2 removed the commonName fallback -- so normal
    hostname verification cannot succeed against a stock proxy cert no matter
    what is passed to `verify`. Pinning that one certificate as the only trust
    root is the control that actually matters here; hostname matching adds
    nothing on a loopback connection to a cert we already pinned.

    Regenerate the cert with a SAN (see README) and set
    PROXY_TLS_CHECK_HOSTNAME=true to get hostname matching back.
    """

    def __init__(self, cert_path: str, **kwargs: Any) -> None:
        self._ssl_context = ssl.create_default_context(cafile=cert_path)
        self._ssl_context.check_hostname = False
        self._ssl_context.verify_mode = ssl.CERT_REQUIRED
        super().__init__(**kwargs)

    def init_poolmanager(self, *args: Any, **kwargs: Any) -> Any:
        kwargs["ssl_context"] = self._ssl_context
        return super().init_poolmanager(*args, **kwargs)

    def proxy_manager_for(self, *args: Any, **kwargs: Any) -> Any:
        kwargs["ssl_context"] = self._ssl_context
        return super().proxy_manager_for(*args, **kwargs)


def _build_proxy_session(settings: Settings) -> requests.Session:
    session = requests.Session()
    if not settings.proxy_verify_ssl:
        log.warning(
            "Proxy TLS verification is DISABLED (PROXY_VERIFY_SSL=false). "
            "Set PROXY_TLS_CERT instead so the proxy cert is pinned."
        )
        session.verify = False
    elif settings.proxy_tls_cert is not None and not settings.proxy_tls_check_hostname:
        session.mount(
            settings.proxy_base + "/", _PinnedCertAdapter(str(settings.proxy_tls_cert))
        )
        session.verify = str(settings.proxy_tls_cert)
    else:
        session.verify = settings.proxy_verify
    return session


class TeslaClient:
    """Wake the car, then run signed commands against it."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._fleet = requests.Session()
        self._proxy = _build_proxy_session(settings)

    # -- direct Fleet API calls -----------------------------------------

    def _fleet_get_state(self, vin: str, access_token: str) -> str | None:
        """Return this VIN's state from GET /vehicles, or None if not listed."""
        url = f"{self._settings.fleet_api_base}/api/1/vehicles"
        response = self._fleet.get(
            url,
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=self._settings.fleet_timeout,
        )
        if response.status_code == 401:
            raise AuthExpired("Fleet API rejected the access token")
        if not response.ok:
            raise VehicleWakeError(
                f"GET /vehicles returned HTTP {response.status_code}: "
                f"{response.text.strip()[:200]}"
            )

        vehicles = (response.json() or {}).get("response") or []
        for vehicle in vehicles:
            if vehicle.get("vin") == vin:
                return vehicle.get("state")
        return None

    def _fleet_wake(self, vin: str, access_token: str) -> None:
        url = f"{self._settings.fleet_api_base}/api/1/vehicles/{vin}/wake_up"
        response = self._fleet.post(
            url,
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=self._settings.fleet_timeout,
        )
        if response.status_code == 401:
            raise AuthExpired("Fleet API rejected the access token on wake_up")
        if not response.ok:
            raise VehicleWakeError(
                f"wake_up returned HTTP {response.status_code}: "
                f"{response.text.strip()[:200]}"
            )

    def ensure_online(self, vin: str, access_token: str) -> None:
        """Check state, and if the car is asleep wake it and wait for it.

        Check-then-wake rather than send-and-recover: a sleeping car rejects the
        first command with a 500, and waiting to hit that error means every cold
        command burns a failed send before it starts waking.

        Raises VehicleWakeError if the car never reports `online`. The caller
        maps that to a 503; nothing here returns a status to inspect.
        """
        settings = self._settings

        try:
            state = self._fleet_get_state(vin, access_token)
        except requests.RequestException as exc:
            raise VehicleWakeError(f"Fleet API unreachable: {exc}") from exc

        if state is None:
            raise VehicleWakeError(
                f"VIN {vin} is not in this account's vehicle list -- check VEHICLE_VIN."
            )
        if state == ONLINE_STATE:
            log.info("Vehicle already online, skipping wake")
            return

        log.info("Vehicle state is %r, sending wake_up", state)
        try:
            self._fleet_wake(vin, access_token)

            # wake_up answers ~200 almost immediately while the car stays asleep
            # for another 10-30s, so the polled state is the only real signal.
            for attempt in range(1, settings.wake_poll_attempts + 1):
                time.sleep(settings.wake_poll_interval)
                state = self._fleet_get_state(vin, access_token)
                if state == ONLINE_STATE:
                    log.info("Vehicle online after %d poll(s)", attempt)
                    return
                log.debug("Poll %d/%d: state=%r", attempt, settings.wake_poll_attempts, state)
        except requests.RequestException as exc:
            raise VehicleWakeError(f"Fleet API unreachable during wake: {exc}") from exc

        ceiling = settings.wake_poll_attempts * settings.wake_poll_interval
        raise VehicleWakeError(
            f"Vehicle did not come online within {ceiling:.0f}s (last state: {state!r})"
        )

    # -- signed commands through the local proxy -------------------------

    def send_command(
        self, vin: str, access_token: str, command: str, body: dict[str, Any]
    ) -> Any:
        """POST one command to the proxy, which signs it and forwards it."""
        url = f"{self._settings.proxy_base}/api/1/vehicles/{vin}/command/{command}"
        log.info("Sending %s to proxy", command)
        try:
            response = self._proxy.post(
                url,
                json=body,
                headers={"Authorization": f"Bearer {access_token}"},
                timeout=self._settings.proxy_timeout,
            )
        except requests.Timeout as exc:
            raise ProxyTimeout(
                f"{command} exceeded the {self._settings.proxy_timeout:.0f}s proxy timeout"
            ) from exc
        except requests.RequestException as exc:
            # Connection refused means the proxy container is down; it is an
            # upstream failure, not a timeout.
            raise CommandFailed(command, None, f"proxy unreachable: {exc}") from exc

        if response.status_code == 401:
            raise AuthExpired(f"Proxy rejected the access token on {command}")

        try:
            payload = response.json()
        except ValueError:
            payload = response.text.strip()[:500]

        if not response.ok:
            raise CommandFailed(command, response.status_code, payload)

        # The proxy answers 200 with {"response": {"result": false, "reason": ...}}
        # when the car itself refused, so a 200 is not on its own a success.
        result = payload.get("response") if isinstance(payload, dict) else None
        if isinstance(result, dict) and result.get("result") is False:
            raise CommandFailed(command, response.status_code, result)

        log.info("%s accepted by the car", command)
        return payload

    def run_steps(
        self, vin: str, access_token: str, steps: list[tuple[str, dict[str, Any]]]
    ) -> Any:
        """Run an ordered step list, stopping at the first failure.

        A composite that half-applied is worse than one that stopped loudly:
        starting conditioning after the setpoint failed would run the car toward
        the wrong temperature.
        """
        result: Any = None
        for command, body in steps:
            result = self.send_command(vin, access_token, command, body)
        return result
