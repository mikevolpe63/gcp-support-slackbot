"""Unit tests for CloudSupportClient discovery calls, retries, and caching."""

from __future__ import annotations

import json
import types
import unittest
from typing import Any

from bot.models import CasePriority, EscalationReason
from bot.support_client import CloudSupportClient, SupportApiError


class _FakeHttpError(Exception):
  def __init__(self, status: int, message: str) -> None:
    super().__init__(message)
    self.resp = types.SimpleNamespace(status=status)
    self.content = json.dumps({"error": {"message": message}}).encode("utf-8")


class _StubRequest:
  def __init__(self, handler: Any) -> None:
    self._handler = handler

  def execute(self) -> Any:
    return self._handler()


class _StubDiscoveryService:
  """Minimal fake matching googleapiclient cloudsupport v2 discovery methods."""

  def __init__(self) -> None:
    self.calls: list[tuple[str, dict[str, Any]]] = []
    self.responses: dict[str, list[Any]] = {}

  def queue(self, op: str, *items: Any) -> None:
    self.responses.setdefault(op, []).extend(items)

  def _invoke(self, op: str, **kwargs: Any) -> _StubRequest:
    self.calls.append((op, kwargs))

    def _run() -> Any:
      queue = self.responses.get(op, [])
      if not queue:
        raise AssertionError(f"Unexpected call {op}({kwargs})")
      nxt = queue.pop(0)
      if isinstance(nxt, Exception):
        raise nxt
      return nxt

    return _StubRequest(_run)

  def cases(self) -> Any:
    outer = self

    class _Comments:
      def list(self, **kwargs: Any) -> _StubRequest:
        return outer._invoke("cases.comments.list", **kwargs)

      def create(self, **kwargs: Any) -> _StubRequest:
        return outer._invoke("cases.comments.create", **kwargs)

      def get(self, **kwargs: Any) -> _StubRequest:
        return outer._invoke("cases.comments.get", **kwargs)

    class _Cases:
      def create(self, **kwargs: Any) -> _StubRequest:
        return outer._invoke("cases.create", **kwargs)

      def get(self, **kwargs: Any) -> _StubRequest:
        return outer._invoke("cases.get", **kwargs)

      def search(self, **kwargs: Any) -> _StubRequest:
        return outer._invoke("cases.search", **kwargs)

      def patch(self, **kwargs: Any) -> _StubRequest:
        return outer._invoke("cases.patch", **kwargs)

      def escalate(self, **kwargs: Any) -> _StubRequest:
        return outer._invoke("cases.escalate", **kwargs)

      def close(self, **kwargs: Any) -> _StubRequest:
        return outer._invoke("cases.close", **kwargs)

      def comments(self) -> _Comments:
        return _Comments()

    return _Cases()

  def caseClassifications(self) -> Any:
    outer = self

    class _Classifications:
      def search(self, **kwargs: Any) -> _StubRequest:
        return outer._invoke("caseClassifications.search", **kwargs)

    return _Classifications()


