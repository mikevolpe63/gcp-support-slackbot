"""End-to-end tests for Slack slash commands, modals, buttons, and @mentions."""

from __future__ import annotations

import json
import unittest
from typing import Any

from bot.config import BotConfig
from bot.models import CasePriority, CaseState
from bot.monitor import CaseMonitor
from bot.slack_handlers import SupportSlackHandlers
from bot.slack_views import (
    ACTION_CLASSIFICATION_SELECT,
    BLOCK_CLASSIFICATION,
    BLOCK_COMMENT_BODY,
    BLOCK_DESCRIPTION,
    BLOCK_ESCALATION_JUSTIFICATION,
    BLOCK_ESCALATION_REASON,
    BLOCK_PARENT,
    BLOCK_PRIORITY,
    BLOCK_SUBSCRIBERS,
    BLOCK_SUMMARY,
    INPUT_COMMENT_BODY,
    INPUT_DESCRIPTION,
    INPUT_ESCALATION_JUSTIFICATION,
    INPUT_ESCALATION_REASON,
    INPUT_PARENT,
    INPUT_PRIORITY,
    INPUT_SUBSCRIBERS,
    INPUT_SUMMARY,
)
from bot.state_store import InMemoryStateStore
from tests.fakes import FakeSlackClient, FakeSupportClient, iso, utc


class _Recorder:
  def __init__(self) -> None:
    self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

  def __call__(self, *args: Any, **kwargs: Any) -> None:
    self.calls.append((args, kwargs))


