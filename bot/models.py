"""Domain models for GCP Cloud Support API v2 resources and Slack tracking."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any


class CasePriority(str, Enum):
  """Cloud Support API v2 Case.Priority values."""

  P0 = "P0"
  P1 = "P1"
  P2 = "P2"
  P3 = "P3"
  P4 = "P4"
  PRIORITY_UNSPECIFIED = "PRIORITY_UNSPECIFIED"

  @classmethod
  def parse(cls, value: str | None) -> "CasePriority":
    if not value:
      return cls.PRIORITY_UNSPECIFIED
    try:
      return cls(value.strip().upper())
    except ValueError:
      return cls.PRIORITY_UNSPECIFIED


class CaseState(str, Enum):
  """Cloud Support API v2 Case.State values."""

  STATE_UNSPECIFIED = "STATE_UNSPECIFIED"
  NEW = "NEW"
  IN_PROGRESS_GOOGLE_SUPPORT = "IN_PROGRESS_GOOGLE_SUPPORT"
  ACTION_REQUIRED = "ACTION_REQUIRED"
  SOLUTION_PROVIDED = "SOLUTION_PROVIDED"
  CLOSED = "CLOSED"

  @classmethod
  def parse(cls, value: str | None) -> "CaseState":
    if not value:
      return cls.STATE_UNSPECIFIED
    try:
      return cls(value.strip().upper())
    except ValueError:
      return cls.STATE_UNSPECIFIED

  @property
  def is_waiting_on_google(self) -> bool:
    return self in (CaseState.NEW, CaseState.IN_PROGRESS_GOOGLE_SUPPORT)

  @property
  def is_open(self) -> bool:
    return self != CaseState.CLOSED

  @property
  def label(self) -> str:
    labels = {
        CaseState.NEW: "New (Unassigned)",
        CaseState.IN_PROGRESS_GOOGLE_SUPPORT: "In Progress (Google Support)",
        CaseState.ACTION_REQUIRED: "Action Required (Customer)",
        CaseState.SOLUTION_PROVIDED: "Solution Provided",
        CaseState.CLOSED: "Closed",
        CaseState.STATE_UNSPECIFIED: "Unknown",
    }
    return labels[self]


class EscalationReason(str, Enum):
  """Cloud Support API v2 Escalation.Reason values."""

  RESOLUTION_TIME = "RESOLUTION_TIME"
  TECHNICAL_EXPERTISE = "TECHNICAL_EXPERTISE"
  BUSINESS_IMPACT = "BUSINESS_IMPACT"

  @classmethod
  def parse(cls, value: str) -> "EscalationReason":
    normalized = value.strip().upper().replace(" ", "_").replace("-", "_")
    return cls(normalized)

  @property
  def label(self) -> str:
    labels = {
        EscalationReason.RESOLUTION_TIME: "Resolution Time (Taking Too Long)",
        EscalationReason.TECHNICAL_EXPERTISE: "Technical Expertise Needed",
        EscalationReason.BUSINESS_IMPACT: "Critical Business Impact",
    }
    return labels[self]


def parse_rfc3339(ts: str | None) -> datetime | None:
  """Parses an RFC3339 / ISO-8601 timestamp string into a UTC datetime."""
  if not ts:
    return None
  cleaned = ts.strip()
  if cleaned.endswith("Z"):
    cleaned = cleaned[:-1] + "+00:00"
  dt = datetime.fromisoformat(cleaned)
  if dt.tzinfo is None:
    dt = dt.replace(tzinfo=timezone.utc)
  return dt.astimezone(timezone.utc)


def format_rfc3339(dt: datetime) -> str:
  """Formats a datetime as an RFC3339 UTC timestamp with 'Z' suffix."""
  utc_dt = (
      dt.replace(tzinfo=timezone.utc)
      if dt.tzinfo is None
      else dt.astimezone(timezone.utc)
  )
  return utc_dt.isoformat().replace("+00:00", "Z")


def extract_case_id(case_name: str) -> str:
  """Extracts the numeric case ID from a case/comment/attachment resource name."""
  parts = case_name.strip("/").split("/")
  if len(parts) >= 4 and parts[2] == "cases":
    return parts[3]
  return parts[-1] if parts else case_name


def extract_case_name(resource_name: str) -> str:
  """Extracts the canonical Case resource name from a Case/Comment/Attachment."""
  parts = resource_name.strip("/").split("/")
  if len(parts) >= 4 and parts[2] == "cases":
    return "/".join(parts[:4])
  return resource_name.strip("/")


def build_console_url(case_name: str) -> str:
  """Builds the Google Cloud Console URL for a support case."""
  canonical = extract_case_name(case_name)
  parts = canonical.split("/")
  case_id = extract_case_id(canonical)
  if len(parts) == 4 and parts[0] == "projects":
    return (
        f"https://console.cloud.google.com/support/cases/detail/v2/{case_id}"
        f"?project={parts[1]}"
    )
  if len(parts) == 4 and parts[0] == "organizations":
    return (
        f"https://console.cloud.google.com/support/cases/detail/v2/{case_id}"
        f"?organizationId={parts[1]}"
    )
  return f"https://console.cloud.google.com/support/cases/detail/v2/{case_id}"


@dataclass(frozen=True)
class Actor:
  """Represents a user or Google Support agent on a case or comment."""

  display_name: str = ""
  email: str = ""
  username: str = ""
  google_support: bool = False

  @classmethod
  def from_api(cls, data: dict[str, Any] | None) -> "Actor":
    if not data:
      return cls()
    return cls(
        display_name=data.get("displayName", ""),
        email=data.get("email", ""),
        username=data.get("username", ""),
        google_support=bool(data.get("googleSupport", False)),
    )

  @property
  def friendly_name(self) -> str:
    if self.google_support:
      return self.display_name or "Google Cloud Support"
    return self.display_name or self.username or self.email or "Customer"


@dataclass(frozen=True)
class CaseClassification:
  """Cloud Support API v2 CaseClassification."""

  id: str
  display_name: str = ""

  @classmethod
  def from_api(cls, data: dict[str, Any] | None) -> "CaseClassification":
    if not data:
      return cls(id="", display_name="")
    return cls(
        id=data.get("id", ""),
        display_name=data.get("displayName", ""),
    )

  def to_api(self) -> dict[str, str]:
    payload: dict[str, str] = {"id": self.id}
    if self.display_name:
      payload["displayName"] = self.display_name
    return payload


@dataclass(frozen=True)
class SupportCase:
  """Cloud Support API v2 Case resource."""

  name: str
  display_name: str
  description: str = ""
  classification: CaseClassification = field(
      default_factory=lambda: CaseClassification(id="")
  )
  priority: CasePriority = CasePriority.P3
  state: CaseState = CaseState.NEW
  escalated: bool = False
  test_case: bool = False
  time_zone: str = ""
  language_code: str = "en"
  subscriber_email_addresses: tuple[str, ...] = ()
  create_time: str = ""
  update_time: str = ""
  creator: Actor = field(default_factory=Actor)
  contact_email: str = ""

  @classmethod
  def from_api(cls, data: dict[str, Any]) -> "SupportCase":
    return cls(
        name=data.get("name", ""),
        display_name=data.get("displayName", ""),
        description=data.get("description", ""),
        classification=CaseClassification.from_api(data.get("classification")),
        priority=CasePriority.parse(data.get("priority")),
        state=CaseState.parse(data.get("state")),
        escalated=bool(data.get("escalated", False)),
        test_case=bool(data.get("testCase", False)),
        time_zone=data.get("timeZone", ""),
        language_code=data.get("languageCode", "en"),
        subscriber_email_addresses=tuple(
            data.get("subscriberEmailAddresses") or ()
        ),
        create_time=data.get("createTime", ""),
        update_time=data.get("updateTime", ""),
        creator=Actor.from_api(data.get("creator")),
        contact_email=data.get("contactEmail", ""),
    )

  @property
  def case_id(self) -> str:
    return extract_case_id(self.name)

  @property
  def parent(self) -> str:
    parts = self.name.strip("/").split("/")
    return "/".join(parts[:2]) if len(parts) >= 2 else ""

  @property
  def console_url(self) -> str:
    return build_console_url(self.name)


@dataclass(frozen=True)
class CaseComment:
  """Cloud Support API v2 Comment resource."""

  name: str
  body: str
  create_time: str = ""
  creator: Actor = field(default_factory=Actor)

  @classmethod
  def from_api(cls, data: dict[str, Any]) -> "CaseComment":
    return cls(
        name=data.get("name", ""),
        body=data.get("body") or data.get("plainTextBody", ""),
        create_time=data.get("createTime", ""),
        creator=Actor.from_api(data.get("creator")),
    )

  @property
  def case_name(self) -> str:
    return extract_case_name(self.name)


@dataclass(frozen=True)
class CaseAttachment:
  """Cloud Support API v2 Attachment resource."""

  name: str
  filename: str = ""
  mime_type: str = ""
  size_bytes: int = 0
  create_time: str = ""
  creator: Actor = field(default_factory=Actor)

  @classmethod
  def from_api(cls, data: dict[str, Any]) -> "CaseAttachment":
    raw_size = data.get("sizeBytes", 0)
    try:
      size_bytes = int(raw_size)
    except (TypeError, ValueError):
      size_bytes = 0
    return cls(
        name=data.get("name", ""),
        filename=data.get("filename", ""),
        mime_type=data.get("mimeType", ""),
        size_bytes=size_bytes,
        create_time=data.get("createTime", ""),
        creator=Actor.from_api(data.get("creator")),
    )

  @property
  def case_name(self) -> str:
    return extract_case_name(self.name)


@dataclass
class TrackedCase:
  """Persistent mapping between a GCP Support Case and its Slack thread."""

  case_name: str
  case_id: str
  channel_id: str
  thread_ts: str
  display_name: str
  priority: str
  state: str
  escalated: bool = False
  last_update_time: str = ""
  waiting_on_google_since: str | None = None
  last_sla_alert_at: str | None = None
  sla_snoozed_until: str | None = None
  seen_comment_names: list[str] = field(default_factory=list)
  seen_attachment_names: list[str] = field(default_factory=list)
  created_by_slack_user: str = ""
  closed_at: str | None = None

  MAX_SEEN_ITEMS = 500

  def mark_comment_seen(self, comment_name: str) -> bool:
    """Marks a comment as seen; returns True if it was newly added."""
    if not comment_name or comment_name in self.seen_comment_names:
      return False
    self.seen_comment_names.append(comment_name)
    if len(self.seen_comment_names) > self.MAX_SEEN_ITEMS:
      self.seen_comment_names = self.seen_comment_names[-self.MAX_SEEN_ITEMS :]
    return True

  def mark_attachment_seen(self, attachment_name: str) -> bool:
    """Marks an attachment as seen; returns True if it was newly added."""
    if not attachment_name or attachment_name in self.seen_attachment_names:
      return False
    self.seen_attachment_names.append(attachment_name)
    if len(self.seen_attachment_names) > self.MAX_SEEN_ITEMS:
      self.seen_attachment_names = self.seen_attachment_names[
          -self.MAX_SEEN_ITEMS :
      ]
    return True

  def to_dict(self) -> dict[str, Any]:
    return {
        "case_name": self.case_name,
        "case_id": self.case_id,
        "channel_id": self.channel_id,
        "thread_ts": self.thread_ts,
        "display_name": self.display_name,
        "priority": self.priority,
        "state": self.state,
        "escalated": self.escalated,
        "last_update_time": self.last_update_time,
        "waiting_on_google_since": self.waiting_on_google_since,
        "last_sla_alert_at": self.last_sla_alert_at,
        "sla_snoozed_until": self.sla_snoozed_until,
        "seen_comment_names": list(self.seen_comment_names),
        "seen_attachment_names": list(self.seen_attachment_names),
        "created_by_slack_user": self.created_by_slack_user,
        "closed_at": self.closed_at,
    }

  @classmethod
  def from_dict(cls, data: dict[str, Any]) -> "TrackedCase":
    return cls(
        case_name=data["case_name"],
        case_id=data.get("case_id") or extract_case_id(data["case_name"]),
        channel_id=data["channel_id"],
        thread_ts=data["thread_ts"],
        display_name=data.get("display_name", ""),
        priority=data.get("priority", CasePriority.P3.value),
        state=data.get("state", CaseState.NEW.value),
        escalated=bool(data.get("escalated", False)),
        last_update_time=data.get("last_update_time", ""),
        waiting_on_google_since=data.get("waiting_on_google_since"),
        last_sla_alert_at=data.get("last_sla_alert_at"),
        sla_snoozed_until=data.get("sla_snoozed_until"),
        seen_comment_names=list(data.get("seen_comment_names") or []),
        seen_attachment_names=list(data.get("seen_attachment_names") or []),
        created_by_slack_user=data.get("created_by_slack_user", ""),
        closed_at=data.get("closed_at"),
    )
