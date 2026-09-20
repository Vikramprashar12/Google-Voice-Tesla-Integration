"""Refresh the Tesla Fleet API OAuth tokens in token.json, once, by hand.

The running service refreshes itself on a schedule (see auth.TokenStore), so
this is the manual path: bringing a fresh token.json to life, or recovering
after the service has been down long enough for its access token to expire.

The dangerous part -- Tesla invalidating the old refresh token the instant it
issues a new one -- is handled in auth.py, which writes atomically and dumps
the new tokens to the log at CRITICAL if the write fails so they can be
recovered by hand rather than lost.
"""

import logging
import sys

from auth import TokenError, TokenStore
from config import ConfigError, load_settings


def main() -> None:
    # basicConfig so auth.py's CRITICAL recovery dump reaches the terminal.
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")

    try:
        settings = load_settings()
    except ConfigError as exc:
        sys.exit(str(exc))

    store = TokenStore(settings)
    try:
        store.load()
        expires_in = store.refresh()
    except TokenError as exc:
        sys.exit(str(exc))

    print(f"Token refreshed -> {settings.token_file} ({expires_in / 3600:.1f}h)")


if __name__ == "__main__":
    main()
