"""Google OIDC verification for Pub/Sub push and Cloud Scheduler endpoints."""

from __future__ import annotations

import logging
from typing import Any, Callable, Mapping

from bot.config import BotConfig

logger = logging.getLogger(__name__)


class AuthError(Exception):
  """Raised when an incoming GCP push/scheduler request fails verification."""


TokenVerifier = Callable[[str, str | None], Mapping[str, Any]]


def _default_google_token_verifier(
    token: str, audience: str | None
) -> Mapping[str, Any]:
  """Verifies a Google-signed OIDC JWT using google-auth."""
  from google.auth.transport import requests as google_requests  # type: ignore[import-not-found]
  from google.oauth2 import id_token  # type: ignore[import-not-found]

  return id_token.verify_oauth2_token(
      token,
      google_requests.Request(),
      audience=audience,
  )


class GcpOidcAuthenticator:
  """Verifies Google OIDC Bearer tokens sent by Pub/Sub or Cloud Scheduler."""

  def __init__(
      self,
      config: BotConfig,
      token_verifier: TokenVerifier | None = None,
  ) -> None:
    self._config = config
    self._verify_token = token_verifier or _default_google_token_verifier

  def verify_request(
      self,
      authorization_header: str | None,
      *,
      expected_path: str = "",
  ) -> dict[str, Any]:
    """Verifies the Authorization header for an internal GCP HTTP call.

    Args:
      authorization_header: Raw HTTP 'Authorization' header value.
      expected_path: Optional route path appended to SERVICE_URL when checking
        audience (e.g., '/pubsub/push').

    Returns:
      Decoded token claims dict (or empty dict when verification is disabled).

    Raises:
      AuthError: If verification is enabled and the token is missing/invalid.
    """
    if not self._config.verify_gcp_oidc:
      return {}

    if not authorization_header or not authorization_header.startswith(
        "Bearer "
    ):
      raise AuthError("Missing or malformed Bearer Authorization header.")

    token = authorization_header[len("Bearer ") :].strip()
    if not token:
      raise AuthError("Empty Bearer token.")

    audience: str | None = None
    if self._config.service_url:
      audience = (
          f"{self._config.service_url}{expected_path}"
          if expected_path
          else self._config.service_url
      )

    try:
      claims = dict(self._verify_token(token, audience))
    except Exception as exc:  # pylint: disable=broad-exception-caught
      # Pub/Sub push subscriptions sometimes use the root SERVICE_URL as the
      # audience while Cloud Scheduler uses the full endpoint URL. If a path
      # audience failed, retry once against the bare SERVICE_URL.
      if expected_path and self._config.service_url:
        try:
          claims = dict(self._verify_token(token, self._config.service_url))
        except Exception as retry_exc:
          logger.warning("OIDC token verification failed: %s", retry_exc)
          raise AuthError("Invalid OIDC token.") from retry_exc
      else:
        logger.warning("OIDC token verification failed: %s", exc)
        raise AuthError("Invalid OIDC token.") from exc

    if not claims.get("email_verified", False):
      raise AuthError("OIDC token email is not verified.")

    allowed = self._config.allowed_push_service_accounts
    if allowed:
      email = str(claims.get("email", "")).strip()
      if email not in allowed:
        logger.warning(
            "Rejected OIDC principal %r not in allowed list.", email
        )
        raise AuthError(f"Unauthorized service account: {email}")

    return claims
