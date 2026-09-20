"""Wake handling and command sending, with Tesla replaced by scripted replies.

The wake loop is the part that is hardest to exercise for real -- it needs a
genuinely sleeping car and up to 30s per run -- so it gets the most coverage
here.
"""

from __future__ import annotations

import pytest
import requests
from conftest import VIN, FakeResponse

from tesla_client import (
    AuthExpired,
    CommandFailed,
    ProxyTimeout,
    TeslaClient,
    VehicleWakeError,
)


class FakeFleetSession:
    """Serves one state per GET /vehicles, repeating the last one forever."""

    def __init__(self, states: list[str]) -> None:
        self._states = list(states)
        self.get_calls = 0
        self.wake_calls = 0
        self.get_status = 200
        self.include_vehicle = True
        self.get_raises: Exception | None = None

    def get(self, url, headers=None, timeout=None):
        self.get_calls += 1
        if self.get_raises is not None:
            raise self.get_raises
        if self.get_status != 200:
            return FakeResponse(self.get_status, text="upstream boom")
        if not self.include_vehicle:
            return FakeResponse(200, {"response": []})
        state = self._states.pop(0) if len(self._states) > 1 else self._states[0]
        return FakeResponse(200, {"response": [{"vin": VIN, "state": state}]})

    def post(self, url, headers=None, timeout=None):
        self.wake_calls += 1
        return FakeResponse(200, {"response": {"result": True}})


class FakeProxySession:
    def __init__(self, replies: list) -> None:
        self._replies = list(replies)
        self.calls: list[tuple[str, dict]] = []

    def post(self, url, json=None, headers=None, timeout=None):
        self.calls.append((url, json))
        reply = self._replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def build(settings, fleet=None, proxy=None) -> TeslaClient:
    client = TeslaClient(settings)
    if fleet is not None:
        client._fleet = fleet
    if proxy is not None:
        client._proxy = proxy
    return client


OK_REPLY = FakeResponse(200, {"response": {"result": True, "reason": ""}})


# -- ensure_online ----------------------------------------------------------


def test_online_car_is_not_woken(settings):
    fleet = FakeFleetSession(["online"])
    build(settings, fleet=fleet).ensure_online(VIN, "token")

    assert fleet.wake_calls == 0
    assert fleet.get_calls == 1


def test_sleeping_car_is_woken_then_polled_until_online(settings):
    fleet = FakeFleetSession(["asleep", "asleep", "online"])
    build(settings, fleet=fleet).ensure_online(VIN, "token")

    assert fleet.wake_calls == 1
    # One state check up front, then two polls to see it come online.
    assert fleet.get_calls == 3


def test_car_that_never_wakes_raises_after_the_poll_ceiling(settings):
    fleet = FakeFleetSession(["asleep"])
    with pytest.raises(VehicleWakeError) as exc:
        build(settings, fleet=fleet).ensure_online(VIN, "token")

    assert fleet.wake_calls == 1
    # Initial check plus wake_poll_attempts polls.
    assert fleet.get_calls == 1 + settings.wake_poll_attempts
    assert "did not come online" in str(exc.value)


def test_offline_counts_as_asleep_and_triggers_a_wake(settings):
    """Only the literal "online" means ready; anything else gets woken."""
    fleet = FakeFleetSession(["offline", "online"])
    build(settings, fleet=fleet).ensure_online(VIN, "token")
    assert fleet.wake_calls == 1


def test_vin_missing_from_the_account_is_reported_clearly(settings):
    fleet = FakeFleetSession(["online"])
    fleet.include_vehicle = False
    with pytest.raises(VehicleWakeError) as exc:
        build(settings, fleet=fleet).ensure_online(VIN, "token")

    assert "VEHICLE_VIN" in str(exc.value)
    assert fleet.wake_calls == 0


