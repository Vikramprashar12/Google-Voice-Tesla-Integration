"""Tesla OAuth token storage and the refresh-ahead scheduler.

Tesla rotates refresh tokens: every successful refresh returns a NEW
refresh_token and immediately invalidates the one that was sent. That makes the
write the most dangerous part of this module -- if the new token is lost after
the server has already accepted the request, the old one is dead too and the
only way back is a full manual browser re-authorisation.

So the write is atomic (temp file -> fsync -> os.replace), and if it fails
anyway the new tokens go to the log at CRITICAL so they can be recovered by
hand rather than lost.

Refresh is proactive rather than on-demand: a one-shot job fires 30 minutes
before expiry and schedules its own successor from the expires_in it just got
back. An interval trigger would drift away from the real expiry the first time
Tesla returned a different lifetime.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests
from apscheduler.schedulers.background import BackgroundScheduler

from config import Settings

log = logging.getLogger(__name__)

# A 401 retry forces a refresh. Without a floor, a burst of 401s could rotate
# the refresh token several times in a row for no benefit.
MIN_SECONDS_BETWEEN_FORCED_REFRESHES = 30.0

# Backoff for a refresh that failed for a reason that might clear up.
RETRY_BACKOFF_START = 60.0
RETRY_BACKOFF_MAX = 1800.0


class TokenError(RuntimeError):
    """Tokens could not be loaded or refreshed."""


def write_tokens_atomically(path: Path, payload: dict[str, Any]) -> None:
    """Write payload to path so a crash can never leave it truncated.

    A plain open(path, "w") truncates immediately, so an interruption between
    truncate and write destroys the only copy of a token Tesla has already
    invalidated. Writing a temp file in the same directory and renaming it over
    the target makes the swap atomic: the file is either fully old or fully new.
    """
    directory = os.path.dirname(os.path.abspath(path))
    fd, temp_path = tempfile.mkstemp(dir=directory, prefix=".token-", suffix=".tmp")
    try:
        # 0600 -- these are bearer credentials, not world-readable data.
        os.chmod(temp_path, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump(payload, handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    except BaseException:
        # Best effort cleanup; the original file is still intact at this point.
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise


class TokenStore:
    """Holds the current Tesla tokens and keeps the access token fresh.

    Reads happen on request threads while the scheduler thread rotates, so all
    access to the token state goes through one lock.
    """

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._lock = threading.RLock()
        self._access_token: str | None = None
        self._refresh_token: str | None = None
        self._expires_at: float | None = None
        self._last_refresh_at: float = 0.0
        self._scheduler: BackgroundScheduler | None = None
        self._retry_delay = RETRY_BACKOFF_START

    # -- state -----------------------------------------------------------

    @property
    def access_token(self) -> str:
        with self._lock:
            if not self._access_token:
                raise TokenError(
                    f"No access token loaded from {self._settings.token_file}."
                )
            return self._access_token

    @property
    def expires_at(self) -> float | None:
        with self._lock:
            return self._expires_at

    def status(self) -> dict[str, Any]:
        """Non-secret view of the token state, for /health."""
        with self._lock:
            expires_at = self._expires_at
            return {
                "has_access_token": bool(self._access_token),
                "expires_at": (
                    datetime.fromtimestamp(expires_at, timezone.utc).isoformat()
                    if expires_at
                    else None
                ),
                "expires_in_seconds": (
                    max(0, int(expires_at - time.time())) if expires_at else None
                ),
            }

    # -- persistence -----------------------------------------------------

    def load(self) -> None:
        """Read token.json. This is what lets the app survive a restart with a
        live refresh token rather than the dead original."""
        path = self._settings.token_file
        try:
            with open(path) as handle:
                tokens = json.load(handle)
        except FileNotFoundError as exc:
            raise TokenError(
                f"{path} not found -- run the initial authorisation first "
                "(see SETUP.md phase 1)."
            ) from exc
        except json.JSONDecodeError as exc:
            raise TokenError(f"{path} is not valid JSON ({exc}).") from exc

        refresh_token = tokens.get("refresh_token")
        if not refresh_token:
            raise TokenError(f"No 'refresh_token' key in {path}; cannot refresh.")

        with self._lock:
            self._access_token = tokens.get("access_token")
            self._refresh_token = refresh_token
            # Older token.json files predate this field; treat them as unknown
            # rather than expired, the first refresh fills it in.
            self._expires_at = tokens.get("expires_at")

    def _save(self, access_token: str, refresh_token: str, expires_at: float) -> None:
        payload = {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "expires_at": expires_at,
        }
        try:
            write_tokens_atomically(self._settings.token_file, payload)
        except OSError:
            # Last line of defence against a silent lockout: these tokens are
            # live and unsaved, so emit them rather than let them evaporate.
            log.critical(
                "FAILED to write %s. Save these by hand or you will have to "
                "re-authorise: %s",
                self._settings.token_file,
                json.dumps(payload, indent=2),
            )
            raise

    # -- refresh ---------------------------------------------------------

    def refresh(self) -> float:
        """Rotate the tokens. Returns the new lifetime in seconds.

        Serialised by the same lock as reads: a rotation must not be visible
        half-applied, and two concurrent refreshes would kill each other's
        refresh token.
        """
        with self._lock:
            current_refresh_token = self._refresh_token
            if not current_refresh_token:
                raise TokenError("No refresh token loaded; cannot refresh.")

            settings = self._settings
            try:
                response = requests.post(
                    settings.token_url,
                    data={
                        "grant_type": "refresh_token",
                        "client_id": settings.client_id,
                        "client_secret": settings.client_secret,
                        "refresh_token": current_refresh_token,
                        "audience": settings.audience,
                    },
                    timeout=settings.fleet_timeout,
                )
            except requests.RequestException as exc:
                # The request never landed, so the existing refresh token is
                # still valid and token.json is untouched.
                raise TokenError(f"Request to Tesla failed: {exc}") from exc

            if not response.ok:
                # A rejected request means no rotation happened, so the stored
                # token is still the live one.
                raise TokenError(
                    f"Tesla returned HTTP {response.status_code}: "
                    f"{response.text.strip()}"
                )

            # Past this point Tesla HAS rotated. The old refresh token is dead,
            # so losing what came back means a full manual re-auth.
            data = response.json()
            access_token = data.get("access_token")
            refresh_token = data.get("refresh_token")
            if not access_token or not refresh_token:
                log.critical(
                    "Unexpected refresh response from Tesla, tokens not saved: %s",
                    json.dumps(data, indent=2),
                )
                raise TokenError("Refresh response was missing tokens.")

            expires_in = float(data.get("expires_in") or 0.0)
            expires_at = time.time() + expires_in

            self._save(access_token, refresh_token, expires_at)

            self._access_token = access_token
            self._refresh_token = refresh_token
            self._expires_at = expires_at
            self._last_refresh_at = time.time()
            self._retry_delay = RETRY_BACKOFF_START

        log.info("Token refreshed, expires_in=%.0fs", expires_in)
        return expires_in

    def force_refresh(self) -> bool:
        """Refresh because a call just came back 401.

        Returns False without touching Tesla if another thread refreshed within
        the last few seconds -- that thread's token is the one to retry with.
        """
        with self._lock:
            if time.time() - self._last_refresh_at < MIN_SECONDS_BETWEEN_FORCED_REFRESHES:
                return False
            self.refresh()
            return True

    # -- scheduling ------------------------------------------------------

    def _next_delay(self, expires_in: float) -> float:
        """Fire one buffer-width before expiry, but never sooner than the floor.

        The floor guards against a small or malformed expires_in turning into a
        refresh loop that rotates the token continuously.
        """
        return max(
            self._settings.min_refresh_delay_seconds,
            expires_in - self._settings.refresh_buffer_seconds,
        )

    def _schedule_in(self, delay: float) -> None:
        if self._scheduler is None:
            return
        run_at = datetime.now(timezone.utc) + timedelta(seconds=delay)
        # A one-shot date job that schedules its own successor: each refresh is
        # timed from the expiry Tesla just reported, so the schedule cannot
        # drift away from the real lifetime the way an interval trigger would.
        self._scheduler.add_job(
            self._scheduled_refresh,
            trigger="date",
            run_date=run_at,
            id="tesla-token-refresh",
            replace_existing=True,
            misfire_grace_time=300,
        )
        log.info("Next token refresh scheduled in %.0fs (at %s)", delay, run_at.isoformat())

    def _scheduled_refresh(self) -> None:
        try:
            expires_in = self.refresh()
        except TokenError as exc:
            # Keep serving with the current access token; it may well still be
            # valid, since refresh runs a full buffer before expiry.
            delay = self._retry_delay
            self._retry_delay = min(self._retry_delay * 2, RETRY_BACKOFF_MAX)
            log.error("Scheduled refresh failed (%s); retrying in %.0fs", exc, delay)
            self._schedule_in(delay)
            return
        self._schedule_in(self._next_delay(expires_in))

    def start(self) -> None:
        """Load tokens, refresh once, and arm the refresh-ahead job.

        A failed startup refresh is logged rather than fatal: the stored access
        token is often still good, and refusing to boot would take the endpoint
        down for something that may fix itself on the next retry.
        """
        self.load()
        self._scheduler = BackgroundScheduler(timezone="UTC")
        self._scheduler.start()
        try:
            expires_in = self.refresh()
        except TokenError as exc:
            log.error("Startup token refresh failed (%s); retrying in %.0fs",
                      exc, RETRY_BACKOFF_START)
            self._schedule_in(RETRY_BACKOFF_START)
            return
        self._schedule_in(self._next_delay(expires_in))

    def stop(self) -> None:
        if self._scheduler is not None:
            self._scheduler.shutdown(wait=False)
            self._scheduler = None
