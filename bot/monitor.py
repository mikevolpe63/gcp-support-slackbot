"""Hybrid case monitoring engine: Pub/Sub push, polling fallback, & SLA alerts."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
from typing import Any, Callable

from bot.config import BotConfig
from bot.models import (
    CaseComment,
    CaseState,
    SupportCase,
    TrackedCase,
    extract_case_name,
    format_rfc3339,
    parse_rfc3339,
)
from bot.slack_views import (
    build_attachment_blocks,
    build_case_card_blocks,
    build_case_update_blocks,
    build_comment_blocks,
    build_sla_alert_blocks,
)
from bot.state_store import StateStore
from bot.support_client import SupportApiError, SupportClientProtocol

logger = logging.getLogger(__name__)


def _utc_now() -> datetime:
  return datetime.now(timezone.utc)


class CaseMonitor:
  """Synchronizes GCP support case updates to Slack and evaluates SLA alerts."""

  def __init__(
      self,
      *,
      config: BotConfig,
      support_client: SupportClientProtocol,
      state_store: StateStore,
      slack_client: Any,
      now_fn: Callable[[], datetime] = _utc_now,
  ) -> None:
    self._config = config
    self._support = support_client
    self._store = state_store
    self._slack = slack_client
    self._now = now_fn

  def register_slack_case(
      self,
      *,
      case: SupportCase,
      channel_id: str,
      thread_ts: str,
      slack_user_id: str = "",
  ) -> TrackedCase:
    """Persists a newly opened Slack-initiated case in the state store."""
    now_iso = format_rfc3339(self._now())
    waiting_since = (
        (case.create_time or now_iso) if case.state.is_waiting_on_google else None
    )
    tracked = TrackedCase(
        case_name=case.name,
        case_id=case.case_id,
        channel_id=channel_id,
        thread_ts=thread_ts,
        display_name=case.display_name,
        priority=case.priority.value,
        state=case.state.value,
        escalated=case.escalated,
        last_update_time=case.update_time or now_iso,
        waiting_on_google_since=waiting_since,
        created_by_slack_user=slack_user_id,
    )
    self._store.save_case(tracked)
    return tracked

  def record_outbound_comment(
      self,
      *,
      case_name: str,
      comment: CaseComment,
  ) -> None:
    """Marks a bot-sent comment as seen so Pub/Sub/polling will not echo it."""
    tracked = self._store.get_case(case_name)
    if tracked is None:
      return
    tracked.mark_comment_seen(comment.name)
    if tracked.state != CaseState.CLOSED.value:
      if tracked.waiting_on_google_since is None:
        tracked.waiting_on_google_since = comment.create_time or format_rfc3339(
            self._now()
        )
    self._store.save_case(tracked)

  def handle_pubsub_envelope(self, envelope: dict[str, Any]) -> dict[str, Any]:
    """Processes a Cloud Pub/Sub push message from SupportEventSubscription.

    Per Cloud Support API v2 Pub/Sub documentation, event metadata arrives in
    `message.attributes` (`resource_name` and `notification_type`), while
    `message.data` is intentionally empty.
    """
    if not isinstance(envelope, dict) or "message" not in envelope:
      raise ValueError("Invalid Pub/Sub envelope: missing 'message' object.")

    message = envelope.get("message")
    if not isinstance(message, dict):
      raise ValueError("Invalid Pub/Sub envelope: 'message' must be an object.")

    attributes = message.get("attributes") or {}
    resource_name = str(attributes.get("resource_name", "")).strip()
    notification_type = str(attributes.get("notification_type", "")).strip()

    if not resource_name or not notification_type:
      logger.warning(
          "Ignoring Pub/Sub message missing required attributes: %s", attributes
      )
      return {"status": "ignored", "reason": "missing_attributes"}

    logger.info(
        "Processing Cloud Support event: type=%s resource=%s",
        notification_type,
        resource_name,
    )

    if "/comments/" in resource_name:
      if notification_type == "COMMENT_ADDED":
        return self.sync_comment(resource_name)
      logger.info("Ignoring comment notification_type=%s", notification_type)
      return {"status": "ignored", "reason": "unsupported_comment_event"}

    if "/attachments/" in resource_name:
      if notification_type == "ATTACHMENT_ADDED":
        return self.sync_attachment(resource_name)
      if notification_type == "ATTACHMENT_DELETED":
        return self._handle_attachment_deleted(resource_name)
      logger.info("Ignoring attachment notification_type=%s", notification_type)
      return {"status": "ignored", "reason": "unsupported_attachment_event"}

    if "/cases/" in resource_name:
      if notification_type in ("CASE_CREATED", "CASE_UPDATED"):
        return self.sync_case(resource_name, sync_comments=False)
      logger.info("Ignoring case notification_type=%s", notification_type)
      return {"status": "ignored", "reason": "unsupported_case_event"}

    logger.info("Ignoring unrecognized resource_name=%s", resource_name)
    return {"status": "ignored", "reason": "unrecognized_resource"}

  def sync_case(
      self,
      case_name: str,
      *,
      case: SupportCase | None = None,
      sync_comments: bool = False,
  ) -> dict[str, Any]:
    """Synchronizes a support case's latest metadata (and optionally comments)."""
    canonical_name = extract_case_name(case_name)
    fresh_case = case or self._support.get_case(canonical_name)
    tracked = self._store.get_case(canonical_name)

    if tracked is None:
      if (
          not self._config.auto_track_external_cases
          or not self._config.default_slack_channel
      ):
        return {"status": "untracked", "case_name": canonical_name}
      tracked = self._create_thread_for_external_case(
          fresh_case, seed_existing_comments=sync_comments
      )
      return {
          "status": "tracked_new",
          "case_name": canonical_name,
          "channel_id": tracked.channel_id,
          "thread_ts": tracked.thread_ts,
      }

    changes = self._compute_case_changes(tracked, fresh_case)
    now_iso = format_rfc3339(self._now())

    tracked.display_name = fresh_case.display_name
    tracked.priority = fresh_case.priority.value
    tracked.state = fresh_case.state.value
    tracked.escalated = fresh_case.escalated
    tracked.last_update_time = fresh_case.update_time or now_iso

    if fresh_case.state.is_waiting_on_google:
      if tracked.waiting_on_google_since is None:
        tracked.waiting_on_google_since = fresh_case.update_time or now_iso
    else:
      tracked.waiting_on_google_since = None
      if fresh_case.state == CaseState.CLOSED and tracked.closed_at is None:
        tracked.closed_at = fresh_case.update_time or now_iso

    if changes:
      fallback, blocks = build_case_update_blocks(fresh_case, changes)
      self._slack.chat_postMessage(
          channel=tracked.channel_id,
          thread_ts=tracked.thread_ts,
          text=fallback,
          blocks=blocks,
      )
      self._refresh_parent_card(tracked, fresh_case)

    comments_posted = 0
    if sync_comments:
      comments_posted = self._sync_missing_comments(tracked, fresh_case)

    self._store.save_case(tracked)
    return {
        "status": "updated" if (changes or comments_posted) else "unchanged",
        "case_name": canonical_name,
        "changes": changes,
        "comments_posted": comments_posted,
    }

  def sync_comment(self, comment_name: str) -> dict[str, Any]:
    """Fetches a single comment from CSAPI and posts it to Slack if unseen."""
    comment = self._support.get_comment(comment_name)
    case_name = comment.case_name
    tracked = self._store.get_case(case_name)
    case = self._support.get_case(case_name)

    if tracked is None:
      if (
          not self._config.auto_track_external_cases
          or not self._config.default_slack_channel
      ):
        return {"status": "untracked", "case_name": case_name}
      tracked = self._create_thread_for_external_case(
          case, seed_existing_comments=False
      )

    if not tracked.mark_comment_seen(comment.name):
      return {"status": "duplicate", "comment_name": comment.name}

    self._apply_comment_sla_transition(tracked, comment)
    fallback, blocks = build_comment_blocks(case, comment)
    self._slack.chat_postMessage(
        channel=tracked.channel_id,
        thread_ts=tracked.thread_ts,
        text=fallback,
        blocks=blocks,
    )
    self._store.save_case(tracked)
    return {
        "status": "posted",
        "case_name": case_name,
        "comment_name": comment.name,
    }

  def sync_attachment(self, attachment_name: str) -> dict[str, Any]:
    """Fetches attachment metadata and posts a thread notice if unseen."""
    attachment = self._support.get_attachment(attachment_name)
    case_name = attachment.case_name
    tracked = self._store.get_case(case_name)
    if tracked is None:
      return {"status": "untracked", "case_name": case_name}

    if not tracked.mark_attachment_seen(attachment.name):
      return {"status": "duplicate", "attachment_name": attachment.name}

    case = self._support.get_case(case_name)
    fallback, blocks = build_attachment_blocks(case, attachment)
    self._slack.chat_postMessage(
        channel=tracked.channel_id,
        thread_ts=tracked.thread_ts,
        text=fallback,
        blocks=blocks,
    )
    self._store.save_case(tracked)
    return {
        "status": "posted",
        "case_name": case_name,
        "attachment_name": attachment.name,
    }

  def _handle_attachment_deleted(self, attachment_name: str) -> dict[str, Any]:
    case_name = extract_case_name(attachment_name)
    tracked = self._store.get_case(case_name)
    if tracked is None:
      return {"status": "untracked", "case_name": case_name}
    attachment_id = attachment_name.split("/")[-1]
    self._slack.chat_postMessage(
        channel=tracked.channel_id,
        thread_ts=tracked.thread_ts,
        text=f":wastebasket: Attachment `{attachment_id}` was removed from case #{tracked.case_id}.",
    )
    return {"status": "posted", "attachment_name": attachment_name}

  def poll_for_updates(self) -> dict[str, Any]:
    """Polling fallback using cases.search(updateTime>...) + comments.list.

    Safe to run alongside Pub/Sub push notifications; all updates and comments
    are deduplicated via StateStore.
    """
    now = self._now()
    last_poll = self._store.get_last_poll_time()
    overlap = timedelta(minutes=self._config.poll_overlap_minutes)
    since = (last_poll - overlap) if last_poll is not None else (now - overlap)
    query = f'updateTime>"{format_rfc3339(since)}"'

    cases = self._support.search_cases(
        parent=self._config.gcp_support_parent,
        query=query,
        max_results=100,
    )

    updated_count = 0
    new_tracked_count = 0
    comments_posted = 0
    errors: list[str] = []

    for case in cases:
      try:
        result = self.sync_case(case.name, case=case, sync_comments=True)
        status = result.get("status")
        if status == "updated":
          updated_count += 1
        elif status == "tracked_new":
          new_tracked_count += 1
        comments_posted += int(result.get("comments_posted", 0))
      except Exception as exc:  # pylint: disable=broad-exception-caught
        logger.exception("Failed syncing polled case %s", case.name)
        errors.append(f"{case.name}: {exc}")

    if not errors:
      self._store.set_last_poll_time(now)

    return {
        "polled_since": format_rfc3339(since),
        "cases_scanned": len(cases),
        "cases_tracked_new": new_tracked_count,
        "cases_updated": updated_count,
        "comments_posted": comments_posted,
        "errors": errors,
    }

  def check_sla_staleness(self) -> dict[str, Any]:
    """Evaluates all open tracked cases and posts SLA staleness alerts."""
    now = self._now()
    open_cases = self._store.list_open_cases()
    alerts_sent = 0
    checked = 0
    errors: list[str] = []

    for tracked in open_cases:
      checked += 1
      if not self._is_candidate_for_sla_alert(tracked, now):
        continue

      waiting_since = parse_rfc3339(tracked.waiting_on_google_since)
      if waiting_since is None:
        continue
      target_minutes = self._config.sla_thresholds.minutes_for_priority(
          tracked.priority
      )
      waited_minutes = int((now - waiting_since).total_seconds() // 60)
      if waited_minutes < target_minutes:
        continue

      # Re-fetch live case details before paging Slack to avoid stale alerts.
      try:
        fresh_case = self._support.get_case(tracked.case_name)
      except SupportApiError as exc:
        logger.warning(
            "Skipping SLA check for %s due to API error: %s",
            tracked.case_name,
            exc,
        )
        errors.append(f"{tracked.case_name}: {exc}")
        continue

      if fresh_case.escalated or not fresh_case.state.is_waiting_on_google:
        self.sync_case(fresh_case.name, case=fresh_case, sync_comments=True)
        continue

      # Check whether Google Support posted a comment that polling hasn't seen yet.
      new_comments = self._sync_missing_comments(tracked, fresh_case)
      if new_comments > 0 and tracked.waiting_on_google_since is None:
        self._store.save_case(tracked)
        continue

      # Recalculate waited_minutes in case priority changed on the live case.
      tracked.priority = fresh_case.priority.value
      target_minutes = self._config.sla_thresholds.minutes_for_priority(
          tracked.priority
      )
      if waited_minutes < target_minutes:
        self._store.save_case(tracked)
        continue

      fallback, blocks = build_sla_alert_blocks(
          tracked=tracked,
          waited_minutes=waited_minutes,
          target_minutes=target_minutes,
          snooze_hours=self._config.sla_snooze_hours,
      )
      broadcast = (
          tracked.priority.upper() in self._config.sla_broadcast_priorities
      )
      self._slack.chat_postMessage(
          channel=tracked.channel_id,
          thread_ts=tracked.thread_ts,
          reply_broadcast=broadcast,
          text=fallback,
          blocks=blocks,
      )
      tracked.last_sla_alert_at = format_rfc3339(now)
      self._store.save_case(tracked)
      alerts_sent += 1

    return {
        "open_cases_checked": checked,
        "alerts_sent": alerts_sent,
        "errors": errors,
    }

  def snooze_sla_alerts(
      self, case_name: str, *, hours: int | None = None
  ) -> TrackedCase | None:
    """Suppresses SLA alerts for a tracked case for `hours` hours."""
    tracked = self._store.get_case(extract_case_name(case_name))
    if tracked is None:
      return None
    snooze_hours = hours or self._config.sla_snooze_hours
    until = self._now() + timedelta(hours=snooze_hours)
    tracked.sla_snoozed_until = format_rfc3339(until)
    self._store.save_case(tracked)
    return tracked

  def refresh_tracked_case_card(self, case: SupportCase) -> None:
    """Updates the stored metadata and parent Slack card after a bot action."""
    tracked = self._store.get_case(case.name)
    if tracked is None:
      return
    tracked.display_name = case.display_name
    tracked.priority = case.priority.value
    tracked.state = case.state.value
    tracked.escalated = case.escalated
    tracked.last_update_time = case.update_time or format_rfc3339(self._now())
    if not case.state.is_waiting_on_google:
      tracked.waiting_on_google_since = None
      if case.state == CaseState.CLOSED and tracked.closed_at is None:
        tracked.closed_at = tracked.last_update_time
    self._store.save_case(tracked)
    self._refresh_parent_card(tracked, case)

  def _is_candidate_for_sla_alert(
      self, tracked: TrackedCase, now: datetime
  ) -> bool:
    if tracked.escalated:
      return False
    if not CaseState.parse(tracked.state).is_waiting_on_google:
      return False
    if not tracked.waiting_on_google_since:
      return False
    snoozed_until = parse_rfc3339(tracked.sla_snoozed_until)
    if snoozed_until and now < snoozed_until:
      return False
    last_alert = parse_rfc3339(tracked.last_sla_alert_at)
    if last_alert:
      cooldown = timedelta(minutes=self._config.sla_alert_cooldown_minutes)
      if (now - last_alert) < cooldown:
        return False
    return True

  def _create_thread_for_external_case(
      self, case: SupportCase, *, seed_existing_comments: bool
  ) -> TrackedCase:
    fallback, blocks = build_case_card_blocks(case)
    resp = self._slack.chat_postMessage(
        channel=self._config.default_slack_channel,
        text=fallback,
        blocks=blocks,
    )
    thread_ts = resp["ts"]
    channel_id = resp.get("channel") or self._config.default_slack_channel
    tracked = self.register_slack_case(
        case=case,
        channel_id=channel_id,
        thread_ts=thread_ts,
    )
    if seed_existing_comments:
      comments = self._support.list_comments(case.name)
      for comment in comments:
        tracked.mark_comment_seen(comment.name)
        self._apply_comment_sla_transition(tracked, comment)
      self._store.save_case(tracked)
    return tracked

  def _sync_missing_comments(
      self, tracked: TrackedCase, case: SupportCase
  ) -> int:
    comments = self._support.list_comments(case.name)
    posted = 0
    for comment in comments:
      if not tracked.mark_comment_seen(comment.name):
        continue
      self._apply_comment_sla_transition(tracked, comment)
      fallback, blocks = build_comment_blocks(case, comment)
      self._slack.chat_postMessage(
          channel=tracked.channel_id,
          thread_ts=tracked.thread_ts,
          text=fallback,
          blocks=blocks,
      )
      posted += 1
    return posted

  def _apply_comment_sla_transition(
      self, tracked: TrackedCase, comment: CaseComment
  ) -> None:
    if comment.creator.google_support:
      tracked.waiting_on_google_since = None
      tracked.last_sla_alert_at = None
    elif (
        tracked.state != CaseState.CLOSED.value
        and tracked.waiting_on_google_since is None
    ):
      tracked.waiting_on_google_since = comment.create_time or format_rfc3339(
          self._now()
      )

  def _refresh_parent_card(
      self, tracked: TrackedCase, case: SupportCase
  ) -> None:
    fallback, blocks = build_case_card_blocks(
        case, opened_by_slack_user=tracked.created_by_slack_user
    )
    try:
      self._slack.chat_update(
          channel=tracked.channel_id,
          ts=tracked.thread_ts,
          text=fallback,
          blocks=blocks,
      )
    except Exception as exc:  # pylint: disable=broad-exception-caught
      logger.warning(
          "Could not update parent Slack card for %s: %s",
          case.name,
          exc,
      )

  @staticmethod
  def _compute_case_changes(
      tracked: TrackedCase, fresh: SupportCase
  ) -> list[str]:
    changes: list[str] = []
    if tracked.state != fresh.state.value:
      old_label = CaseState.parse(tracked.state).label
      changes.append(f"*State:* `{old_label}` → `{fresh.state.label}`")
    if tracked.priority != fresh.priority.value:
      changes.append(
          f"*Priority:* `{tracked.priority}` → `{fresh.priority.value}`"
      )
    if tracked.escalated != fresh.escalated:
      status_str = "Escalated :rotating_light:" if fresh.escalated else "Cleared"
      changes.append(f"*Escalation:* {status_str}")
    if tracked.display_name and tracked.display_name != fresh.display_name:
      changes.append(f"*Summary:* {fresh.display_name}")
    return changes
