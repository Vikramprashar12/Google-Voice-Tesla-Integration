"""Shared fixtures and stand-ins for Tesla.

Nothing here touches the network or the real token.json: the point is to be
able to exercise wake handling, composites and every error mapping without a
car, a proxy, or a live token.
"""

from __future__ import annotations

import sys
import threading
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import Settings  # noqa: E402

BEARER = "test-token-0123456789abcdef"
AUTH = {"Authorization": f"Bearer {BEARER}"}
# Deliberately not the real vehicle. Tests only need a well-formed VIN, and
# this repo is public.
VIN = "5YJ3E1EA7NF000000"


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        client_id="test-client-id",
        client_secret="test-client-secret",
        token_url="https://auth.example.test/oauth2/v3/token",
        fleet_api_base="https://fleet.example.test",
        vin=VIN,
        proxy_base="https://localhost:4443",
        proxy_tls_cert=None,
        proxy_verify_ssl=False,
        proxy_tls_check_hostname=False,
        endpoint_bearer_token=BEARER,
        rate_limit_max=5,
        rate_limit_window=60.0,
        token_file=tmp_path / "token.json",
        refresh_buffer_seconds=1800.0,
        min_refresh_delay_seconds=60.0,
        proxy_timeout=10.0,
        fleet_timeout=15.0,
        # Zero interval keeps the poll loop instant in tests while still
        # running the same number of iterations.
        wake_poll_interval=0.0,
        wake_poll_attempts=3,
        log_file=tmp_path / "logs" / "test.log",
        log_max_bytes=10_000,
        log_backup_count=1,
        log_level="CRITICAL",
    )


class FakeTokenStore:
    def __init__(self, token: str = "access-original") -> None:
        self._token = token
        self.force_refresh_calls = 0

    @property
    def access_token(self) -> str:
        return self._token

    def force_refresh(self) -> bool:
        self.force_refresh_calls += 1
        self._token = "access-refreshed"
        return True

    def status(self) -> dict[str, Any]:
        return {"has_access_token": True, "expires_in_seconds": 3600}


class FakeTeslaClient:
    """Records what the endpoint asked for, and raises what a test wants."""

    def __init__(self) -> None:
        self.ensure_calls: list[str] = []
        self.sent_steps: list[tuple[str, dict[str, Any]]] = []
        self.ensure_errors: list[BaseException] = []
        self.run_error: BaseException | None = None
        self.result: Any = {"response": {"result": True, "reason": ""}}
        self.entered = threading.Event()
        self.release = threading.Event()
        self.block = False

    def ensure_online(self, vin: str, access_token: str) -> None:
        self.ensure_calls.append(access_token)
        self.entered.set()
        if self.block:
            self.release.wait(timeout=5)
        if self.ensure_errors:
            raise self.ensure_errors.pop(0)

    def run_steps(
        self, vin: str, access_token: str, steps: list[tuple[str, dict[str, Any]]]
    ) -> Any:
        self.sent_steps.extend(steps)
        if self.run_error is not None:
            raise self.run_error
        return self.result


class FakeResponse:
    def __init__(
        self, status_code: int = 200, payload: Any = None, text: str = ""
    ) -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = text or ""

    @property
    def ok(self) -> bool:
        return 200 <= self.status_code < 300

    def json(self) -> Any:
        if self._payload is None:
            raise ValueError("no json body")
        return self._payload


@pytest.fixture
def app_factory(settings: Settings):
    """Build the Flask app with stand-ins, skipping token loading entirely."""
    from app import create_app

    def build(client: FakeTeslaClient | None = None, tokens: FakeTokenStore | None = None):
        app = create_app(
            settings=settings,
            token_store=tokens or FakeTokenStore(),
            client=client or FakeTeslaClient(),
            start_tokens=False,
        )
        app.config["TESTING"] = True
        return app

    return build
