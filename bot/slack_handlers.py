"""Slack Bolt command, modal, button, options, and event handlers."""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from bot.config import BotConfig, normalize_support_parent
from bot.models import (
    CasePriority,
    EscalationReason,
    SupportCase,
)
from bot.monitor import CaseMonitor
from bot.slack_views import (
    ACTION_CLASSIFICATION_SELECT,
    ACTION_CLOSE_CASE,
    ACTION_OPEN_COMMENT_MODAL,
    ACTION_OPEN_ESCALATE_MODAL,
    ACTION_REFRESH_CASE,
    ACTION_SNOOZE_SLA,
    BLOCK_CLASSIFICATION,
    BLOCK_COMMENT_BODY,
    BLOCK_DESCRIPTION,
    BLOCK_ESCALATION_CASE,
    BLOCK_ESCALATION_JUSTIFICATION,
    BLOCK_ESCALATION_REASON,
    BLOCK_PARENT,
    BLOCK_PRIORITY,
    BLOCK_SUBSCRIBERS,
    BLOCK_SUMMARY,
    BLOCK_TEST_CASE,
    INPUT_COMMENT_BODY,
    INPUT_DESCRIPTION,
    INPUT_ESCALATION_CASE,
    INPUT_ESCALATION_JUSTIFICATION,
    INPUT_ESCALATION_REASON,
    INPUT_PARENT,
    INPUT_PRIORITY,
    INPUT_SUBSCRIBERS,
    INPUT_SUMMARY,
    INPUT_TEST_CASE,
    MODAL_ADD_COMMENT,
    MODAL_ESCALATE_CASE,
    MODAL_OPEN_CASE,
    build_add_comment_modal,
    build_case_card_blocks,
    build_case_list_blocks,
    build_classification_options,
    build_escalate_case_modal,
    build_help_blocks,
    build_open_case_modal,
)
from bot.state_store import StateStore
from bot.support_client import SupportApiError, SupportClientProtocol

logger = logging.getLogger(__name__)

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_MENTION_RE = re.compile(r"<@[A-Z0-9]+>\s*")