def test_401_from_the_fleet_api_asks_for_a_refresh(settings):
    fleet = FakeFleetSession(["online"])
    fleet.get_status = 401
    with pytest.raises(AuthExpired):
        build(settings, fleet=fleet).ensure_online(VIN, "token")


def test_unreachable_fleet_api_is_a_wake_failure(settings):
    fleet = FakeFleetSession(["online"])
    fleet.get_raises = requests.ConnectionError("dns is having a day")
    with pytest.raises(VehicleWakeError):
        build(settings, fleet=fleet).ensure_online(VIN, "token")


# -- send_command -----------------------------------------------------------


def test_command_goes_to_the_proxy_by_vin(settings):
    proxy = FakeProxySession([OK_REPLY])
    result = build(settings, proxy=proxy).send_command(
        VIN, "token", "set_temps", {"driver_temp": 22.0, "passenger_temp": 22.0}
    )

    url, body = proxy.calls[0]
    assert url == f"https://localhost:4443/api/1/vehicles/{VIN}/command/set_temps"
    assert body == {"driver_temp": 22.0, "passenger_temp": 22.0}
    assert result == OK_REPLY.json()


def test_a_200_saying_result_false_is_still_a_failure(settings):
    """The proxy answers 200 when the car itself refuses the command."""
    proxy = FakeProxySession(
        [FakeResponse(200, {"response": {"result": False, "reason": "not_in_park"}})]
    )
    with pytest.raises(CommandFailed) as exc:
        build(settings, proxy=proxy).send_command(VIN, "token", "door_lock", {})

    assert exc.value.detail["reason"] == "not_in_park"


def test_sleeping_car_error_from_the_proxy_is_a_command_failure(settings):
    asleep = FakeResponse(
        500,
        {"response": None, "error": "vehicle unavailable: vehicle is offline or asleep"},
    )
    proxy = FakeProxySession([asleep])
    with pytest.raises(CommandFailed) as exc:
        build(settings, proxy=proxy).send_command(VIN, "token", "door_lock", {})

    assert exc.value.status == 500


def test_proxy_timeout_is_distinct_from_a_rejection(settings):
    proxy = FakeProxySession([requests.Timeout("too slow")])
    with pytest.raises(ProxyTimeout):
        build(settings, proxy=proxy).send_command(VIN, "token", "door_lock", {})


def test_proxy_down_is_a_command_failure_not_a_timeout(settings):
    proxy = FakeProxySession([requests.ConnectionError("connection refused")])
    with pytest.raises(CommandFailed) as exc:
        build(settings, proxy=proxy).send_command(VIN, "token", "door_lock", {})

    assert exc.value.status is None
    assert "unreachable" in str(exc.value)


def test_401_from_the_proxy_asks_for_a_refresh(settings):
    proxy = FakeProxySession([FakeResponse(401, text="expired")])
    with pytest.raises(AuthExpired):
        build(settings, proxy=proxy).send_command(VIN, "token", "door_lock", {})


# -- run_steps --------------------------------------------------------------


def test_run_steps_sends_every_step_in_order(settings):
    proxy = FakeProxySession([OK_REPLY, OK_REPLY])
    build(settings, proxy=proxy).run_steps(
        VIN,
        "token",
        [
            ("set_temps", {"driver_temp": 22.0, "passenger_temp": 22.0}),
            ("auto_conditioning_start", {}),
        ],
    )
    assert [url.rsplit("/", 1)[-1] for url, _ in proxy.calls] == [
        "set_temps",
        "auto_conditioning_start",
    ]


def test_run_steps_stops_at_the_first_failure(settings):
    proxy = FakeProxySession([FakeResponse(500, {"error": "nope"}), OK_REPLY])
    with pytest.raises(CommandFailed):
        build(settings, proxy=proxy).run_steps(
            VIN,
            "token",
            [
                ("set_temps", {"driver_temp": 22.0, "passenger_temp": 22.0}),
                ("auto_conditioning_start", {}),
            ],
        )
    assert len(proxy.calls) == 1
