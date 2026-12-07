"""Unit tests for bot.config."""

from __future__ import annotations

import unittest

from bot.config import BotConfig, normalize_support_parent


class ConfigTest(unittest.TestCase):

  def test_normalize_support_parent(self) -> None:
    self.assertEqual(
        normalize_support_parent("organizations/123456"),
        "organizations/123456",
    )
    self.assertEqual(
        normalize_support_parent("projects/my-prod-proj"),
        "projects/my-prod-proj",
    )
    self.assertEqual(
        normalize_support_parent("my-prod-proj"),
        "projects/my-prod-proj",
    )
    with self.assertRaises(ValueError):
      normalize_support_parent("")
    with self.assertRaises(ValueError):
      normalize_support_parent("folders/12345")
    with self.assertRaises(ValueError):
      normalize_support_parent("projects/")
    with self.assertRaises(ValueError):
      normalize_support_parent("organizations/")
    with self.assertRaises(ValueError):
      normalize_support_parent("projects")

  def test_from_env_parses_all_fields(self) -> None:
    cfg = BotConfig.from_env({
        "SLACK_BOT_TOKEN": "xoxb-test",
        "SLACK_SIGNING_SECRET": "secret123",
        "DEFAULT_SLACK_CHANNEL": "C999",
        "SLACK_COMMAND_NAME": "gcp-support",
        "GCP_SUPPORT_PARENT": "organizations/98765",
        "GCP_ALLOW_TEST_CASES": "true",
        "STATE_BACKEND": "memory",
        "SLA_P1_MINUTES": "20",
        "SLA_P2_MINUTES": "180",
        "SLA_BROADCAST_PRIORITIES": "p0, p1, p2",
        "VERIFY_GCP_OIDC": "false",
        "SERVICE_URL": "https://bot.example.com/",
        "ALLOWED_PUSH_SERVICE_ACCOUNTS": "a@p.iam.gserviceaccount.com, b@p.iam.gserviceaccount.com",
    })
    self.assertEqual(cfg.slack_command_name, "/gcp-support")
    self.assertEqual(cfg.gcp_support_parent, "organizations/98765")
    self.assertTrue(cfg.gcp_allow_test_cases)
    self.assertEqual(cfg.state_backend, "memory")
    self.assertEqual(cfg.sla_thresholds.minutes_for_priority("P1"), 20)
    self.assertEqual(cfg.sla_thresholds.minutes_for_priority("P2"), 180)
    self.assertEqual(cfg.sla_broadcast_priorities, ("P0", "P1", "P2"))
    self.assertFalse(cfg.verify_gcp_oidc)
    self.assertEqual(cfg.service_url, "https://bot.example.com")
    self.assertEqual(
        cfg.allowed_push_service_accounts,
        ("a@p.iam.gserviceaccount.com", "b@p.iam.gserviceaccount.com"),
    )
    cfg.validate_for_runtime()

  def test_validate_for_runtime_raises_on_missing_fields(self) -> None:
    cfg = BotConfig.from_env({})
    with self.assertRaises(ValueError) as ctx:
      cfg.validate_for_runtime()
    self.assertIn("SLACK_BOT_TOKEN", str(ctx.exception))
    self.assertIn("GCP_SUPPORT_PARENT", str(ctx.exception))


if __name__ == "__main__":
  unittest.main()