class CloudSupportClientTest(unittest.TestCase):

  def setUp(self) -> None:
    self.stub = _StubDiscoveryService()
    self.sleeps: list[float] = []
    self.now = 1000.0
    self.client = CloudSupportClient(
        service_factory=lambda: self.stub,
        classification_cache_ttl_seconds=3600,
        max_retries=2,
        retry_base_seconds=0.25,
        clock=lambda: self.now,
        sleeper=self.sleeps.append,
    )

  def test_create_case_payload_and_response(self) -> None:
    self.stub.queue(
        "cases.create",
        {
            "name": "projects/my-proj/cases/4242",
            "displayName": "GKE outage",
            "description": "Pods failing",
            "priority": "P1",
            "state": "NEW",
            "classification": {
                "id": "cls-1",
                "displayName": "Technical Issue > Compute > GKE",
            },
        },
    )
    created = self.client.create_case(
        parent="projects/my-proj",
        display_name="GKE outage",
        description="Pods failing",
        classification_id="cls-1",
        priority=CasePriority.P1,
        subscriber_emails=["sre@example.com"],
        time_zone="America/New_York",
        test_case=True,
    )
    self.assertEqual(created.case_id, "4242")
    self.assertEqual(created.priority, CasePriority.P1)

    op, kwargs = self.stub.calls[0]
    self.assertEqual(op, "cases.create")
    self.assertEqual(kwargs["parent"], "projects/my-proj")
    self.assertEqual(kwargs["body"]["priority"], "P1")
    self.assertEqual(kwargs["body"]["classification"], {"id": "cls-1"})
    self.assertEqual(kwargs["body"]["subscriberEmailAddresses"], ["sre@example.com"])
    self.assertTrue(kwargs["body"]["testCase"])

  def test_update_priority_sets_explicit_update_mask(self) -> None:
    self.stub.queue(
        "cases.patch",
        {"name": "projects/p/cases/1", "displayName": "Issue", "priority": "P1"},
    )
    updated = self.client.update_case_priority("projects/p/cases/1", "P1")
    self.assertEqual(updated.priority, CasePriority.P1)
    _, kwargs = self.stub.calls[0]
    self.assertEqual(kwargs["updateMask"], "priority")
    self.assertEqual(kwargs["body"], {"priority": "P1"})

  def test_escalate_case_body_matches_v2_schema(self) -> None:
    self.stub.queue(
        "cases.escalate",
        {
            "name": "projects/p/cases/1",
            "displayName": "Issue",
            "escalated": True,
        },
    )
    res = self.client.escalate_case(
        case_name="projects/p/cases/1",
        reason=EscalationReason.BUSINESS_IMPACT,
        justification="Customer traffic completely down",
    )
    self.assertTrue(res.escalated)
    _, kwargs = self.stub.calls[0]
    self.assertEqual(
        kwargs["body"],
        {
            "escalation": {
                "reason": "BUSINESS_IMPACT",
                "justification": "Customer traffic completely down",
            }
        },
    )

  def test_retries_transient_503_then_succeeds(self) -> None:
    self.stub.queue(
        "cases.get",
        _FakeHttpError(503, "Backend temporarily unavailable"),
        {"name": "projects/p/cases/9", "displayName": "Recovered"},
    )
    case = self.client.get_case("projects/p/cases/9")
    self.assertEqual(case.display_name, "Recovered")
    self.assertEqual(self.sleeps, [0.25])

  def test_does_not_retry_403_and_formats_helpful_slack_error(self) -> None:
    self.stub.queue("cases.get", _FakeHttpError(403, "Caller lacks permission"))
    with self.assertRaises(SupportApiError) as ctx:
      self.client.get_case("projects/p/cases/9")
    self.assertEqual(ctx.exception.status_code, 403)
    self.assertEqual(self.sleeps, [])
    self.assertIn(
        "roles/cloudsupport.techSupportEditor",
        ctx.exception.to_slack_message(),
    )

  def test_list_comments_paginates_and_sorts_chronologically(self) -> None:
    self.stub.queue(
        "cases.comments.list",
        {
            "comments": [
                {
                    "name": "projects/p/cases/1/comments/2",
                    "body": "Second",
                    "createTime": "2026-12-07T16:10:00Z",
                }
            ],
            "nextPageToken": "page-2",
        },
        {
            "comments": [
                {
                    "name": "projects/p/cases/1/comments/1",
                    "body": "First",
                    "createTime": "2026-12-07T16:00:00Z",
                }
            ]
        },
    )
    comments = self.client.list_comments("projects/p/cases/1")
    self.assertEqual([c.body for c in comments], ["First", "Second"])

  def test_classification_cache_and_long_id_hash_resolution(self) -> None:
    long_id = "C" * 185
    self.stub.queue(
        "caseClassifications.search",
        {
            "caseClassifications": [
                {"id": "short-id", "displayName": "Technical Issue > Compute Engine"},
                {"id": long_id, "displayName": "Technical Issue > BigQuery > Slots"},
            ]
        },
    )
    first = self.client.search_case_classifications("bigquery")
    second = self.client.search_case_classifications("compute")
    self.assertEqual(len(first), 1)
    self.assertEqual(len(second), 1)
    # Only one API round trip because catalog is cached for TTL.
    self.assertEqual(len(self.stub.calls), 1)

    encoded = self.client.encode_classification_value(long_id)
    self.assertLessEqual(len(encoded), 150)
    self.assertTrue(encoded.startswith("hash:"))
    self.assertEqual(self.client.resolve_classification_value(encoded), long_id)


if __name__ == "__main__":
  unittest.main()
