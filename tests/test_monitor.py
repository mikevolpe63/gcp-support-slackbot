"""Tests for hybrid monitoring: Pub/Sub push, polling fallback, and SLA alerts."""

from __future__ import annotations

from datetime import datetime
import unittest

from bot.config import BotConfig, SlaThresholds
from bot.models import (
    Actor,
    CaseAttachment,
    CasePriority,
    CaseState,
    SupportCase,
)
from bot.monitor import CaseMonitor
from bot.state_store import InMemoryStateStore
from tests.fakes import FakeSlackClient, FakeSupportClient, iso, utc


class CaseMonitorTest(unittest.TestCase):

  def setUp(self) -> None:
    self.now = utc(2026, 12, 7, 16, 0)
    self.config = BotConfig(
        slack_bot_token="xoxb-test",
        slack_signing_secret="secret",
        default_slack_channel="C_DEFAULT",
        gcp_support_parent="organizations/123",
        state_backend="memory",
        auto_track_external_cases=True,
        poll_overlap_minutes=30,
        sla_thresholds=SlaThresholds(
            p0_minutes=15, p1_minutes=15, p2_minutes=240, p3_minutes=480
        ),
        sla_alert_cooldown_minutes=60,
        sla_snooze_hours=4,
        sla_broadcast_priorities=("P0", "P1"),
    )
    self.support = FakeSupportClient(now_iso=iso(2026, 12, 7, 16, 0))
    self.store = InMemoryStateStore()
    self.slack = FakeSlackClient()
    self.monitor = CaseMonitor(
        config=self.config,
        support_client=self.support,
        state_store=self.store,
        slack_client=self.slack,
        now_fn=lambda: self.now,
    )

  def _seed_tracked_case(
      self, *, priority: CasePriority = CasePriority.P1, state: CaseState = CaseState.NEW
  ) -> SupportCase:
    case = self.support.create_case(
        parent="projects/prod",
        display_name="Database latency spike",
        description="Elevated p99 latency",
        classification_id="cls-gke-123",
        priority=priority,
    )
    if state != CaseState.NEW:
      case = SupportCase(**{**case.__dict__, "state": state})
      self.support.cases[case.name] = case
    self.monitor.register_slack_case(
        case=case,
        channel_id="C_INCIDENTS",
        thread_ts="1700000.0001",
        slack_user_id="U123",
    )
    return case

  def test_pubsub_case_created_auto_tracks_external_case(self) -> None:
    case = self.support.create_case(
        parent="projects/prod",
        display_name="Console-created case",
        description="Opened directly in Cloud Console",
        classification_id="cls-gce-456",
        priority=CasePriority.P2,
    )
    res = self.monitor.handle_pubsub_envelope({
        "message": {
            "attributes": {
                "resource_name": case.name,
                "notification_type": "CASE_CREATED",
            }
        }
    })
    self.assertEqual(res["status"], "tracked_new")
    self.assertEqual(len(self.slack.posted_messages), 1)
    self.assertEqual(self.slack.posted_messages[0]["channel"], "C_DEFAULT")
    self.assertIsNotNone(self.store.get_case(case.name))

  def test_pubsub_case_updated_posts_diff_and_refreshes_card(self) -> None:
    case = self._seed_tracked_case(priority=CasePriority.P2)
    self.support.cases[case.name] = SupportCase(
        **{
            **case.__dict__,
            "state": CaseState.ACTION_REQUIRED,
            "priority": CasePriority.P1,
            "update_time": iso(2026, 12, 7, 16, 10),
        }
    )

    res = self.monitor.handle_pubsub_envelope({
        "message": {
            "attributes": {
                "resource_name": case.name,
                "notification_type": "CASE_UPDATED",
            }
        }
    })
    self.assertEqual(res["status"], "updated")
    self.assertEqual(len(self.slack.posted_messages), 1)
    self.assertEqual(self.slack.posted_messages[0]["thread_ts"], "1700000.0001")
    self.assertIn("Action Required", self.slack.posted_messages[0]["text"])
    self.assertEqual(len(self.slack.updated_messages), 1)

    # Waiting timer should clear because state is now ACTION_REQUIRED.
    tracked = self.store.get_case(case.name)
    assert tracked is not None
    self.assertIsNone(tracked.waiting_on_google_since)

  def test_outbound_comment_is_deduplicated_against_pubsub_and_polling(self) -> None:
    case = self._seed_tracked_case()
    outbound = self.support.create_comment(
        case.name, "[Slack: Jane SRE]\nAttached logs", google_support=False
    )
    self.monitor.record_outbound_comment(case_name=case.name, comment=outbound)

    # Pub/Sub echo arrives -> should be skipped as duplicate.
    pubsub_res = self.monitor.handle_pubsub_envelope({
        "message": {
            "attributes": {
                "resource_name": outbound.name,
                "notification_type": "COMMENT_ADDED",
            }
        }
    })
    self.assertEqual(pubsub_res["status"], "duplicate")
    self.assertEqual(len(self.slack.posted_messages), 0)

    # Google Support replies -> should be posted once even if polled afterwards.
    self.now = utc(2026, 12, 7, 16, 5)
    self.support.now_iso = iso(2026, 12, 7, 16, 5)
    gs_comment = self.support.create_comment(
        case.name,
        "We are investigating the node pool.",
        google_support=True,
        author_name="Google Support Engineer",
    )
    self.support.cases[case.name] = SupportCase(
        **{**case.__dict__, "update_time": self.support.now_iso}
    )

    first = self.monitor.handle_pubsub_envelope({
        "message": {
            "attributes": {
                "resource_name": gs_comment.name,
                "notification_type": "COMMENT_ADDED",
            }
        }
    })
    self.assertEqual(first["status"], "posted")
    self.assertEqual(len(self.slack.posted_messages), 1)
    # Google replied -> waiting_on_google_since cleared!
    tracked = self.store.get_case(case.name)
    assert tracked is not None
    self.assertIsNone(tracked.waiting_on_google_since)

    # Subsequent polling sweep should NOT duplicate the Google Support comment.
    poll_summary = self.monitor.poll_for_updates()
    self.assertEqual(poll_summary["comments_posted"], 0)
    self.assertEqual(len(self.slack.posted_messages), 1)

  def test_pubsub_attachment_added_and_unknown_events_handled_gracefully(self) -> None:
    case = self._seed_tracked_case()
    att = CaseAttachment(
        name=f"{case.name}/attachments/att-1",
        filename="heapdump.tar.gz",
        size_bytes=2048,
        creator=Actor(display_name="Google Support", google_support=True),
    )
    self.support.add_attachment(att)

    res = self.monitor.handle_pubsub_envelope({
        "message": {
            "attributes": {
                "resource_name": att.name,
                "notification_type": "ATTACHMENT_ADDED",
            }
        }
    })
    self.assertEqual(res["status"], "posted")
    self.assertIn("heapdump.tar.gz", self.slack.posted_messages[0]["text"])

    # Unrecognized event types must be ignored without raising.
    ignored = self.monitor.handle_pubsub_envelope({
        "message": {
            "attributes": {
                "resource_name": "organizations/123/unknown/99",
                "notification_type": "FUTURE_EVENT",
            }
        }
    })
    self.assertEqual(ignored["status"], "ignored")

    with self.assertRaises(ValueError):
      self.monitor.handle_pubsub_envelope({"not_a_message": {}})

  def test_sla_staleness_alerts_broadcast_cooldown_and_snooze(self) -> None:
    case = self._seed_tracked_case(priority=CasePriority.P1)

    # 10 minutes elapsed (< 15m P1 SLA) -> no alert.
    self.now = utc(2026, 12, 7, 16, 10)
    summary_early = self.monitor.check_sla_staleness()
    self.assertEqual(summary_early["alerts_sent"], 0)

    # 20 minutes elapsed (>= 15m P1 SLA) -> alert sent & broadcast to channel.
    self.now = utc(2026, 12, 7, 16, 20)
    summary_breach = self.monitor.check_sla_staleness()
    self.assertEqual(summary_breach["alerts_sent"], 1)
    self.assertEqual(len(self.slack.posted_messages), 1)
    self.assertTrue(self.slack.posted_messages[0]["reply_broadcast"])

    # 10 minutes later (within 60m cooldown) -> no duplicate alert.
    self.now = utc(2026, 12, 7, 16, 30)
    self.assertEqual(self.monitor.check_sla_staleness()["alerts_sent"], 0)

    # Snooze for 4 hours -> even after cooldown, alert is suppressed.
    self.monitor.snooze_sla_alerts(case.name, hours=4)
    self.now = utc(2026, 12, 7, 18, 0)
    self.assertEqual(self.monitor.check_sla_staleness()["alerts_sent"], 0)

    # After snooze expires -> alert fires again.
    self.now = utc(2026, 12, 7, 21, 0)
    self.assertEqual(self.monitor.check_sla_staleness()["alerts_sent"], 1)

  def test_sla_check_skips_alert_if_google_already_replied_live(self) -> None:
    case = self._seed_tracked_case(priority=CasePriority.P1)
    # Google Support replied via Console while Pub/Sub was delayed.
    self.support.create_comment(
        case.name,
        "Hello, reviewing your cluster logs now.",
        google_support=True,
        author_name="Google Support",
        create_time=iso(2026, 12, 7, 16, 12),
    )

    self.now = utc(2026, 12, 7, 16, 25)
    summary = self.monitor.check_sla_staleness()
    # Should NOT send a false SLA alert; instead posts the missed comment.
    self.assertEqual(summary["alerts_sent"], 0)
    self.assertEqual(len(self.slack.posted_messages), 1)
    self.assertIn("New comment", self.slack.posted_messages[0]["text"])


if __name__ == "__main__":
  unittest.main()