class SlackHandlersTest(unittest.TestCase):

  def setUp(self) -> None:
    self.now = utc(2026, 12, 7, 16, 0)
    self.config = BotConfig(
        slack_bot_token="xoxb-test",
        slack_signing_secret="secret",
        default_slack_channel="C_DEFAULT",
        gcp_support_parent="organizations/123",
        gcp_default_project="my-prod-project",
        gcp_allow_test_cases=True,
        state_backend="memory",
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
    self.handlers = SupportSlackHandlers(
        config=self.config,
        support_client=self.support,
        state_store=self.store,
        monitor=self.monitor,
    )

  def test_command_open_opens_modal(self) -> None:
    ack, respond = _Recorder(), _Recorder()
    self.handlers.handle_command(
        ack=ack,
        body={
            "text": "open",
            "channel_id": "C_OPS",
            "user_id": "U123",
            "trigger_id": "TRIG_1",
        },
        client=self.slack,
        respond=respond,
    )
    self.assertEqual(len(ack.calls), 1)
    self.assertEqual(len(self.slack.opened_views), 1)
    self.assertEqual(self.slack.opened_views[0]["trigger_id"], "TRIG_1")

  def test_classification_options_loader_filters_by_query(self) -> None:
    ack = _Recorder()
    self.handlers.handle_classification_options(
        ack=ack, payload={"value": "Kubernetes"}
    )
    options = ack.calls[0][1]["options"]
    self.assertEqual(len(options), 1)
    self.assertEqual(options[0]["value"], "cls-gke-123")

  def test_open_case_modal_validation_errors(self) -> None:
    ack = _Recorder()
    self.handlers.handle_open_case_submission(
        ack=ack,
        body={
            "user": {"id": "U123"},
            "view": {
                "private_metadata": json.dumps({"channel_id": "C_OPS"}),
                "state": {
                    "values": {
                        BLOCK_PARENT: {INPUT_PARENT: {"value": "folders/999"}},
                        BLOCK_SUMMARY: {INPUT_SUMMARY: {"value": ""}},
                        BLOCK_PRIORITY: {
                            INPUT_PRIORITY: {
                                "selected_option": {"value": "P2"}
                            }
                        },
                        BLOCK_CLASSIFICATION: {
                            ACTION_CLASSIFICATION_SELECT: {
                                "selected_option": None
                            }
                        },
                        BLOCK_DESCRIPTION: {INPUT_DESCRIPTION: {"value": "x"}},
                        BLOCK_SUBSCRIBERS: {
                            INPUT_SUBSCRIBERS: {"value": "not-an-email"}
                        },
                    }
                },
            },
        },
        client=self.slack,
    )
    kwargs = ack.calls[0][1]
    self.assertEqual(kwargs["response_action"], "errors")
    self.assertIn(BLOCK_PARENT, kwargs["errors"])
    self.assertIn(BLOCK_SUMMARY, kwargs["errors"])
    self.assertIn(BLOCK_CLASSIFICATION, kwargs["errors"])
    self.assertIn(BLOCK_SUBSCRIBERS, kwargs["errors"])

  def test_open_case_then_escalate_and_comment_end_to_end(self) -> None:
    # 1. Submit Open Case modal (using the >150-char classification via hash)
    long_cls = self.support.classifications[2]
    encoded_cls = self.support.encode_classification_value(long_cls.id)
    ack = _Recorder()
    self.handlers.handle_open_case_submission(
        ack=ack,
        body={
            "user": {"id": "U123"},
            "view": {
                "private_metadata": json.dumps({"channel_id": "C_OPS"}),
                "state": {
                    "values": {
                        BLOCK_PARENT: {
                            INPUT_PARENT: {"value": "my-prod-project"}
                        },
                        BLOCK_SUMMARY: {
                            INPUT_SUMMARY: {"value": "Load balancer 502 spike"}
                        },
                        BLOCK_PRIORITY: {
                            INPUT_PRIORITY: {
                                "selected_option": {"value": "P1"}
                            }
                        },
                        BLOCK_CLASSIFICATION: {
                            ACTION_CLASSIFICATION_SELECT: {
                                "selected_option": {"value": encoded_cls}
                            }
                        },
                        BLOCK_DESCRIPTION: {
                            INPUT_DESCRIPTION: {
                                "value": "502 errors across us-central1."
                            }
                        },
                        BLOCK_SUBSCRIBERS: {
                            INPUT_SUBSCRIBERS: {"value": "sre@example.com"}
                        },
                    }
                },
            },
        },
        client=self.slack,
    )
    self.assertEqual(ack.calls[0][1], {})
    self.assertEqual(len(self.support.cases), 1)
    created_case = next(iter(self.support.cases.values()))
    self.assertEqual(created_case.classification.id, long_cls.id)
    self.assertEqual(len(self.slack.posted_messages), 1)
    thread_ts = self.slack.posted_messages[0]["ts"]

    # 2. Click Escalate button from SLA alert with prefilled payload
    ack_btn = _Recorder()
    self.handlers.handle_open_escalate_action(
        ack=ack_btn,
        body={
            "trigger_id": "TRIG_ESC",
            "channel": {"id": "C_OPS"},
            "message": {"ts": thread_ts},
            "actions": [{
                "value": json.dumps({
                    "case_name": created_case.name,
                    "reason": "BUSINESS_IMPACT",
                    "justification": "Checkout API completely offline.",
                })
            }],
        },
        client=self.slack,
    )
    self.assertEqual(len(self.slack.opened_views), 1)

    # 3. Submit Escalate modal
    ack_esc = _Recorder()
    self.handlers.handle_escalate_case_submission(
        ack=ack_esc,
        body={
            "user": {"id": "U123"},
            "view": {
                "private_metadata": json.dumps({
                    "case_name": created_case.name,
                    "channel_id": "C_OPS",
                    "thread_ts": thread_ts,
                }),
                "state": {
                    "values": {
                        BLOCK_ESCALATION_REASON: {
                            INPUT_ESCALATION_REASON: {
                                "selected_option": {"value": "BUSINESS_IMPACT"}
                            }
                        },
                        BLOCK_ESCALATION_JUSTIFICATION: {
                            INPUT_ESCALATION_JUSTIFICATION: {
                                "value": "Checkout API completely offline."
                            }
                        },
                    }
                },
            },
        },
        client=self.slack,
    )
    self.assertTrue(self.support.cases[created_case.name].escalated)
    self.assertEqual(len(self.support.escalations), 1)
    self.assertTrue(self.slack.posted_messages[-1]["reply_broadcast"])

    # 4. Mention bot in the tracked thread -> posts comment to Google Support
    self.handlers.handle_app_mention(
        event={
            "channel": "C_OPS",
            "thread_ts": thread_ts,
            "ts": "1700099.0001",
            "user": "U123",
            "text": "<@UBOT99> Adding tcpdump results from node-1.",
        },
        client=self.slack,
    )
    comments = self.support.list_comments(created_case.name)
    self.assertEqual(len(comments), 1)
    self.assertIn("[Slack: Jane SRE]", comments[0].body)
    self.assertIn("Adding tcpdump results", comments[0].body)
    self.assertEqual(self.slack.reactions[0]["name"], "white_check_mark")

    # 5. Add comment via modal as well
    ack_comment = _Recorder()
    self.handlers.handle_add_comment_submission(
        ack=ack_comment,
        body={
            "user": {"id": "U123"},
            "view": {
                "private_metadata": json.dumps({
                    "case_name": created_case.name,
                    "channel_id": "C_OPS",
                    "thread_ts": thread_ts,
                }),
                "state": {
                    "values": {
                        BLOCK_COMMENT_BODY: {
                            INPUT_COMMENT_BODY: {
                                "value": "Mitigation rolled out."
                            }
                        }
                    }
                },
            },
        },
        client=self.slack,
    )
    self.assertEqual(len(self.support.list_comments(created_case.name)), 2)

  def test_command_priority_status_list_and_close(self) -> None:
    case = self.support.create_case(
        parent="projects/my-prod-project",
        display_name="Cloud SQL failover",
        description="Unexpected failover",
        classification_id="cls-gce-456",
        priority=CasePriority.P3,
    )
    self.monitor.register_slack_case(
        case=case, channel_id="C_OPS", thread_ts="17001.1", slack_user_id="U123"
    )

    # Update priority using short numeric case ID
    ack, respond = _Recorder(), _Recorder()
    self.handlers.handle_command(
        ack=ack,
        body={
            "text": f"priority {case.case_id} P1",
            "channel_id": "C_OPS",
            "user_id": "U123",
            "trigger_id": "T1",
        },
        client=self.slack,
        respond=respond,
    )
    self.assertEqual(self.support.cases[case.name].priority, CasePriority.P1)

    # List open cases
    respond_list = _Recorder()
    self.handlers.handle_command(
        ack=_Recorder(),
        body={
            "text": "list open",
            "channel_id": "C_OPS",
            "user_id": "U123",
            "trigger_id": "T2",
        },
        client=self.slack,
        respond=respond_list,
    )
    self.assertIn("1 open", respond_list.calls[0][1]["text"])

    # Close case via command
    respond_close = _Recorder()
    self.handlers.handle_command(
        ack=_Recorder(),
        body={
            "text": f"close {case.case_id}",
            "channel_id": "C_OPS",
            "user_id": "U123",
            "trigger_id": "T3",
        },
        client=self.slack,
        respond=respond_close,
    )
    self.assertEqual(self.support.cases[case.name].state, CaseState.CLOSED)


if __name__ == "__main__":
  unittest.main()
