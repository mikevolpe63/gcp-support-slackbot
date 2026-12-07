"""Typed configuration loader for the GCP Cloud Support Slackbot."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from typing import Mapping


def _parse_bool(value: str | None, default: bool) -> bool:
  if value is None or value == "":
    return default
  normalized = value.strip().lower()
  if normalized in ("1", "true", "yes", "on"):
    return True
  if normalized in ("0", "false", "no", "off"):
    return False
  raise ValueError(f"Invalid boolean environment value: {value!r}")


def _parse_int(value: str | None, default: int, *, minimum: int = 0) -> int:
  if value is None or value.strip() == "":
    return default
  parsed = int(value.strip())
  if parsed < minimum:
    raise ValueError(f"Expected integer >= {minimum}, got {parsed}")
  return parsed


def _parse_csv(value: str | None, default: tuple[str, ...] = ()) -> tuple[str, ...]:
  if value is None or value.strip() == "":
    return default
  return tuple(item.strip() for item in value.split(",") if item.strip())


def normalize_support_parent(raw: str) -> str:
  """Normalizes and validates a Cloud Support parent resource name.

  Accepts:
    - 'organizations/<id>'
    - 'projects/<id_or_number>'
    - bare '<project_id>' (normalized to 'projects/<project_id>')
  """
  cleaned = raw.strip()
  if not cleaned:
    raise ValueError("GCP support parent cannot be empty.")
  if cleaned.startswith("/") or cleaned.endswith("/"):
    raise ValueError(
        f"Invalid GCP support parent {raw!r}; expected"
        " 'organizations/<id>' or 'projects/<id>'."
    )
  if "/" in cleaned:
    parts = cleaned.split("/")
    if (
        len(parts) != 2
        or parts[0] not in ("organizations", "projects")
        or not parts[1]
    ):
      raise ValueError(
          f"Invalid GCP support parent {raw!r}; expected"
          " 'organizations/<id>', 'projects/<id>', or a bare project ID."
      )
    return cleaned
  if cleaned in ("organizations", "projects"):
    raise ValueError(
        f"Invalid GCP support parent {raw!r}; missing resource identifier."
    )
  return f"projects/{cleaned}"


@dataclass(frozen=True)
class SlaThresholds:
  """Maximum wait time (in minutes) on Google Support before alerting."""

  p0_minutes: int = 15
  p1_minutes: int = 15
  p2_minutes: int = 240
  p3_minutes: int = 480
  p4_minutes: int = 1440

  def minutes_for_priority(self, priority: str) -> int:
    mapping = {
        "P0": self.p0_minutes,
        "P1": self.p1_minutes,
        "P2": self.p2_minutes,
        "P3": self.p3_minutes,
        "P4": self.p4_minutes,
    }
    return mapping.get(priority.upper(), self.p3_minutes)


@dataclass(frozen=True)
class BotConfig:
  """Immutable runtime configuration for the Slackbot."""

  # Slack settings
  slack_bot_token: str = ""
  slack_signing_secret: str = ""
  default_slack_channel: str = ""
  slack_command_name: str = "/gcp-support"
  slack_process_before_response: bool = False

  # GCP Cloud Support settings
  gcp_support_parent: str = ""
  gcp_default_project: str = ""
  gcp_allow_test_cases: bool = False
  gcp_default_timezone: str = "America/New_York"
  gcp_default_language: str = "en"
  classification_cache_ttl_seconds: int = 21600

  # Persistence & hybrid monitoring
  state_backend: str = "firestore"
  firestore_project: str = ""
  firestore_database: str = "(default)"
  firestore_collection_prefix: str = "gcp_support_bot"
  auto_track_external_cases: bool = True
  poll_overlap_minutes: int = 30

  # SLA staleness alerting
  sla_thresholds: SlaThresholds = field(default_factory=SlaThresholds)
  sla_alert_cooldown_minutes: int = 60
  sla_snooze_hours: int = 4
  sla_broadcast_priorities: tuple[str, ...] = ("P0", "P1")

  # Security for Pub/Sub Push & Cloud Scheduler webhooks
  verify_gcp_oidc: bool = True
  service_url: str = ""
  allowed_push_service_accounts: tuple[str, ...] = ()

  # Server settings
  port: int = 8080
  log_level: str = "INFO"

  @classmethod
  def from_env(cls, env: Mapping[str, str] | None = None) -> "BotConfig":
    """Loads BotConfig from environment variables."""
    source = os.environ if env is None else env

    raw_parent = source.get("GCP_SUPPORT_PARENT", "").strip()
    parent = normalize_support_parent(raw_parent) if raw_parent else ""

    state_backend = source.get("STATE_BACKEND", "firestore").strip().lower()
    if state_backend not in ("firestore", "memory"):
      raise ValueError(
          f"Unsupported STATE_BACKEND {state_backend!r}; expected 'firestore'"
          " or 'memory'."
      )

    command_name = source.get("SLACK_COMMAND_NAME", "/gcp-support").strip()
    if not command_name.startswith("/"):
      command_name = f"/{command_name}"

    sla_thresholds = SlaThresholds(
        p0_minutes=_parse_int(source.get("SLA_P0_MINUTES"), 15, minimum=1),
        p1_minutes=_parse_int(source.get("SLA_P1_MINUTES"), 15, minimum=1),
        p2_minutes=_parse_int(source.get("SLA_P2_MINUTES"), 240, minimum=1),
        p3_minutes=_parse_int(source.get("SLA_P3_MINUTES"), 480, minimum=1),
        p4_minutes=_parse_int(source.get("SLA_P4_MINUTES"), 1440, minimum=1),
    )

    broadcast_priorities = tuple(
        p.upper()
        for p in _parse_csv(source.get("SLA_BROADCAST_PRIORITIES"), ("P0", "P1"))
    )

    return cls(
        slack_bot_token=source.get("SLACK_BOT_TOKEN", "").strip(),
        slack_signing_secret=source.get("SLACK_SIGNING_SECRET", "").strip(),
        default_slack_channel=source.get("DEFAULT_SLACK_CHANNEL", "").strip(),
        slack_command_name=command_name,
        slack_process_before_response=_parse_bool(
            source.get("SLACK_PROCESS_BEFORE_RESPONSE"), False
        ),
        gcp_support_parent=parent,
        gcp_default_project=source.get("GCP_DEFAULT_PROJECT", "").strip(),
        gcp_allow_test_cases=_parse_bool(
            source.get("GCP_ALLOW_TEST_CASES"), False
        ),
        gcp_default_timezone=source.get(
            "GCP_DEFAULT_TIMEZONE", "America/New_York"
        ).strip(),
        gcp_default_language=source.get("GCP_DEFAULT_LANGUAGE", "en").strip(),
        classification_cache_ttl_seconds=_parse_int(
            source.get("CLASSIFICATION_CACHE_TTL_SECONDS"), 21600, minimum=60
        ),
        state_backend=state_backend,
        firestore_project=source.get("FIRESTORE_PROJECT", "").strip(),
        firestore_database=source.get("FIRESTORE_DATABASE", "(default)").strip(),
        firestore_collection_prefix=source.get(
            "FIRESTORE_COLLECTION_PREFIX", "gcp_support_bot"
        ).strip(),
        auto_track_external_cases=_parse_bool(
            source.get("AUTO_TRACK_EXTERNAL_CASES"), True
        ),
        poll_overlap_minutes=_parse_int(
            source.get("POLL_OVERLAP_MINUTES"), 30, minimum=1
        ),
        sla_thresholds=sla_thresholds,
        sla_alert_cooldown_minutes=_parse_int(
            source.get("SLA_ALERT_COOLDOWN_MINUTES"), 60, minimum=1
        ),
        sla_snooze_hours=_parse_int(
            source.get("SLA_SNOOZE_HOURS"), 4, minimum=1
        ),
        sla_broadcast_priorities=broadcast_priorities,
        verify_gcp_oidc=_parse_bool(source.get("VERIFY_GCP_OIDC"), True),
        service_url=source.get("SERVICE_URL", "").strip().rstrip("/"),
        allowed_push_service_accounts=_parse_csv(
            source.get("ALLOWED_PUSH_SERVICE_ACCOUNTS")
        ),
        port=_parse_int(source.get("PORT"), 8080, minimum=1),
        log_level=source.get("LOG_LEVEL", "INFO").strip().upper(),
    )

  def validate_for_runtime(self) -> None:
    """Validates required settings before serving production traffic."""
    missing = []
    if not self.slack_bot_token:
      missing.append("SLACK_BOT_TOKEN")
    if not self.slack_signing_secret:
      missing.append("SLACK_SIGNING_SECRET")
    if not self.gcp_support_parent:
      missing.append("GCP_SUPPORT_PARENT")
    if missing:
      raise ValueError(
          f"Missing required environment variable(s): {', '.join(missing)}"
      )
