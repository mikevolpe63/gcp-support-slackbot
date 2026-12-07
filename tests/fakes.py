"""In-memory fakes for CloudSupportClient and Slack WebClient used in tests."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
from typing import Any, Sequence

from bot.models import (
    Actor,
    CaseAttachment,
    CaseClassification,
    CaseComment,
    CasePriority,
    CaseState,
    EscalationReason,
    SupportCase,
    format_rfc3339,
    parse_rfc3339,
)
from bot.support_client import (
    SLACK_OPTION_VALUE_MAX_LEN,
    SupportApiError,
)


class FakeSupportClient:
  """In-memory implementation of SupportClientProtocol for tests."""

  def __init__(self, *, now_iso: str = "2026-12-07T16:00:00Z") -> None:
    self.now_iso = now_iso
    self.cases: dict[str, SupportCase] = {}
    self.comments: dict[str, list[CaseComment]] = {}
    self.attachments: dict[str, CaseAttachment] = {}
    self.classifications: list[CaseClassification] = [
        CaseClassification(
            id="cls-gke-123",
            display_name="Technical Issue > Compute > Google Kubernetes Engine",
        ),
        CaseClassification(
            id="cls-gce-456",
            display_name="Technical Issue > Compute > Compute Engine",
        ),
        CaseClassification(
            id="X" * 180,
            display_name=(
                "Technical Issue > Networking > Cloud Load Balancing >"
                " Global External Application Load Balancer > Backend Health Checks"
            ),
        ),
    ]
    self._next_case_num = 10001
    self._next_comment_num = 500
    self._hash_map: dict[str, str] = {}
    self.escalations: list[dict[str, Any]] = []
    self.fail_next_error: SupportApiError | None = None

  def _maybe_fail(self) -> None:
    if self.fail_next_error is not None:
      err = self.fail_next_error
      self.fail_next_error = None
      raise err

  def create_case(
      self,
      *,
      parent: str,
      display_name: str,
      description: str,
      classification_id: str,
      priority: CasePriority | str,
      subscriber_emails: Sequence[str] = (),
      time_zone: str = "",
      language_code: str = "en",
      test_case: bool = False,
  ) -> SupportCase:
    self._maybe_fail()
    resolved_id = self.resolve_classification_value(classification_id)
    cls_obj = next(
        (c for c in self.classifications if c.id == resolved_id),
        CaseClassification(id=resolved_id, display_name=resolved_id),
    )
    case_id = str(self._next_case_num)
    self._next_case_num += 1
    case_name = f"{parent}/cases/{case_id}"
    case = SupportCase(
        name=case_name,
        display_name=display_name,
        description=description,
        classification=cls_obj,
        priority=CasePriority.parse(
            priority.value if isinstance(priority, CasePriority) else priority
        ),
        state=CaseState.NEW,
        escalated=False,
        test_case=test_case,
        time_zone=time_zone,
        language_code=language_code,
        subscriber_email_addresses=tuple(subscriber_emails),
        create_time=self.now_iso,
        update_time=self.now_iso,
        creator=Actor(display_name="Bot Service Account", google_support=False),
    )
    self.cases[case_name] = case
    self.comments.setdefault(case_name, [])
    return case

  def get_case(self, case_name: str) -> SupportCase:
    self._maybe_fail()
    if case_name not in self.cases:
      raise SupportApiError(f"Case {case_name} not found", status_code=404)
    return self.cases[case_name]

  def search_cases(
      self,
      *,
      parent: str,
      query: str = "",
      max_results: int = 100,
  ) -> list[SupportCase]:
    self._maybe_fail()
    results: list[SupportCase] = []
    for case in self.cases.values():
      if parent.startswith("projects/") and not case.name.startswith(parent + "/"):
        continue
      if "state=OPEN" in query and case.state == CaseState.CLOSED:
        continue
      if "state=CLOSED" in query and case.state != CaseState.CLOSED:
        continue
      if "updateTime>" in query:
        raw_ts = query.split('updateTime>"', 1)[1].split('"', 1)[0]
        threshold = parse_rfc3339(raw_ts)
        case_ts = parse_rfc3339(case.update_time)
        if threshold and case_ts and case_ts <= threshold:
          continue
      results.append(case)
      if len(results) >= max_results:
        break
    return results

  def update_case_priority(
      self, case_name: str, priority: CasePriority | str
  ) -> SupportCase:
    self._maybe_fail()
    case = self.get_case(case_name)
    prio = (
        priority
        if isinstance(priority, CasePriority)
        else CasePriority.parse(priority)
    )
    updated = SupportCase(
        **{
            **case.__dict__,
            "priority": prio,
            "update_time": self.now_iso,
        }
    )
    self.cases[case_name] = updated
    return updated

  def escalate_case(
      self,
      *,
      case_name: str,
      reason: EscalationReason | str,
      justification: str,
  ) -> SupportCase:
    self._maybe_fail()
    case = self.get_case(case_name)
    reason_enum = (
        reason
        if isinstance(reason, EscalationReason)
        else EscalationReason.parse(reason)
    )
    self.escalations.append({
        "case_name": case_name,
        "reason": reason_enum.value,
        "justification": justification,
    })
    updated = SupportCase(
        **{
            **case.__dict__,
            "escalated": True,
            "update_time": self.now_iso,
        }
    )
    self.cases[case_name] = updated
    return updated

  def close_case(self, case_name: str) -> SupportCase:
    self._maybe_fail()
    case = self.get_case(case_name)
    updated = SupportCase(
        **{
            **case.__dict__,
            "state": CaseState.CLOSED,
            "update_time": self.now_iso,
        }
    )
    self.cases[case_name] = updated
    return updated

  def list_comments(
      self, case_name: str, *, max_results: int = 200
  ) -> list[CaseComment]:
    self._maybe_fail()
    return list(self.comments.get(case_name, []))[:max_results]

  def get_comment(self, comment_name: str) -> CaseComment:
    self._maybe_fail()
    for items in self.comments.values():
      for comment in items:
        if comment.name == comment_name:
          return comment
    raise SupportApiError(f"Comment {comment_name} not found", status_code=404)

  def create_comment(
      self,
      case_name: str,
      body: str,
      *,
      google_support: bool = False,
      author_name: str = "Customer User",
      create_time: str | None = None,
  ) -> CaseComment:
    self._maybe_fail()
    self.get_case(case_name)
    cid = str(self._next_comment_num)
    self._next_comment_num += 1
    comment = CaseComment(
        name=f"{case_name}/comments/{cid}",
        body=body,
        create_time=create_time or self.now_iso,
        creator=Actor(display_name=author_name, google_support=google_support),
    )
    self.comments.setdefault(case_name, []).append(comment)
    return comment

  def add_attachment(self, attachment: CaseAttachment) -> None:
    self.attachments[attachment.name] = attachment

  def get_attachment(self, attachment_name: str) -> CaseAttachment:
    self._maybe_fail()
    if attachment_name not in self.attachments:
      raise SupportApiError(
          f"Attachment {attachment_name} not found", status_code=404
      )
    return self.attachments[attachment_name]

  def search_case_classifications(
      self, query: str = "", *, use_cache: bool = True
  ) -> list[CaseClassification]:
    del use_cache
    self._maybe_fail()
    cleaned = query.strip().lower()
    if not cleaned:
      return list(self.classifications)
    return [
        c for c in self.classifications if cleaned in c.display_name.lower()
    ]

  def encode_classification_value(self, classification_id: str) -> str:
    if len(classification_id) <= SLACK_OPTION_VALUE_MAX_LEN:
      return classification_id
    digest = hashlib.sha256(classification_id.encode("utf-8")).hexdigest()[:24]
    key = f"hash:{digest}"
    self._hash_map[key] = classification_id
    return key

  def resolve_classification_value(self, value: str) -> str:
    if not value.startswith("hash:"):
      return value
    if value in self._hash_map:
      return self._hash_map[value]
    for item in self.classifications:
      if self.encode_classification_value(item.id) == value:
        return item.id
    raise SupportApiError(f"Unknown classification hash {value}", status_code=400)


class FakeSlackClient:
  """Records Slack Web API calls made by the bot for verification in tests."""

  def __init__(self) -> None:
    self.posted_messages: list[dict[str, Any]] = []
    self.updated_messages: list[dict[str, Any]] = []
    self.ephemeral_messages: list[dict[str, Any]] = []
    self.opened_views: list[dict[str, Any]] = []
    self.reactions: list[dict[str, Any]] = []
    self.users: dict[str, dict[str, Any]] = {
        "U123": {
            "id": "U123",
            "name": "sre_user",
            "profile": {"display_name": "Jane SRE", "real_name": "Jane Doe"},
        }
    }
    self._ts_counter = 1000

  def chat_postMessage(self, **kwargs: Any) -> dict[str, Any]:
    self._ts_counter += 1
    ts = f"170000{self._ts_counter}.000100"
    record = dict(kwargs)
    record["ts"] = ts
    self.posted_messages.append(record)
    return {"ok": True, "channel": kwargs.get("channel", ""), "ts": ts}

  def chat_update(self, **kwargs: Any) -> dict[str, Any]:
    self.updated_messages.append(dict(kwargs))
    return {"ok": True}

  def chat_postEphemeral(self, **kwargs: Any) -> dict[str, Any]:
    self.ephemeral_messages.append(dict(kwargs))
    return {"ok": True}

  def views_open(self, **kwargs: Any) -> dict[str, Any]:
    self.opened_views.append(dict(kwargs))
    return {"ok": True}

  def reactions_add(self, **kwargs: Any) -> dict[str, Any]:
    self.reactions.append(dict(kwargs))
    return {"ok": True}

  def users_info(self, *, user: str) -> dict[str, Any]:
    return {"ok": True, "user": self.users.get(user, {"id": user, "name": user})}


def utc(year: int, month: int, day: int, hour: int, minute: int) -> datetime:
  return datetime(year, month, day, hour, minute, tzinfo=timezone.utc)


def iso(year: int, month: int, day: int, hour: int, minute: int) -> str:
  return format_rfc3339(utc(year, month, day, hour, minute))
