"""The allowlist is the only thing standing between a voice command and the
car, so these cover both what it lets through and what it refuses."""

from __future__ import annotations

import pytest

import registry


def test_native_no_param_command_resolves_to_empty_body():
    assert registry.resolve("door_lock") == [("door_lock", {})]


def test_set_temps_coerces_to_floats():
    steps = registry.resolve("set_temps", {"driver_temp": 21, "passenger_temp": "22.5"})
    assert steps == [("set_temps", {"driver_temp": 21.0, "passenger_temp": 22.5})]


def test_set_temps_missing_param_is_rejected():
    with pytest.raises(registry.InvalidParams) as exc:
        registry.resolve("set_temps", {"driver_temp": 22.0})
    assert "passenger_temp" in str(exc.value)


@pytest.mark.parametrize("temp", [5.0, 40.0, "warm", None, True])
def test_set_temps_rejects_unusable_temperatures(temp):
    with pytest.raises(registry.InvalidParams):
        registry.resolve("set_temps", {"driver_temp": temp, "passenger_temp": 22.0})


@pytest.mark.parametrize("value,expected", [("front", "front"), ("REAR", "rear")])
def test_actuate_trunk_accepts_either_trunk(value, expected):
    assert registry.resolve("actuate_trunk", {"which_trunk": value}) == [
        ("actuate_trunk", {"which_trunk": expected})
    ]


def test_actuate_trunk_rejects_anything_else():
    with pytest.raises(registry.InvalidParams):
        registry.resolve("actuate_trunk", {"which_trunk": "roof"})


def test_unknown_command_is_rejected():
    with pytest.raises(registry.UnknownCommand):
        registry.resolve("open_frunk_and_drive_away")


def test_heat_car_applies_the_caller_temp_to_both_zones_before_starting_climate():
    assert registry.resolve("heat_car", {"temp": 24.0}) == [
        ("set_temps", {"driver_temp": 24.0, "passenger_temp": 24.0}),
        ("auto_conditioning_start", {}),
    ]


def test_cool_car_applies_the_caller_temp_to_both_zones():
    steps = registry.resolve("cool_car", {"temp": 19.0})
    assert steps[0] == ("set_temps", {"driver_temp": 19.0, "passenger_temp": 19.0})
    assert steps[1][0] == "auto_conditioning_start"


def test_heat_car_without_temp_is_rejected():
    with pytest.raises(registry.InvalidParams) as exc:
        registry.resolve("heat_car")
    assert "temp" in str(exc.value)


def test_cool_car_without_temp_is_rejected():
    with pytest.raises(registry.InvalidParams):
        registry.resolve("cool_car", {})


@pytest.mark.parametrize("temp", [5.0, 40.0, "warm", None, True])
def test_heat_car_rejects_unusable_temperatures(temp):
    with pytest.raises(registry.InvalidParams):
        registry.resolve("heat_car", {"temp": temp})


def test_vent_windows_resolves_to_window_control():
    assert registry.resolve("vent_windows") == [
        ("window_control", {"command": "vent", "lat": 0.0, "lon": 0.0})
    ]


def test_close_windows_resolves_to_window_control():
    assert registry.resolve("close_windows") == [
        ("window_control", {"command": "close", "lat": 0.0, "lon": 0.0})
    ]


def test_fixed_composite_params_cannot_be_overridden_by_the_caller():
    steps = registry.resolve("vent_windows", {"command": "close"})
    assert steps[0][1]["command"] == "vent"


def test_unexpected_fields_are_not_forwarded_to_the_car():
    steps = registry.resolve(
        "door_lock", {"command": "door_lock", "surprise": "payload"}
    )
    assert steps == [("door_lock", {})]


def test_fixed_composite_steps_are_copies():
    """A caller mutating returned steps must not corrupt the registry."""
    first = registry.resolve("vent_windows")
    first[0][1]["lat"] = 99.0
    assert registry.resolve("vent_windows")[0][1]["lat"] == 0.0
