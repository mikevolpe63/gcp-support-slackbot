"""Unit tests for Google OIDC verification on internal GCP webhook endpoints."""

from __future__ import annotations

import unittest
from typing import Any

from bot.auth import AuthError, GcpOidcAuthenticator
from bot.config import BotConfig


class OidcAuthTest(unittest.TestCase):

  def test_skips_verification_when_disabled(self) -> None:
    cfg = BotConfig(verify_gcp_oidc=False)
    auth = GcpOidcAuthenticator(cfg)
    self.assertEqual(auth.verify_request(None), {})

  def test_rejects_missing_or_malformed_header(self) -> None:
    cfg = BotConfig(verify_gcp_oidc=True)
    auth = GcpOidcAuthenticator(cfg, token_verifier=lambda _t, _a: {})
    with self.assertRaises(AuthError):
      auth.verify_request(None)
    with self.assertRaises(AuthError):
      auth.verify_request("Basic abc123")

  def test_accepts_allowed_service_account_and_falls_back_to_root_audience(
      self,
  ) -> None:
    cfg = BotConfig(
        verify_gcp_oidc=True,
        service_url="https://bot.a.run.app",
        allowed_push_service_accounts=("invoker@proj.iam.gserviceaccount.com",),
    )
    seen_audiences: list[str | None] = []

    def _verifier(token: str, audience: str | None) -> dict[str, Any]:
      seen_audiences.append(audience)
      if audience == "https://bot.a.run.app/pubsub/push":
        raise ValueError("audience mismatch")
      return {
          "email": "invoker@proj.iam.gserviceaccount.com",
          "email_verified": True,
          "token_echo": token,
      }

    auth = GcpOidcAuthenticator(cfg, token_verifier=_verifier)
    claims = auth.verify_request(
        "Bearer jwt-token", expected_path="/pubsub/push"
    )
    self.assertEqual(claims["email"], "invoker@proj.iam.gserviceaccount.com")
    self.assertEqual(
        seen_audiences,
        ["https://bot.a.run.app/pubsub/push", "https://bot.a.run.app"],
    )

  def test_rejects_unauthorized_service_account_or_unverified_email(self) -> None:
    cfg = BotConfig(
        verify_gcp_oidc=True,
        service_url="https://bot.a.run.app",
        allowed_push_service_accounts=("allowed@proj.iam.gserviceaccount.com",),
    )
    auth_wrong_sa = GcpOidcAuthenticator(
        cfg,
        token_verifier=lambda _t, _a: {
            "email": "attacker@other.iam.gserviceaccount.com",
            "email_verified": True,
        },
    )
    with self.assertRaises(AuthError):
      auth_wrong_sa.verify_request("Bearer jwt-token")

    auth_unverified = GcpOidcAuthenticator(
        cfg,
        token_verifier=lambda _t, _a: {
            "email": "allowed@proj.iam.gserviceaccount.com",
            "email_verified": False,
        },
    )
    with self.assertRaises(AuthError):
      auth_unverified.verify_request("Bearer jwt-token")


if __name__ == "__main__":
  unittest.main()
