"""The HTTP endpoint the phone talks to.

One route, POST /command, holding the connection through wake, poll and send so
Tasker gets the car's real answer rather than an "accepted" it cannot act on. A
cold car adds up to ~40s, so the phone's HTTP timeout must be ~50s and the WSGI
worker timeout must be higher still (see systemd/tesla-voice.service).

Request order is deliberate and matches the design doc: authenticate, parse,
rate limit, allowlist, validate, then take the busy lock. Everything that can
reject a request cheaply runs before anything touches the car.
"""

from __future__ import annotations

import hmac
import logging
import threading
import time
import uuid
from collections import deque
from logging.handlers import RotatingFileHandler
from typing import Any

from flask import Flask, Response, jsonify, request

import registry
from auth import TokenError, TokenStore
from config import Settings, load_settings
from tesla_client import (
    AuthExpired,
    CommandFailed,
    ProxyTimeout,
    TeslaClient,
    VehicleWakeError,
)

log = logging.getLogger("tesla_voice")


class RateLimiter:
    """Sliding-window limiter keyed by the caller's bearer token.

    In-process by design: the busy guard already forces one command at a time,
    so this only has to survive within a single worker (see the worker count in
    the systemd unit).
    """

    def __init__(self, max_requests: int, window_seconds: float) -> None:
        self._max = max_requests
        self._window = window_seconds
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            hits = self._hits.setdefault(key, deque())
            while hits and now - hits[0] > self._window:
                hits.popleft()
            if len(hits) >= self._max:
                return False
            hits.append(now)
            return True


def _configure_logging(settings: Settings) -> None:
    settings.log_file.parent.mkdir(parents=True, exist_ok=True)

    root = logging.getLogger()
    root.setLevel(settings.log_level)
    if any(isinstance(h, RotatingFileHandler) for h in root.handlers):
        return

    fmt = logging.Formatter(
        "%(asctime)s %(levelname)-8s %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S%z",
    )
    file_handler = RotatingFileHandler(
        settings.log_file,
        maxBytes=settings.log_max_bytes,
        backupCount=settings.log_backup_count,
        encoding="utf-8",
    )
    file_handler.setFormatter(fmt)
    root.addHandler(file_handler)

    # Also to stdout so `journalctl -u tesla-voice` shows the same lines.
    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(fmt)
    root.addHandler(stream_handler)


def _bearer_token(req: Any) -> str | None:
    header = req.headers.get("Authorization", "")
    scheme, _, value = header.partition(" ")
    if scheme.lower() != "bearer" or not value.strip():
        return None
    return value.strip()


def _error(status: int, message: str, **extra: Any) -> tuple[Response, int]:
    body = {"ok": False, "error": message}
    body.update(extra)
    return jsonify(body), status


