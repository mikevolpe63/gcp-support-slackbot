"""Unit tests for Slack Block Kit builders and character limit enforcement."""

from __future__ import annotations

import json
import unittest

from bot.models import (
    CaseClassification,
    CasePriority,
    CaseState,
    SupportCase,
    TrackedCase,
)
from bot.slack_views import (
    ACTION_CLOSE_CASE,
    ACTION_OPEN_ESCALATE_MODAL,
    ACTION_SNOOZE_SLA,
    BLOCK_TEST_CASE,
    MAX_OPTION_TEXT_LEN,
    MAX_OPTION_VALUE_LEN,
    build_case_card_blocks,
    build_classification_options,
    build_open_case_modal,
    build_sla_alert_blocks,
    truncate_classification_label,
)
from tests.fakes import FakeSupportClient


class SlackViewsTest(unittest.TestCase):

  def test_classification_options_respect_slack_character_limits(self) -> None:
    fake_support = FakeSupportClient()
    options = build_classification_options(
        fake_support.classifications,
        fake_support.encode_classification_value,
    )
    self.assertEqual(len(options), 3)
    for opt in options:
      self.assertLessEqual(len(opt["text"]["text"]), MAX_OPTION_TEXT_LEN)
      self.assertLessEqual(len(opt["value"]), MAX_OPTION_VALUE_LEN)
      # Ensure every encoded value resolves back cleanly.
      resolved = fake_support.resolve_classification_value(opt["value"])
      self.assertTrue(resolved)

  def test_truncate_classification_label_preserves_leaf_segments(self) -> None:
    label = (
        "Technical Issue > Networking > Cloud Load Balancing >"
        " Global External Application Load Balancer > Backend Health Checks"
    )
    truncated = truncate_classification_label(label, limit=75)
    self.assertLessEqual(len(truncated), 75)
    self.assertIn("Backend Health Checks", truncated)
    self.assertTrue(truncated.startswith("... > "))

  def test_open_case_modal_toggles_test_case_checkbox(self) -> None:
    modal_prod = build_open_case_modal(
        channel_id="C1",
        default_parent="organizations/123",
        allow_test_cases=False,
    )
    block_ids_prod = [b.get("block_id") for b in modal_prod["blocks"]]
    self.assertNotIn(BLOCK_TEST_CASE, block_ids_prod)

    modal_stage = build_open_case_modal(
        channel_id="C1",
        default_parent="organizations/123",
        allow_test_cases=True,
    )
    block_ids_stage = [b.get("block_id") for b in modal_stage["blocks"]]
    self.assertIn(BLOCK_TEST_CASE, block_ids_stage)

  def test_case_card_buttons_adapt_to_escalated_and_closed_states(self) -> None:
    open_case = SupportCase(
        name="projects/p1/cases/100",
        display_name="Network latency",
        classification=CaseClassification(id="c1", display_name="Networking"),
        priority=CasePriority.P2,
        state=CaseState.IN_PROGRESS_GOOGLE_SUPPORT,
        escalated=False,
    )
    _, blocks_open = build_case_card_blocks(open_case)
    actions_open = [
        el["action_id"]
        for b in blocks_open
        if b["type"] == "actions"
        for el in b["elements"]
    ]
    self.assertIn(ACTION_OPEN_ESCALATE_MODAL, actions_open)
    self.assertIn(ACTION_CLOSE_CASE, actions_open)

    escalated_case = SupportCase(**{**open_case.__dict__, "escalated": True})
    _, blocks_esc = build_case_card_blocks(escalated_case)
    actions_esc = [
        el["action_id"]
        for b in blocks_esc
        if b["type"] == "actions"
        for el in b["elements"]
    ]
    self.assertNotIn(ACTION_OPEN_ESCALATE_MODAL, actions_esc)

    closed_case = SupportCase(**{**open_case.__dict__, "state": CaseState.CLOSED})
    _, blocks_closed = build_case_card_blocks(closed_case)
    self.assertFalse(any(b["type"] == "actions" for b in blocks_closed))

  def test_sla_alert_embeds_prefilled_escalation_and_snooze_buttons(self) -> None:
    tracked = TrackedCase(
        case_name="projects/prod/cases/555",
        case_id="555",
        channel_id="C1",
        thread_ts="123.456",
        display_name="Prod DB down",
        priority="P1",
        state="NEW",
    )
    _, blocks = build_sla_alert_blocks(
        tracked=tracked,
        waited_minutes=25,
        target_minutes=15,
        snooze_hours=4,
    )
    actions = [el for b in blocks if b["type"] == "actions" for el in b["elements"]]
    esc_btn = next(a for a in actions if a.get("action_id") == ACTION_OPEN_ESCALATE_MODAL)
    payload = json.loads(esc_btn["value"])
    self.assertEqual(payload["case_name"], "projects/prod/cases/555")
    self.assertEqual(payload["reason"], "RESOLUTION_TIME")
    self.assertIn("25m", payload["justification"])
    self.assertTrue(any(a.get("action_id") == ACTION_SNOOZE_SLA for a in actions))


if __name__ == "__main__":
  unittest.main()
