"""Authentication helpers for the API server.

``extract_token()`` resolves the session token from the server-owned cookie file.
``ClientPool`` maintains a per-token cache of ``Perplexity`` client instances
to avoid recreating HTTP sessions on every request.
"""

from __future__ import annotations

from fastapi import HTTPException

from perplexity_webui_scraper import Perplexity
from perplexity_webui_scraper._internal.constants import AUTH_BEARER_PREFIX
from perplexity_webui_scraper.config.client import ClientConfig


def extract_token(authorization: str | None) -> str:
    """Resolve the Perplexity session token for this request.

    The server owns the credential: the token always comes from the saved
    cookie file (written by the ``/admin`` OTP flow).  Any inbound
    ``Authorization`` header is deliberately **ignored**.

    Rationale: this proxy is the only component that knows the current valid
    session JWT, and that JWT rotates.  OpenAI-compatible clients (Hermes,
    Open WebUI, SDKs) cannot send an empty ``api_key``, so they are forced to
    send *some* bearer.  Honouring it meant a placeholder like ``dummy`` was
    forwarded to Perplexity and 403'd, while a real token had to be copied
    into every client and re-copied on each rotation.  Ignoring the header
    makes any bearer inert: clients send a throwaway string and the proxy
    substitutes the live cookie, so rotation is a server-side concern only.

    Set ``PERPLEXITY_ALLOW_CLIENT_TOKEN=1`` to restore the old behaviour of
    preferring a client-supplied bearer (useful for multi-tenant setups where
    each caller brings its own Perplexity account).

    Args:
        authorization: Raw value of the ``Authorization`` header. Ignored
            unless ``PERPLEXITY_ALLOW_CLIENT_TOKEN`` is enabled.

    Returns:
        The session token string.

    Raises:
        HTTPException: 401 if no token is available from the cookie file.
    """
    from os import getenv

    _allow_client_token = str(
        getenv("PERPLEXITY_ALLOW_CLIENT_TOKEN", "") or ""
    ).strip().lower() in {"1", "true", "yes", "on"}

    if _allow_client_token and authorization and authorization.startswith(AUTH_BEARER_PREFIX):
        token = authorization[len(AUTH_BEARER_PREFIX) :]
        if token:
            return token

    # Server-owned credential: load from the saved cookie file (set by the
    # /admin OTP flow).
    # Override the location with PERPLEXITY_COOKIE_FILE.
    from pathlib import Path

    env_path = getenv("PERPLEXITY_COOKIE_FILE")
    cookie_paths = [Path(env_path)] if env_path else []
    cookie_paths += [
        Path(".perplexity_cookie"),
        Path.home() / ".perplexity_cookie",
        Path.home() / "projets" / "perplexity-proxy" / ".perplexity_cookie",
    ]

    for cookie_path in cookie_paths:
        if cookie_path.exists():
            token = cookie_path.read_text().strip()
            if token:
                return token

    raise HTTPException(
        status_code=401,
        detail=(
            "Missing or invalid Authorization header. "
            "Pass your Perplexity session token as: "
            "Authorization: Bearer <token>, "
            "or save it to .perplexity_cookie via the /admin OTP flow."
        ),
    )


class ClientPool:
    """Per-token cache of :class:`~perplexity_webui_scraper.Perplexity` client instances.

    Avoids recreating the curl-cffi session (and its rate limiter) on every
    API request.  Clients are keyed by their session token and never evicted
    — tokens are long-lived relative to server uptime.

    Usage::

        pool = ClientPool()
        client = pool.get_or_create("my-session-token")
    """

    def __init__(self) -> None:
        self._clients: dict[str, Perplexity] = {}

    def get_or_create(self, token: str) -> Perplexity:
        """Return an existing or newly created client for *token*.

        Args:
            token: The Perplexity session token.

        Returns:
            A :class:`~perplexity_webui_scraper.Perplexity` instance.
        """
        if token not in self._clients:
            self._clients[token] = Perplexity(token, config=ClientConfig())

        return self._clients[token]