def create_app(
    settings: Settings | None = None,
    token_store: TokenStore | None = None,
    client: TeslaClient | None = None,
    start_tokens: bool = True,
) -> Flask:
    settings = settings or load_settings()
    _configure_logging(settings)

    tokens = token_store or TokenStore(settings)
    if start_tokens:
        # Loads token.json, refreshes once, and arms the refresh-ahead job.
        tokens.start()

    tesla = client or TeslaClient(settings)
    limiter = RateLimiter(settings.rate_limit_max, settings.rate_limit_window)

    # Non-blocking, never queued. Two voice fires during a 30s wake would
    # otherwise start two wake-poll cycles against the same car; a clean "busy"
    # the user can re-say beats a lock that lands after an unknown delay.
    in_flight = threading.Lock()

    app = Flask(__name__)
    app.config["SETTINGS"] = settings

    def _run_steps(steps: list[tuple[str, dict[str, Any]]]) -> Any:
        """Wake the car and run the steps, with one retry on an expired token.

        Refresh-ahead should mean the access token is never stale, but if it is
        the difference between a retry and a failure is a command the user has
        to say twice.
        """
        access_token = tokens.access_token
        try:
            tesla.ensure_online(settings.vin, access_token)
            return tesla.run_steps(settings.vin, access_token, steps)
        except AuthExpired:
            log.warning("Access token rejected; forcing a refresh and retrying once")
            tokens.force_refresh()
            access_token = tokens.access_token
            tesla.ensure_online(settings.vin, access_token)
            return tesla.run_steps(settings.vin, access_token, steps)

    @app.post("/command")
    def command() -> tuple[Response, int]:
        request_id = uuid.uuid4().hex[:8]

        # 1. Authenticate. Constant-time so the token cannot be probed byte by
        #    byte off response timing.
        presented = _bearer_token(request)
        if presented is None or not hmac.compare_digest(
            presented, settings.endpoint_bearer_token
        ):
            log.warning("[%s] rejected: bad or missing bearer token", request_id)
            return _error(401, "unauthorized")

        # 2. Parse. force=True because Tasker does not always set a JSON
        #    Content-Type, and rejecting on that would be a confusing failure.
        payload = request.get_json(force=True, silent=True)
        if not isinstance(payload, dict):
            return _error(400, "body must be a JSON object")
        name = payload.get("command")
        if not isinstance(name, str) or not name.strip():
            return _error(400, "missing 'command'")
        name = name.strip()

        # 3. Rate limit, scoped to the token that presented it.
        if not limiter.allow(presented):
            log.warning("[%s] rejected: rate limited (%s)", request_id, name)
            return _error(
                429,
                f"rate limit is {settings.rate_limit_max} requests per "
                f"{settings.rate_limit_window:.0f}s",
            )

        # 4. Allowlist, before anything reaches the car.
        if not registry.is_known(name):
            log.warning("[%s] rejected: unknown command %r", request_id, name)
            return _error(403, f"command not allowed: {name}")

        # 5. Validate parameters and expand composites into steps.
        try:
            steps = registry.resolve(name, payload)
        except registry.InvalidParams as exc:
            log.warning("[%s] rejected: %s", request_id, exc)
            return _error(400, str(exc))
        except registry.UnknownCommand:
            return _error(403, f"command not allowed: {name}")

        # 6. Busy guard.
        if not in_flight.acquire(blocking=False):
            log.warning("[%s] rejected: another command is in flight", request_id)
            return _error(409, "another command is already running")

        started = time.monotonic()
        step_names = [step[0] for step in steps]
        log.info("[%s] received %s -> %s", request_id, name, step_names)
        try:
            result = _run_steps(steps)
        except VehicleWakeError as exc:
            log.error("[%s] %s failed: %s", request_id, name, exc)
            return _error(503, "vehicle did not wake", detail=str(exc))
        except ProxyTimeout as exc:
            log.error("[%s] %s timed out: %s", request_id, name, exc)
            return _error(504, "proxy timed out", detail=str(exc))
        except CommandFailed as exc:
            log.error("[%s] %s failed: %s", request_id, name, exc)
            return _error(
                502, f"{exc.command} was rejected", detail=exc.detail, step=exc.command
            )
        except AuthExpired as exc:
            log.error("[%s] %s failed after refresh: %s", request_id, name, exc)
            return _error(502, "Tesla rejected the access token", detail=str(exc))
        except TokenError as exc:
            log.error("[%s] %s failed, no usable token: %s", request_id, name, exc)
            return _error(503, "no usable Tesla token", detail=str(exc))
        except Exception as exc:  # noqa: BLE001 - never leak a stack trace to the phone
            log.exception("[%s] %s failed unexpectedly", request_id, name)
            return _error(500, "internal error", detail=str(exc))
        finally:
            # Always, including on every error path above.
            in_flight.release()

        elapsed = time.monotonic() - started
        log.info("[%s] %s ok in %.1fs", request_id, name, elapsed)
        return (
            jsonify(
                {
                    "ok": True,
                    "command": name,
                    "steps": step_names,
                    "elapsed_seconds": round(elapsed, 1),
                    "result": result,
                }
            ),
            200,
        )

    @app.get("/health")
    def health() -> tuple[Response, int]:
        """Unauthenticated liveness check. Carries no secrets."""
        busy = in_flight.locked()
        return (
            jsonify(
                {
                    "status": "ok",
                    "busy": busy,
                    "commands": registry.known_commands(),
                    "token": tokens.status(),
                }
            ),
            200,
        )

    @app.errorhandler(404)
    def not_found(_exc: Any) -> tuple[Response, int]:
        return _error(404, "not found")

    @app.errorhandler(405)
    def method_not_allowed(_exc: Any) -> tuple[Response, int]:
        return _error(405, "method not allowed")

    log.info("Tesla voice command service ready (vin ...%s)", settings.vin[-6:])
    return app


if __name__ == "__main__":
    # Development only. Production runs gunicorn (see systemd/tesla-voice.service).
    create_app().run(host="127.0.0.1", port=8000)
