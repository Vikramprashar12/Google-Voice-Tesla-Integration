"""Endpoint behaviour: the gate order from the design doc, and every error
mapping, checked without touching a car."""

from __future__ import annotations

import threading

import pytest
from conftest import AUTH, BEARER, FakeTeslaClient, FakeTokenStore

from tesla_client import AuthExpired, CommandFailed, ProxyTimeout, VehicleWakeError


def post(app, body, headers=AUTH):
    return app.test_client().post("/command", json=body, headers=headers)


# -- gate 1: authentication -------------------------------------------------


def test_missing_token_is_401(app_factory):
    assert post(app_factory(), {"command": "door_lock"}, headers={}).status_code == 401


def test_wrong_token_is_401(app_factory):
    response = post(
        app_factory(),
        {"command": "door_lock"},
        headers={"Authorization": "Bearer nope-not-the-token"},
    )
    assert response.status_code == 401


def test_auth_is_checked_before_the_command_is_looked_at(app_factory):
    """An unauthenticated caller should not learn which commands exist."""
    client = FakeTeslaClient()
    response = post(app_factory(client=client), {"command": "nonsense"}, headers={})
    assert response.status_code == 401
    assert client.ensure_calls == []


# -- gate 2: parsing --------------------------------------------------------


def test_non_object_body_is_400(app_factory):
    response = post(app_factory(), ["door_lock"])
    assert response.status_code == 400


def test_missing_command_field_is_400(app_factory):
    response = post(app_factory(), {"not_command": "door_lock"})
    assert response.status_code == 400
    assert "command" in response.get_json()["error"]


def test_malformed_json_is_400(app_factory):
    response = app_factory().test_client().post(
        "/command", data="{not json", headers=AUTH
    )
    assert response.status_code == 400


# -- gate 3: rate limit -----------------------------------------------------


def test_sixth_request_in_the_window_is_429(app_factory):
    app = app_factory()
    for _ in range(5):
        assert post(app, {"command": "door_lock"}).status_code == 200
    assert post(app, {"command": "door_lock"}).status_code == 429


# -- gate 4: allowlist ------------------------------------------------------


def test_unknown_command_is_403_and_never_reaches_the_car(app_factory):
    client = FakeTeslaClient()
    response = post(app_factory(client=client), {"command": "vehicle_self_destruct"})
    assert response.status_code == 403
    assert client.ensure_calls == []
    assert client.sent_steps == []


# -- gate 5: parameter validation -------------------------------------------


def test_missing_required_param_is_400_before_any_wake(app_factory):
    client = FakeTeslaClient()
    response = post(
        app_factory(client=client), {"command": "set_temps", "driver_temp": 22.0}
    )
    assert response.status_code == 400
    assert client.ensure_calls == []


# -- gate 6: busy guard -----------------------------------------------------


def test_second_command_while_one_is_in_flight_is_409(app_factory):
    client = FakeTeslaClient()
    client.block = True
    app = app_factory(client=client)
    first: dict[str, int] = {}

    def run_first():
        first["status"] = post(app, {"command": "door_lock"}).status_code

    thread = threading.Thread(target=run_first)
    thread.start()
    try:
        assert client.entered.wait(timeout=5), "first request never started"
        assert post(app, {"command": "honk_horn"}).status_code == 409
    finally:
        client.release.set()
        thread.join(timeout=5)

    assert first["status"] == 200


def test_lock_is_released_after_a_failure(app_factory):
    client = FakeTeslaClient()
    client.ensure_errors = [VehicleWakeError("still asleep")]
    app = app_factory(client=client)

    assert post(app, {"command": "door_lock"}).status_code == 503
    # If the lock leaked on the error path this would be a 409.
    assert post(app, {"command": "door_lock"}).status_code == 200


# -- happy paths ------------------------------------------------------------


def test_native_command_reaches_the_car(app_factory):
    client = FakeTeslaClient()
    response = post(app_factory(client=client), {"command": "door_lock"})

    assert response.status_code == 200
    body = response.get_json()
    assert body["ok"] is True
    assert body["steps"] == ["door_lock"]
    assert body["result"] == client.result
    assert client.sent_steps == [("door_lock", {})]


def test_composite_runs_both_steps_in_order_after_one_wake(app_factory):
    client = FakeTeslaClient()
    response = post(app_factory(client=client), {"command": "heat_car", "temp": 24.0})

    assert response.status_code == 200
    assert response.get_json()["steps"] == ["set_temps", "auto_conditioning_start"]
    assert client.sent_steps == [
        ("set_temps", {"driver_temp": 24.0, "passenger_temp": 24.0}),
        ("auto_conditioning_start", {}),
    ]


def test_heat_car_without_temp_is_400_before_any_wake(app_factory):
    client = FakeTeslaClient()
    response = post(app_factory(client=client), {"command": "heat_car"})

    assert response.status_code == 400
    assert client.ensure_calls == []


def test_parameterised_command_passes_its_params_through(app_factory):
    client = FakeTeslaClient()
    response = post(
        app_factory(client=client),
        {"command": "actuate_trunk", "which_trunk": "front"},
    )
    assert response.status_code == 200
    assert client.sent_steps == [("actuate_trunk", {"which_trunk": "front"})]


# -- error mapping ----------------------------------------------------------


@pytest.mark.parametrize(
    "error,expected_status",
    [
        (VehicleWakeError("never woke"), 503),
        (ProxyTimeout("too slow"), 504),
        (CommandFailed("door_lock", 500, {"error": "vehicle unavailable"}), 502),
        (RuntimeError("something unforeseen"), 500),
    ],
)
def test_failures_map_to_the_documented_status(app_factory, error, expected_status):
    client = FakeTeslaClient()
    client.run_error = error
    response = post(app_factory(client=client), {"command": "door_lock"})
    assert response.status_code == expected_status
    assert response.get_json()["ok"] is False


def test_composite_stops_at_the_first_failed_step(app_factory):
    """set_temps failing must not leave climate running toward the old target."""
    client = FakeTeslaClient()
    client.run_error = CommandFailed("set_temps", 500, {"error": "nope"})
    response = post(app_factory(client=client), {"command": "heat_car", "temp": 24.0})

    assert response.status_code == 502
    assert response.get_json()["step"] == "set_temps"


def test_expired_access_token_is_refreshed_and_retried_once(app_factory):
    client = FakeTeslaClient()
    client.ensure_errors = [AuthExpired("401 from Tesla")]
    tokens = FakeTokenStore()

    response = post(app_factory(client=client, tokens=tokens), {"command": "door_lock"})

    assert response.status_code == 200
    assert tokens.force_refresh_calls == 1
    assert client.ensure_calls == ["access-original", "access-refreshed"]


def test_token_still_rejected_after_refresh_is_502(app_factory):
    client = FakeTeslaClient()
    client.ensure_errors = [AuthExpired("first"), AuthExpired("second")]
    response = post(app_factory(client=client), {"command": "door_lock"})
    assert response.status_code == 502


# -- health -----------------------------------------------------------------


def test_health_needs_no_auth_and_leaks_no_secrets(app_factory):
    response = app_factory().test_client().get("/health")
    assert response.status_code == 200
    body = response.get_json()
    assert body["status"] == "ok"
    assert "heat_car" in body["commands"]
    assert BEARER not in response.get_data(as_text=True)


def test_unknown_route_returns_json_not_html(app_factory):
    response = app_factory().test_client().get("/wat")
    assert response.status_code == 404
    assert response.get_json()["ok"] is False
