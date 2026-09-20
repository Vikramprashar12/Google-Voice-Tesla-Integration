"""Token rotation, persistence, and refresh-ahead timing.

The failure this guards against is the expensive one: losing a rotated refresh
token and having to redo the browser authorisation by hand.
"""

from __future__ import annotations

import json
import time

import pytest
import requests

from auth import TokenError, TokenStore


class FakeTokenResponse:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text

    @property
    def ok(self):
        return 200 <= self.status_code < 300

    def json(self):
        return self._payload


def seed(settings, access="access-1", refresh="refresh-1", **extra):
    payload = {"access_token": access, "refresh_token": refresh, **extra}
    settings.token_file.write_text(json.dumps(payload))
    return payload


@pytest.fixture
def fake_post(monkeypatch):
    """Stand in for Tesla's token endpoint, recording what was sent."""
    calls: list[dict] = []
    replies: list = []

    def post(url, data=None, timeout=None):
        calls.append(data or {})
        reply = replies.pop(0) if replies else FakeTokenResponse(
            200, {"access_token": "access-2", "refresh_token": "refresh-2",
                  "expires_in": 28800}
        )
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(requests, "post", post)
    post.calls = calls  # type: ignore[attr-defined]
    post.replies = replies  # type: ignore[attr-defined]
    return post


def test_load_reads_the_stored_tokens(settings):
    seed(settings)
    store = TokenStore(settings)
    store.load()
    assert store.access_token == "access-1"


def test_load_without_a_refresh_token_fails_loudly(settings):
    settings.token_file.write_text(json.dumps({"access_token": "access-1"}))
    with pytest.raises(TokenError, match="refresh_token"):
        TokenStore(settings).load()


def test_missing_token_file_names_the_file(settings):
    with pytest.raises(TokenError, match="not found"):
        TokenStore(settings).load()


def test_refresh_sends_the_stored_refresh_token(settings, fake_post):
    seed(settings)
    store = TokenStore(settings)
    store.load()
    store.refresh()

    sent = fake_post.calls[0]
    assert sent["grant_type"] == "refresh_token"
    assert sent["refresh_token"] == "refresh-1"
    assert sent["audience"] == settings.fleet_api_base


def test_refresh_persists_both_rotated_tokens(settings, fake_post):
    """Saving only the access token is what kills the next refresh."""
    seed(settings)
    store = TokenStore(settings)
    store.load()
    store.refresh()

    saved = json.loads(settings.token_file.read_text())
    assert saved["access_token"] == "access-2"
    assert saved["refresh_token"] == "refresh-2"
    assert saved["expires_at"] > time.time()
    assert store.access_token == "access-2"


def test_a_rejected_refresh_leaves_the_stored_token_alone(settings, fake_post):
    """Tesla refusing means no rotation happened, so the old token is still live."""
    seed(settings)
    fake_post.replies.append(FakeTokenResponse(401, text="invalid authentication"))
    store = TokenStore(settings)
    store.load()

    with pytest.raises(TokenError, match="401"):
        store.refresh()

    assert json.loads(settings.token_file.read_text())["refresh_token"] == "refresh-1"


def test_a_network_failure_leaves_the_stored_token_alone(settings, fake_post):
    seed(settings)
    fake_post.replies.append(requests.ConnectionError("no route to host"))
    store = TokenStore(settings)
    store.load()

    with pytest.raises(TokenError):
        store.refresh()

    assert json.loads(settings.token_file.read_text())["refresh_token"] == "refresh-1"


def test_a_response_missing_tokens_does_not_overwrite_the_file(settings, fake_post):
    seed(settings)
    fake_post.replies.append(FakeTokenResponse(200, {"access_token": "access-2"}))
    store = TokenStore(settings)
    store.load()

    with pytest.raises(TokenError, match="missing tokens"):
        store.refresh()

    assert json.loads(settings.token_file.read_text())["refresh_token"] == "refresh-1"


def test_forced_refresh_is_skipped_right_after_one_just_happened(settings, fake_post):
    """A burst of 401s must not rotate the refresh token several times over."""
    seed(settings)
    store = TokenStore(settings)
    store.load()
    store.refresh()

    assert store.force_refresh() is False
    assert len(fake_post.calls) == 1


def test_next_refresh_is_scheduled_one_buffer_before_expiry(settings):
    store = TokenStore(settings)
    # 8h lifetime, 30min buffer -> 7.5h from now.
    assert store._next_delay(28800.0) == 28800.0 - settings.refresh_buffer_seconds


def test_a_short_expires_in_is_floored_instead_of_looping(settings):
    """A tiny or malformed expires_in would otherwise mean refresh-on-repeat."""
    assert TokenStore(settings)._next_delay(10.0) == settings.min_refresh_delay_seconds


def test_token_file_is_written_atomically(settings, fake_post, monkeypatch):
    """A crash mid-write must not truncate the only copy of a live token."""
    seed(settings)
    store = TokenStore(settings)
    store.load()

    real_replace = __import__("os").replace
    calls = {"n": 0}

    def counting_replace(src, dst):
        calls["n"] += 1
        return real_replace(src, dst)

    monkeypatch.setattr("auth.os.replace", counting_replace)
    store.refresh()

    assert calls["n"] == 1
    assert not list(settings.token_file.parent.glob(".token-*.tmp"))