class SupportSlackHandlers:
  """Encapsulates all Slack interactions for GCP Cloud Support."""

  def __init__(
      self,
      *,
      config: BotConfig,
      support_client: SupportClientProtocol,
      state_store: StateStore,
      monitor: CaseMonitor,
  ) -> None:
    self._config = config
    self._support = support_client
    self._store = state_store
    self._monitor = monitor

  def register(self, bolt_app: Any) -> None:
    """Attaches all command, modal, action, option, and event listeners."""
    bolt_app.command(self._config.slack_command_name)(self.handle_command)
    bolt_app.options(ACTION_CLASSIFICATION_SELECT)(
        self.handle_classification_options
    )
    bolt_app.view(MODAL_OPEN_CASE)(self.handle_open_case_submission)
    bolt_app.view(MODAL_ESCALATE_CASE)(self.handle_escalate_case_submission)
    bolt_app.view(MODAL_ADD_COMMENT)(self.handle_add_comment_submission)
    bolt_app.action(ACTION_OPEN_ESCALATE_MODAL)(
        self.handle_open_escalate_action
    )
    bolt_app.action(ACTION_OPEN_COMMENT_MODAL)(self.handle_open_comment_action)
    bolt_app.action(ACTION_REFRESH_CASE)(self.handle_refresh_case_action)
    bolt_app.action(ACTION_CLOSE_CASE)(self.handle_close_case_action)
    bolt_app.action(ACTION_SNOOZE_SLA)(self.handle_snooze_sla_action)
    bolt_app.event("app_mention")(self.handle_app_mention)

  # ---------------------------------------------------------------------------
  # Slash command router: /gcp-support <subcommand> [args...]
  # ---------------------------------------------------------------------------
  def handle_command(
      self, ack: Any, body: dict[str, Any], client: Any, respond: Any
  ) -> None:
    ack()
    raw_text = (body.get("text") or "").strip()
    channel_id = body.get("channel_id", "")
    user_id = body.get("user_id", "")
    trigger_id = body.get("trigger_id", "")

    tokens = raw_text.split()
    subcommand = tokens[0].lower() if tokens else "open"
    args = tokens[1:]

    try:
      if subcommand == "open":
        client.views_open(
            trigger_id=trigger_id,
            view=build_open_case_modal(
                channel_id=channel_id,
                default_parent=self._config.gcp_support_parent,
                default_project=self._config.gcp_default_project,
                allow_test_cases=self._config.gcp_allow_test_cases,
            ),
        )
        return

      if subcommand == "escalate":
        case_name = self._resolve_case_name(args[0]) if args else ""
        case_id = case_name.split("/")[-1] if case_name else ""
        client.views_open(
            trigger_id=trigger_id,
            view=build_escalate_case_modal(
                case_name=case_name,
                case_id=case_id,
                channel_id=channel_id,
            ),
        )
        return

      if subcommand == "status":
        if not args:
          respond(
              f"Usage: `{self._config.slack_command_name} status <case_id>`"
          )
          return
        case_name = self._resolve_case_name(args[0])
        case = self._support.get_case(case_name)
        fallback, blocks = build_case_card_blocks(case)
        respond(text=fallback, blocks=blocks, response_type="ephemeral")
        return

      if subcommand == "list":
        mode = args[0].lower() if args else "open"
        query_map = {"open": "state=OPEN", "closed": "state=CLOSED", "all": ""}
        if mode not in query_map:
          respond(
              f"Usage: `{self._config.slack_command_name} list"
              " [open|closed|all]`"
          )
          return
        cases = self._support.search_cases(
            parent=self._config.gcp_support_parent,
            query=query_map[mode],
            max_results=50,
        )
        fallback, blocks = build_case_list_blocks(
            cases,
            parent=self._config.gcp_support_parent,
            filter_label=mode.upper(),
        )
        respond(text=fallback, blocks=blocks, response_type="ephemeral")
        return

      if subcommand == "comment":
        if not args:
          respond(
              f"Usage: `{self._config.slack_command_name} comment <case_id>"
              " [message]`"
          )
          return
        case_name = self._resolve_case_name(args[0])
        if len(args) == 1:
          client.views_open(
              trigger_id=trigger_id,
              view=build_add_comment_modal(
                  case_name=case_name,
                  case_id=case_name.split("/")[-1],
                  channel_id=channel_id,
              ),
          )
          return
        message_text = raw_text.split(None, 2)[2].strip()
        self._post_comment_from_slack(
            client=client,
            case_name=case_name,
            slack_user_id=user_id,
            raw_body=message_text,
            fallback_channel_id=channel_id,
        )
        respond(
            f":white_check_mark: Comment added to `{case_name}`.",
            response_type="ephemeral",
        )
        return

      if subcommand == "priority":
        if len(args) < 2:
          respond(
              f"Usage: `{self._config.slack_command_name} priority <case_id>"
              " <P1|P2|P3|P4>`"
          )
          return
        case_name = self._resolve_case_name(args[0])
        priority = CasePriority.parse(args[1])
        if priority == CasePriority.PRIORITY_UNSPECIFIED:
          respond("Priority must be one of `P0`, `P1`, `P2`, `P3`, or `P4`.")
          return
        updated = self._support.update_case_priority(case_name, priority)
        self._monitor.refresh_tracked_case_card(updated)
        self._notify_case_thread(
            client=client,
            case=updated,
            fallback_channel_id=channel_id,
            text=(
                f":label: <@{user_id}> updated priority of case"
                f" *#{updated.case_id}* to `{updated.priority.value}`."
            ),
        )
        respond(
            f":white_check_mark: Updated case *#{updated.case_id}* priority to"
            f" `{updated.priority.value}`.",
            response_type="ephemeral",
        )
        return

      if subcommand == "close":
        if not args:
          respond(
              f"Usage: `{self._config.slack_command_name} close <case_id>`"
          )
          return
        case_name = self._resolve_case_name(args[0])
        closed = self._support.close_case(case_name)
        self._monitor.refresh_tracked_case_card(closed)
        self._notify_case_thread(
            client=client,
            case=closed,
            fallback_channel_id=channel_id,
            text=(
                f":white_check_mark: <@{user_id}> closed case"
                f" *#{closed.case_id}*."
            ),
        )
        respond(
            f":white_check_mark: Case *#{closed.case_id}* has been closed.",
            response_type="ephemeral",
        )
        return

      if subcommand == "sync":
        poll_summary = self._monitor.poll_for_updates()
        sla_summary = self._monitor.check_sla_staleness()
        respond(
            (
                ":arrows_counterclockwise: *Manual Sync Complete*\n"
                f"• Cases scanned: `{poll_summary['cases_scanned']}`\n"
                f"• Newly tracked: `{poll_summary['cases_tracked_new']}`\n"
                f"• Updated: `{poll_summary['cases_updated']}`\n"
                f"• Comments posted: `{poll_summary['comments_posted']}`\n"
                f"• SLA alerts sent: `{sla_summary['alerts_sent']}`"
            ),
            response_type="ephemeral",
        )
        return

      fallback, blocks = build_help_blocks(self._config.slack_command_name)
      respond(text=fallback, blocks=blocks, response_type="ephemeral")

    except SupportApiError as exc:
      respond(text=exc.to_slack_message(), response_type="ephemeral")
    except ValueError as exc:
      respond(text=f":warning: {exc}", response_type="ephemeral")
    except Exception as exc:  # pylint: disable=broad-exception-caught
      logger.exception("Unhandled error in slash command '%s'", raw_text)
      respond(
          text=f":x: Unexpected error processing command: `{exc}`",
          response_type="ephemeral",
      )

  # ---------------------------------------------------------------------------
  # Dynamic external_select options loader for GCP Case Classifications
  # ---------------------------------------------------------------------------
  def handle_classification_options(
      self, ack: Any, payload: dict[str, Any]
  ) -> None:
    query = str(payload.get("value", "")).strip()
    try:
      classifications = self._support.search_case_classifications(
          query=query, use_cache=True
      )
      options = build_classification_options(
          classifications, self._support.encode_classification_value
      )
      ack(options=options)
    except Exception as exc:  # pylint: disable=broad-exception-caught
      logger.error("Failed loading case classifications: %s", exc)
      ack(options=[])

  # ---------------------------------------------------------------------------
  # Modal submissions
  # ---------------------------------------------------------------------------
  def handle_open_case_submission(
      self, ack: Any, body: dict[str, Any], client: Any
  ) -> None:
    view = body["view"]
    values = view["state"]["values"]
    metadata = json.loads(view.get("private_metadata") or "{}")
    channel_id = metadata.get("channel_id") or self._config.default_slack_channel
    user_id = body["user"]["id"]

    raw_parent = (
        values[BLOCK_PARENT][INPUT_PARENT].get("value") or ""
    ).strip()
    summary = (values[BLOCK_SUMMARY][INPUT_SUMMARY].get("value") or "").strip()
    priority = (
        values[BLOCK_PRIORITY][INPUT_PRIORITY]["selected_option"]["value"]
    )
    classification_opt = values[BLOCK_CLASSIFICATION][
        ACTION_CLASSIFICATION_SELECT
    ].get("selected_option")
    description = (
        values[BLOCK_DESCRIPTION][INPUT_DESCRIPTION].get("value") or ""
    ).strip()
    raw_subscribers = (
        values.get(BLOCK_SUBSCRIBERS, {})
        .get(INPUT_SUBSCRIBERS, {})
        .get("value")
        or ""
    ).strip()
    test_case_selected = (
        values.get(BLOCK_TEST_CASE, {})
        .get(INPUT_TEST_CASE, {})
        .get("selected_options")
        or []
    )
    is_test_case = self._config.gcp_allow_test_cases and bool(
        test_case_selected
    )

    errors: dict[str, str] = {}
    parent = ""
    try:
      parent = normalize_support_parent(raw_parent)
    except ValueError as exc:
      errors[BLOCK_PARENT] = str(exc)

    if not summary:
      errors[BLOCK_SUMMARY] = "Please enter a short summary."
    if not classification_opt or not classification_opt.get("value"):
      errors[BLOCK_CLASSIFICATION] = "Please select a valid classification."
    if not description:
      errors[BLOCK_DESCRIPTION] = "Please provide a description of the issue."

    subscriber_emails: list[str] = []
    if raw_subscribers:
      for email in raw_subscribers.split(","):
        cleaned = email.strip()
        if not cleaned:
          continue
        if not _EMAIL_RE.match(cleaned):
          errors[BLOCK_SUBSCRIBERS] = f"Invalid email address: {cleaned}"
          break
        subscriber_emails.append(cleaned)

    if errors:
      ack(response_action="errors", errors=errors)
      return

    ack()

    try:
      classification_id = classification_opt["value"]
      created_case = self._support.create_case(
          parent=parent,
          display_name=summary,
          description=description,
          classification_id=classification_id,
          priority=priority,
          subscriber_emails=subscriber_emails,
          time_zone=self._config.gcp_default_timezone,
          language_code=self._config.gcp_default_language,
          test_case=is_test_case,
      )

      target_channel = channel_id or user_id
      fallback, blocks = build_case_card_blocks(
          created_case, opened_by_slack_user=user_id
      )
      resp = client.chat_postMessage(
          channel=target_channel,
          text=fallback,
          blocks=blocks,
      )
      self._monitor.register_slack_case(
          case=created_case,
          channel_id=resp.get("channel") or target_channel,
          thread_ts=resp["ts"],
          slack_user_id=user_id,
      )
    except SupportApiError as exc:
      self._post_error_feedback(client, channel_id, user_id, exc.to_slack_message())
    except Exception as exc:  # pylint: disable=broad-exception-caught
      logger.exception("Failed to create support case from Slack modal")
      self._post_error_feedback(
          client,
          channel_id,
          user_id,
          f":x: Failed to create GCP support case: `{exc}`",
      )

  def handle_escalate_case_submission(
      self, ack: Any, body: dict[str, Any], client: Any
  ) -> None:
    view = body["view"]
    values = view["state"]["values"]
    metadata = json.loads(view.get("private_metadata") or "{}")
    user_id = body["user"]["id"]

    raw_case = metadata.get("case_name", "").strip()
    if not raw_case and BLOCK_ESCALATION_CASE in values:
      raw_case = (
          values[BLOCK_ESCALATION_CASE][INPUT_ESCALATION_CASE].get("value")
          or ""
      ).strip()

    reason_str = values[BLOCK_ESCALATION_REASON][INPUT_ESCALATION_REASON][
        "selected_option"
    ]["value"]
    justification = (
        values[BLOCK_ESCALATION_JUSTIFICATION][
            INPUT_ESCALATION_JUSTIFICATION
        ].get("value")
        or ""
    ).strip()

    errors: dict[str, str] = {}
    case_name = ""
    if not raw_case:
      errors[BLOCK_ESCALATION_CASE] = "Please specify a case ID or resource name."
    else:
      try:
        case_name = self._resolve_case_name(raw_case)
      except ValueError as exc:
        errors[BLOCK_ESCALATION_CASE] = str(exc)

    if len(justification) < 10:
      errors[BLOCK_ESCALATION_JUSTIFICATION] = (
          "Please provide a justification (at least 10 characters)."
      )

    if errors:
      ack(response_action="errors", errors=errors)
      return

    ack()

    channel_id = metadata.get("channel_id") or self._config.default_slack_channel
    thread_ts = metadata.get("thread_ts") or ""

    try:
      reason = EscalationReason.parse(reason_str)
      escalated_case = self._support.escalate_case(
          case_name=case_name,
          reason=reason,
          justification=justification,
      )
      self._monitor.refresh_tracked_case_card(escalated_case)
      self._notify_case_thread(
          client=client,
          case=escalated_case,
          fallback_channel_id=channel_id,
          explicit_thread_ts=thread_ts,
          reply_broadcast=True,
          text=(
              f":rotating_light: *Case #{escalated_case.case_id} Escalated* by"
              f" <@{user_id}>\n"
              f"*Reason:* `{reason.label}`\n"
              f"*Justification:* {justification}\n"
              f"<{escalated_case.console_url}|View in Cloud Console>"
          ),
      )
    except SupportApiError as exc:
      self._post_error_feedback(client, channel_id, user_id, exc.to_slack_message())
    except Exception as exc:  # pylint: disable=broad-exception-caught
      logger.exception("Failed to escalate case %s", case_name)
      self._post_error_feedback(
          client,
          channel_id,
          user_id,
          f":x: Failed to escalate case `{case_name}`: `{exc}`",
      )

  def handle_add_comment_submission(
      self, ack: Any, body: dict[str, Any], client: Any
  ) -> None:
    view = body["view"]
    values = view["state"]["values"]
    metadata = json.loads(view.get("private_metadata") or "{}")
    user_id = body["user"]["id"]

    comment_body = (
        values[BLOCK_COMMENT_BODY][INPUT_COMMENT_BODY].get("value") or ""
    ).strip()
    if not comment_body:
      ack(
          response_action="errors",
          errors={BLOCK_COMMENT_BODY: "Comment cannot be empty."},
      )
      return

    ack()

    case_name = metadata.get("case_name", "")
    channel_id = metadata.get("channel_id") or self._config.default_slack_channel
    thread_ts = metadata.get("thread_ts") or ""

    try:
      self._post_comment_from_slack(
          client=client,
          case_name=case_name,
          slack_user_id=user_id,
          raw_body=comment_body,
          fallback_channel_id=channel_id,
          explicit_thread_ts=thread_ts,
      )
    except SupportApiError as exc:
      self._post_error_feedback(client, channel_id, user_id, exc.to_slack_message())
    except Exception as exc:  # pylint: disable=broad-exception-caught
      logger.exception("Failed posting comment to %s", case_name)
      self._post_error_feedback(
          client,
          channel_id,
          user_id,
          f":x: Failed to post comment to `{case_name}`: `{exc}`",
      )

  # ---------------------------------------------------------------------------
  # Interactive button actions
  # ---------------------------------------------------------------------------
  def handle_open_escalate_action(
      self, ack: Any, body: dict[str, Any], client: Any
  ) -> None:
    ack()
    action = body["actions"][0]
    payload = json.loads(action.get("value") or "{}")
    case_name = payload.get("case_name", "")
    channel_id = body.get("channel", {}).get("id", "")
    message = body.get("message") or {}
    thread_ts = message.get("thread_ts") or message.get("ts") or ""

    client.views_open(
        trigger_id=body["trigger_id"],
        view=build_escalate_case_modal(
            case_name=case_name,
            case_id=case_name.split("/")[-1] if case_name else "",
            channel_id=channel_id,
            thread_ts=thread_ts,
            default_reason=payload.get(
                "reason", EscalationReason.RESOLUTION_TIME.value
            ),
            default_justification=payload.get("justification", ""),
        ),
    )

  def handle_open_comment_action(
      self, ack: Any, body: dict[str, Any], client: Any
  ) -> None:
    ack()
    action = body["actions"][0]
    payload = json.loads(action.get("value") or "{}")
    case_name = payload.get("case_name", "")
    channel_id = body.get("channel", {}).get("id", "")
    message = body.get("message") or {}
    thread_ts = message.get("thread_ts") or message.get("ts") or ""

    client.views_open(
        trigger_id=body["trigger_id"],
        view=build_add_comment_modal(
            case_name=case_name,
            case_id=case_name.split("/")[-1] if case_name else "",
            channel_id=channel_id,
            thread_ts=thread_ts,
        ),
    )

  def handle_refresh_case_action(
      self, ack: Any, body: dict[str, Any], client: Any
  ) -> None:
    ack()
    action = body["actions"][0]
    payload = json.loads(action.get("value") or "{}")
    case_name = payload.get("case_name", "")
    channel_id = body.get("channel", {}).get("id", "")
    user_id = body["user"]["id"]

    try:
      result = self._monitor.sync_case(case_name, sync_comments=True)
      status = result.get("status")
      comments_posted = result.get("comments_posted", 0)
      msg = (
          f":arrows_counterclockwise: Refreshed `{case_name}` — status:"
          f" `{status}`, new comments: `{comments_posted}`."
      )
      if channel_id:
        client.chat_postEphemeral(
            channel=channel_id, user=user_id, text=msg
        )
    except SupportApiError as exc:
      self._post_error_feedback(client, channel_id, user_id, exc.to_slack_message())

  def handle_close_case_action(
      self, ack: Any, body: dict[str, Any], client: Any
  ) -> None:
    ack()
    action = body["actions"][0]
    payload = json.loads(action.get("value") or "{}")
    case_name = payload.get("case_name", "")
    channel_id = body.get("channel", {}).get("id", "")
    message = body.get("message") or {}
    thread_ts = message.get("thread_ts") or message.get("ts") or ""
    user_id = body["user"]["id"]

    try:
      closed_case = self._support.close_case(case_name)
      self._monitor.refresh_tracked_case_card(closed_case)
      self._notify_case_thread(
          client=client,
          case=closed_case,
          fallback_channel_id=channel_id,
          explicit_thread_ts=thread_ts,
          text=(
              f":white_check_mark: Case *#{closed_case.case_id}* closed by"
              f" <@{user_id}>."
          ),
      )
    except SupportApiError as exc:
      self._post_error_feedback(client, channel_id, user_id, exc.to_slack_message())

  def handle_snooze_sla_action(
      self, ack: Any, body: dict[str, Any], client: Any
  ) -> None:
    ack()
    action = body["actions"][0]
    payload = json.loads(action.get("value") or "{}")
    case_name = payload.get("case_name", "")
    hours = int(payload.get("hours") or self._config.sla_snooze_hours)
    channel_id = body.get("channel", {}).get("id", "")
    message = body.get("message") or {}
    thread_ts = message.get("thread_ts") or message.get("ts") or ""
    user_id = body["user"]["id"]

    tracked = self._monitor.snooze_sla_alerts(case_name, hours=hours)
    if tracked and channel_id:
      client.chat_postMessage(
          channel=channel_id,
          thread_ts=thread_ts or tracked.thread_ts,
          text=(
              f":zzz: <@{user_id}> snoozed SLA staleness alerts for case"
              f" *#{tracked.case_id}* for *{hours}h*."
          ),
      )

  # ---------------------------------------------------------------------------
  # @mention inside a tracked case thread -> forwards comment to Google Support
  # ---------------------------------------------------------------------------
  def handle_app_mention(self, event: dict[str, Any], client: Any) -> None:
    thread_ts = event.get("thread_ts")
    channel_id = event.get("channel", "")
    user_id = event.get("user", "")
    if not thread_ts or not channel_id:
      return

    tracked = self._store.find_case_by_thread(channel_id, thread_ts)
    if tracked is None:
      return

    cleaned_text = _MENTION_RE.sub("", event.get("text") or "").strip()
    if not cleaned_text:
      return

    try:
      self._post_comment_from_slack(
          client=client,
          case_name=tracked.case_name,
          slack_user_id=user_id,
          raw_body=cleaned_text,
          fallback_channel_id=channel_id,
          explicit_thread_ts=thread_ts,
          echo_to_thread=False,
      )
      if event.get("ts"):
        try:
          client.reactions_add(
              channel=channel_id,
              timestamp=event["ts"],
              name="white_check_mark",
          )
        except Exception:  # pylint: disable=broad-exception-caught
          logger.debug("Optional reaction add skipped.", exc_info=True)
    except SupportApiError as exc:
      client.chat_postMessage(
          channel=channel_id,
          thread_ts=thread_ts,
          text=exc.to_slack_message(),
      )

  # ---------------------------------------------------------------------------
  # Internal helpers
  # ---------------------------------------------------------------------------
  def _resolve_case_name(self, case_ref: str) -> str:
    """Resolves a short numeric case ID or full resource name."""
    cleaned = case_ref.strip().lstrip("#")
    if not cleaned:
      raise ValueError("Case ID cannot be empty.")
    if "/cases/" in cleaned:
      return cleaned
    tracked = self._store.find_case_by_id(cleaned)
    if tracked is not None:
      return tracked.case_name
    if not self._config.gcp_support_parent:
      raise ValueError(
          f"Cannot resolve short case ID {cleaned!r} without"
          " GCP_SUPPORT_PARENT; pass full resource name"
          " 'projects/<id>/cases/<case_id>'."
      )
    return f"{self._config.gcp_support_parent}/cases/{cleaned}"

  def _post_comment_from_slack(
      self,
      *,
      client: Any,
      case_name: str,
      slack_user_id: str,
      raw_body: str,
      fallback_channel_id: str,
      explicit_thread_ts: str = "",
      echo_to_thread: bool = True,
  ) -> None:
    author_label = self._resolve_slack_display_name(client, slack_user_id)
    formatted_body = f"[Slack: {author_label}]\n{raw_body}"
    comment = self._support.create_comment(case_name, formatted_body)
    self._monitor.record_outbound_comment(case_name=case_name, comment=comment)

    if echo_to_thread:
      tracked = self._store.get_case(case_name)
      target_channel = (
          tracked.channel_id if tracked else fallback_channel_id
      )
      target_thread = (
          tracked.thread_ts if tracked else explicit_thread_ts
      )
      if target_channel:
        kwargs: dict[str, Any] = {
            "channel": target_channel,
            "text": (
                f":speech_balloon: *Comment sent to Google Support* by"
                f" <@{slack_user_id}>:\n{raw_body}"
            ),
        }
        if target_thread:
          kwargs["thread_ts"] = target_thread
        client.chat_postMessage(**kwargs)

  def _notify_case_thread(
      self,
      *,
      client: Any,
      case: SupportCase,
      fallback_channel_id: str,
      text: str,
      explicit_thread_ts: str = "",
      reply_broadcast: bool = False,
  ) -> None:
    tracked = self._store.get_case(case.name)
    target_channel = tracked.channel_id if tracked else fallback_channel_id
    target_thread = tracked.thread_ts if tracked else explicit_thread_ts
    if not target_channel:
      return
    kwargs: dict[str, Any] = {"channel": target_channel, "text": text}
    if target_thread:
      kwargs["thread_ts"] = target_thread
      if reply_broadcast:
        kwargs["reply_broadcast"] = True
    client.chat_postMessage(**kwargs)

  def _resolve_slack_display_name(self, client: Any, slack_user_id: str) -> str:
    if not slack_user_id:
      return "Slack User"
    try:
      info = client.users_info(user=slack_user_id)
      profile = (info.get("user") or {}).get("profile") or {}
      return (
          profile.get("display_name")
          or profile.get("real_name")
          or (info.get("user") or {}).get("name")
          or slack_user_id
      )
    except Exception:  # pylint: disable=broad-exception-caught
      return slack_user_id

  def _post_error_feedback(
      self, client: Any, channel_id: str, user_id: str, text: str
  ) -> None:
    try:
      if channel_id and user_id:
        client.chat_postEphemeral(channel=channel_id, user=user_id, text=text)
      elif user_id:
        client.chat_postMessage(channel=user_id, text=text)
    except Exception:  # pylint: disable=broad-exception-caught
      logger.exception("Failed sending error feedback to Slack user %s", user_id)
