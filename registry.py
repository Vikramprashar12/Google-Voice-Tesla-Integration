"""The command allowlist and how a spoken command becomes Tesla API calls.

Every command -- native or composite -- resolves to the same thing: an ordered
list of (tesla_command, body) steps. One execution path serves both, so a
composite is just a longer list.

This module is the default-deny gate. Nothing that is not spelled out here can
reach the car, and bodies are rebuilt from validated parameters rather than
forwarded from the request, so an unexpected field in the JSON cannot ride
along to the Fleet API.
"""

from __future__ import annotations

from typing import Any

Step = tuple[str, dict[str, Any]]

# Tesla's Model 3 cabin setpoint range. Checked here so a nonsense temperature
# comes back as a 400 from us rather than a confusing 502 from the car.
MIN_TEMP_C = 15.0
MAX_TEMP_C = 28.0

TRUNK_VALUES = ("front", "rear")

# command -> required parameter names. Empty list means a bare {} body.
NATIVE: dict[str, list[str]] = {
    "door_lock": [],
    "door_unlock": [],
    "flash_lights": [],
    "honk_horn": [],
    "auto_conditioning_start": [],
    "auto_conditioning_stop": [],
    # Plural. `set_temp` (singular) returns 404 from the Fleet API.
    "set_temps": ["driver_temp", "passenger_temp"],
    "actuate_trunk": ["which_trunk"],
}

# Fixed-body composites: every step's body is constant, so resolve() copies it
# as-is regardless of what the caller sent.
COMPOSITE: dict[str, list[Step]] = {
    # Verified live: the Fleet API does not validate vehicle proximity for
    # window_control, so a constant 0.0/0.0 works despite the field names.
    "vent_windows": [
        ("window_control", {"command": "vent", "lat": 0.0, "lon": 0.0}),
    ],
    "close_windows": [
        ("window_control", {"command": "close", "lat": 0.0, "lon": 0.0}),
    ],
}

# Composites whose body depends on a caller-supplied value instead of a fixed
# one. heat_car and cool_car take a single `temp`, applied to both climate
# zones -- the same one-sided target the fixed versions used to hardcode
# (22.0 / 20.0), just caller-specified now. Temperature first, then
# conditioning, so the climate system runs toward the target from the moment
# it starts rather than toward whatever was set before.
TEMP_TARGET_COMMANDS = ("heat_car", "cool_car")


def _temp_target_steps(temp: Any) -> list[Step]:
    target = _coerce_temp("temp", temp)
    return [
        ("set_temps", {"driver_temp": target, "passenger_temp": target}),
        ("auto_conditioning_start", {}),
    ]


class UnknownCommand(Exception):
    """Command is not in the allowlist."""


class InvalidParams(Exception):
    """Command is allowed but its parameters are missing or unusable."""


def is_known(command: str) -> bool:
    return command in COMPOSITE or command in NATIVE or command in TEMP_TARGET_COMMANDS


def known_commands() -> list[str]:
    return sorted({*NATIVE, *COMPOSITE, *TEMP_TARGET_COMMANDS})


def _coerce_temp(name: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise InvalidParams(f"{name} must be a number")
    try:
        temp = float(value)
    except (TypeError, ValueError) as exc:
        raise InvalidParams(f"{name} must be a number, got {value!r}") from exc
    if not MIN_TEMP_C <= temp <= MAX_TEMP_C:
        raise InvalidParams(
            f"{name} must be between {MIN_TEMP_C} and {MAX_TEMP_C} degrees C"
        )
    return temp


def _coerce_trunk(name: str, value: Any) -> str:
    if not isinstance(value, str) or value.lower() not in TRUNK_VALUES:
        raise InvalidParams(f"{name} must be one of {', '.join(TRUNK_VALUES)}")
    return value.lower()


_COERCERS = {
    "driver_temp": _coerce_temp,
    "passenger_temp": _coerce_temp,
    "which_trunk": _coerce_trunk,
}


def _build_native_body(command: str, payload: dict[str, Any]) -> dict[str, Any]:
    required = NATIVE[command]
    missing = [name for name in required if payload.get(name) is None]
    if missing:
        raise InvalidParams(
            f"{command} requires: {', '.join(missing)}"
        )
    return {name: _COERCERS[name](name, payload[name]) for name in required}


def resolve(command: str, payload: dict[str, Any] | None = None) -> list[Step]:
    """Turn an inbound command into the ordered steps to run against the car.

    Raises UnknownCommand for anything outside the allowlist and InvalidParams
    for a known command whose parameters do not hold up. Both are raised before
    any network call happens.
    """
    payload = payload or {}

    if command in TEMP_TARGET_COMMANDS:
        temp = payload.get("temp")
        if temp is None:
            raise InvalidParams(f"{command} requires: temp")
        return _temp_target_steps(temp)

    if command in COMPOSITE:
        # Composite bodies are fixed by the registry, so there is nothing from
        # the request to validate -- the steps are already trusted values.
        return [(name, dict(body)) for name, body in COMPOSITE[command]]

    if command in NATIVE:
        return [(command, _build_native_body(command, payload))]

    raise UnknownCommand(f"unknown command: {command}")
