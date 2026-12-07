"""Slack Block Kit builders for modals, case cards, updates, and SLA alerts."""

from __future__ import annotations

import json
from typing import Any, Callable, Sequence

from bot.models import (
    CaseAttachment,
    CaseClassification,
    CaseComment,
    CasePriority,
    CaseState,
    EscalationReason,
    SupportCase,
    TrackedCase,
    build_console_url,
)

# Modal callback IDs
MODAL_OPEN_CASE = "gcp_support_open_case_modal"
MODAL_ESCALATE_CASE = "gcp_support_escalate_case_modal"
MODAL_ADD_COMMENT = "gcp_support_add_comment_modal"

# Action IDs
ACTION_CLASSIFICATION_SELECT = "gcp_support_classification_select"
ACTION_OPEN_ESCALATE_MODAL = "gcp_support_open_escalate_modal"
ACTION_OPEN_COMMENT_MODAL = "gcp_support_open_comment_modal"
ACTION_REFRESH_CASE = "gcp_support_refresh_case"
ACTION_CLOSE_CASE = "gcp_support_close_case"
ACTION_SNOOZE_SLA = "gcp_support_snooze_sla"

# Block & input element IDs
BLOCK_PARENT = "parent_block"
INPUT_PARENT = "parent_input"
BLOCK_SUMMARY = "summary_block"
INPUT_SUMMARY = "summary_input"
BLOCK_PRIORITY = "priority_block"
INPUT_PRIORITY = "priority_input"
BLOCK_CLASSIFICATION = "classification_block"
BLOCK_DESCRIPTION = "description_block"
INPUT_DESCRIPTION = "description_input"
BLOCK_SUBSCRIBERS = "subscribers_block"
INPUT_SUBSCRIBERS = "subscribers_input"
BLOCK_TEST_CASE = "test_case_block"
INPUT_TEST_CASE = "test_case_input"

BLOCK_ESCALATION_CASE = "escalation_case_block"
INPUT_ESCALATION_CASE = "escalation_case_input"
BLOCK_ESCALATION_REASON = "escalation_reason_block"
INPUT_ESCALATION_REASON = "escalation_reason_input"
BLOCK_ESCALATION_JUSTIFICATION = "escalation_justification_block"
INPUT_ESCALATION_JUSTIFICATION = "escalation_justification_input"

BLOCK_COMMENT_BODY = "comment_body_block"
INPUT_COMMENT_BODY = "comment_body_input"

# Slack Block Kit limits
MAX_OPTION_TEXT_LEN = 75
MAX_OPTION_VALUE_LEN = 150
MAX_HEADER_TEXT_LEN = 150
MAX_SECTION_MRKDWN_LEN = 2900
MAX_OPTIONS_COUNT = 100

_PRIORITY_EMOJI = {
    CasePriority.P0: ":rotating_light:",
    CasePriority.P1: ":red_circle:",
    CasePriority.P2: ":large_orange_circle:",
    CasePriority.P3: ":large_yellow_circle:",
    CasePriority.P4: ":large_blue_circle:",
    CasePriority.PRIORITY_UNSPECIFIED: ":white_circle:",
}

_PRIORITY_OPTIONS = (
    ("P1", "P1 — Critical impact (production service unusable)"),
    ("P2", "P2 — High impact (service severely impaired)"),
    ("P3", "P3 — Medium impact (service moderately impaired)"),
    ("P4", "P4 — Low impact (general question or minor issue)"),
)


def truncate_text(text: str, limit: int) -> str:
  """Truncates text to at most `limit` characters with an ellipsis."""
  if len(text) <= limit:
    return text
  if limit <= 3:
    return text[:limit]
  return text[: limit - 3].rstrip() + "..."


def truncate_classification_label(
    display_name: str, limit: int = MAX_OPTION_TEXT_LEN
) -> str:
  """Shortens hierarchical classification labels while keeping the leaf topic.

  For example: 'Technical Issue > Compute > Google Kubernetes Engine > Nodes'
  prefers preserving the most specific trailing segments if over 75 chars.
  """
  cleaned = display_name.strip()
  if len(cleaned) <= limit:
    return cleaned
  segments = [seg.strip() for seg in cleaned.split(">") if seg.strip()]
  if len(segments) >= 2:
    prefix = "... > "
    kept: list[str] = []
    for seg in reversed(segments):
      candidate = prefix + " > ".join([seg, *kept])
      if len(candidate) <= limit:
        kept.insert(0, seg)
      else:
        break
    if kept:
      return prefix + " > ".join(kept)
  return truncate_text(cleaned, limit)


def build_classification_options(
    classifications: Sequence[CaseClassification],
    value_encoder: Callable[[str], str],
) -> list[dict[str, Any]]:
  """Builds Slack external_select option objects within Slack Block Kit limits."""
  options: list[dict[str, Any]] = []
  for item in classifications[:MAX_OPTIONS_COUNT]:
    if not item.id:
      continue
    label = truncate_classification_label(
        item.display_name or item.id, MAX_OPTION_TEXT_LEN
    )
    encoded_value = value_encoder(item.id)
    if len(encoded_value) > MAX_OPTION_VALUE_LEN:
      continue
    options.append({
        "text": {"type": "plain_text", "text": label},
        "value": encoded_value,
    })
  return options


def format_duration_minutes(total_minutes: int) -> str:
  """Formats minutes into a concise human-readable duration."""
  if total_minutes < 60:
    return f"{total_minutes}m"
  hours, minutes = divmod(total_minutes, 60)
  if hours < 24:
    return f"{hours}h {minutes}m" if minutes else f"{hours}h"
  days, rem_hours = divmod(hours, 24)
  return f"{days}d {rem_hours}h" if rem_hours else f"{days}d"


def format_bytes(size_bytes: int) -> str:
  """Formats byte counts into a compact string."""
  if size_bytes < 1024:
    return f"{size_bytes} B"
  if size_bytes < 1024 * 1024:
    return f"{size_bytes / 1024:.1f} KB"
  return f"{size_bytes / (1024 * 1024):.1f} MB"


def build_open_case_modal(
    *,
    channel_id: str,
    default_parent: str,
    default_project: str = "",
    allow_test_cases: bool = False,
) -> dict[str, Any]:
  """Builds the Slack modal view for opening a new GCP Support Case."""
  initial_parent = (
      f"projects/{default_project}"
      if default_project and not default_project.startswith(("projects/", "organizations/"))
      else (default_project or default_parent)
  )

  priority_options = [
      {
          "text": {"type": "plain_text", "text": truncate_text(label, 75)},
          "value": code,
      }
      for code, label in _PRIORITY_OPTIONS
  ]

  blocks: list[dict[str, Any]] = [
      {
          "type": "input",
          "block_id": BLOCK_PARENT,
          "label": {
              "type": "plain_text",
              "text": "GCP Project or Organization",
          },
          "hint": {
              "type": "plain_text",
              "text": (
                  "Use 'projects/<project-id>', 'organizations/<org-id>', or a"
                  " bare project ID."
              ),
          },
          "element": {
              "type": "plain_text_input",
              "action_id": INPUT_PARENT,
              "initial_value": initial_parent,
              "placeholder": {
                  "type": "plain_text",
                  "text": "projects/my-prod-project",
              },
          },
      },
      {
          "type": "input",
          "block_id": BLOCK_SUMMARY,
          "label": {"type": "plain_text", "text": "Case Summary"},
          "element": {
              "type": "plain_text_input",
              "action_id": INPUT_SUMMARY,
              "max_length": 250,
              "placeholder": {
                  "type": "plain_text",
                  "text": "Short summary of the issue",
              },
          },
      },
      {
          "type": "input",
          "block_id": BLOCK_PRIORITY,
          "label": {"type": "plain_text", "text": "Priority"},
          "element": {
              "type": "static_select",
              "action_id": INPUT_PRIORITY,
              "initial_option": priority_options[2],  # Default P3
              "options": priority_options,
          },
      },
      {
          "type": "input",
          "block_id": BLOCK_CLASSIFICATION,
          "label": {"type": "plain_text", "text": "Issue Classification"},
          "hint": {
              "type": "plain_text",
              "text": (
                  "Start typing a GCP product (e.g., GKE, Compute Engine,"
                  " BigQuery, Cloud SQL)."
              ),
          },
          "element": {
              "type": "external_select",
              "action_id": ACTION_CLASSIFICATION_SELECT,
              "min_query_length": 2,
              "placeholder": {
                  "type": "plain_text",
                  "text": "Search GCP product / issue classification...",
              },
          },
      },
      {
          "type": "input",
          "block_id": BLOCK_DESCRIPTION,
          "label": {"type": "plain_text", "text": "Detailed Description"},
          "element": {
              "type": "plain_text_input",
              "action_id": INPUT_DESCRIPTION,
              "multiline": True,
              "placeholder": {
                  "type": "plain_text",
                  "text": (
                      "Include affected resource IDs, timestamps (UTC), error"
                      " messages, and reproduction steps."
                  ),
              },
          },
      },
      {
          "type": "input",
          "block_id": BLOCK_SUBSCRIBERS,
          "optional": True,
          "label": {
              "type": "plain_text",
              "text": "Additional CC Emails (optional)",
          },
          "element": {
              "type": "plain_text_input",
              "action_id": INPUT_SUBSCRIBERS,
              "placeholder": {
                  "type": "plain_text",
                  "text": "sre-team@example.com, lead@example.com",
              },
          },
      },
  ]

  if allow_test_cases:
    blocks.append({
        "type": "input",
        "block_id": BLOCK_TEST_CASE,
        "optional": True,
        "label": {"type": "plain_text", "text": "Testing Mode"},
        "element": {
            "type": "checkboxes",
            "action_id": INPUT_TEST_CASE,
            "options": [
                {
                    "text": {
                        "type": "plain_text",
                        "text": "Mark as Test Case (do not route to Google Support)",
                    },
                    "value": "test_case",
                }
            ],
        },
    })

  return {
      "type": "modal",
      "callback_id": MODAL_OPEN_CASE,
      "title": {"type": "plain_text", "text": "Open GCP Support Case"},
      "submit": {"type": "plain_text", "text": "Open Case"},
      "close": {"type": "plain_text", "text": "Cancel"},
      "private_metadata": json.dumps({"channel_id": channel_id}),
      "blocks": blocks,
  }


def build_escalate_case_modal(
    *,
    case_name: str = "",
    case_id: str = "",
    channel_id: str = "",
    thread_ts: str = "",
    default_reason: str = EscalationReason.RESOLUTION_TIME.value,
    default_justification: str = "",
) -> dict[str, Any]:
  """Builds the Slack modal view for escalating an existing GCP Support Case."""
  reason_options = [
      {
          "text": {"type": "plain_text", "text": truncate_text(r.label, 75)},
          "value": r.value,
      }
      for r in EscalationReason
  ]
  initial_option = next(
      (opt for opt in reason_options if opt["value"] == default_reason),
      reason_options[0],
  )

  blocks: list[dict[str, Any]] = []
  if case_name:
    blocks.append({
        "type": "section",
        "text": {
            "type": "mrkdwn",
            "text": (
                f"*Target Case:* `{case_id or case_name}`\n"
                f"<{build_console_url(case_name)}|Open in Cloud Console>"
            ),
        },
    })
  else:
    blocks.append({
        "type": "input",
        "block_id": BLOCK_ESCALATION_CASE,
        "label": {"type": "plain_text", "text": "Case ID or Resource Name"},
        "element": {
            "type": "plain_text_input",
            "action_id": INPUT_ESCALATION_CASE,
            "placeholder": {
                "type": "plain_text",
                "text": "43595344 or projects/my-proj/cases/43595344",
            },
        },
    })

  justification_element: dict[str, Any] = {
      "type": "plain_text_input",
      "action_id": INPUT_ESCALATION_JUSTIFICATION,
      "multiline": True,
      "placeholder": {
          "type": "plain_text",
          "text": (
              "Explain the business/production impact and why immediate"
              " escalation is required."
          ),
      },
  }
  if default_justification:
    justification_element["initial_value"] = default_justification

  blocks.extend([
      {
          "type": "input",
          "block_id": BLOCK_ESCALATION_REASON,
          "label": {"type": "plain_text", "text": "Escalation Reason"},
          "element": {
              "type": "static_select",
              "action_id": INPUT_ESCALATION_REASON,
              "initial_option": initial_option,
              "options": reason_options,
          },
      },
      {
          "type": "input",
          "block_id": BLOCK_ESCALATION_JUSTIFICATION,
          "label": {"type": "plain_text", "text": "Escalation Justification"},
          "element": justification_element,
      },
  ])

  return {
      "type": "modal",
      "callback_id": MODAL_ESCALATE_CASE,
      "title": {"type": "plain_text", "text": "Escalate Support Case"},
      "submit": {"type": "plain_text", "text": "Escalate Now"},
      "close": {"type": "plain_text", "text": "Cancel"},
      "private_metadata": json.dumps({
          "case_name": case_name,
          "channel_id": channel_id,
          "thread_ts": thread_ts,
      }),
      "blocks": blocks,
  }


def build_add_comment_modal(
    *,
    case_name: str,
    case_id: str = "",
    channel_id: str = "",
    thread_ts: str = "",
) -> dict[str, Any]:
  """Builds the Slack modal view for adding a comment to a support case."""
  return {
      "type": "modal",
      "callback_id": MODAL_ADD_COMMENT,
      "title": {"type": "plain_text", "text": "Add Case Comment"},
      "submit": {"type": "plain_text", "text": "Post Comment"},
      "close": {"type": "plain_text", "text": "Cancel"},
      "private_metadata": json.dumps({
          "case_name": case_name,
          "channel_id": channel_id,
          "thread_ts": thread_ts,
      }),
      "blocks": [
          {
              "type": "section",
              "text": {
                  "type": "mrkdwn",
                  "text": (
                      f"*Case:* `{case_id or case_name}` "
                      f"(<{build_console_url(case_name)}|Console>)"
                  ),
              },
          },
          {
              "type": "input",
              "block_id": BLOCK_COMMENT_BODY,
              "label": {"type": "plain_text", "text": "Comment for Google Support"},
              "element": {
                  "type": "plain_text_input",
                  "action_id": INPUT_COMMENT_BODY,
                  "multiline": True,
                  "placeholder": {
                      "type": "plain_text",
                      "text": "Provide logs, updates, or answers for Google Support...",
                  },
              },
          },
      ],
  }


def build_case_card_blocks(
    case: SupportCase,
    *,
    opened_by_slack_user: str = "",
) -> tuple[str, list[dict[str, Any]]]:
  """Builds the top-level Slack message card for a tracked support case."""
  priority_emoji = _PRIORITY_EMOJI.get(case.priority, ":white_circle:")
  badges: list[str] = []
  if case.escalated:
    badges.append("ESCALATED")
  if case.test_case:
    badges.append("TEST CASE")
  badge_suffix = f" [{' | '.join(badges)}]" if badges else ""

  header_text = truncate_text(
      f"GCP Case #{case.case_id}: {case.display_name}{badge_suffix}",
      MAX_HEADER_TEXT_LEN,
  )
  fallback_text = (
      f"GCP Support Case #{case.case_id} ({case.priority.value} /"
      f" {case.state.label}): {case.display_name}"
  )

  fields = [
      {
          "type": "mrkdwn",
          "text": f"*Priority:*\n{priority_emoji} `{case.priority.value}`",
      },
      {
          "type": "mrkdwn",
          "text": f"*State:*\n`{case.state.label}`",
      },
      {
          "type": "mrkdwn",
          "text": f"*Parent:*\n`{case.parent}`",
      },
      {
          "type": "mrkdwn",
          "text": (
              "*Escalated:*\n"
              + (":rotating_light: Yes" if case.escalated else "No")
          ),
      },
  ]

  blocks: list[dict[str, Any]] = [
      {
          "type": "header",
          "text": {"type": "plain_text", "text": header_text},
      },
      {"type": "section", "fields": fields},
  ]

  if case.classification.display_name:
    blocks.append({
        "type": "context",
        "elements": [
            {
                "type": "mrkdwn",
                "text": (
                    f"*Classification:* {case.classification.display_name}"
                ),
            }
        ],
    })

  if case.description:
    blocks.append({
        "type": "section",
        "text": {
            "type": "mrkdwn",
            "text": truncate_text(
                f"*Description:*\n{case.description}", MAX_SECTION_MRKDWN_LEN
            ),
        },
    })

  meta_parts = [f"<{case.console_url}|View in Cloud Console>"]
  if opened_by_slack_user:
    meta_parts.append(f"Opened by <@{opened_by_slack_user}>")
  elif case.creator.friendly_name:
    meta_parts.append(f"Creator: {case.creator.friendly_name}")
  meta_parts.append(
      "Mention me in this thread to send a comment to Google Support."
  )
  blocks.append({
      "type": "context",
      "elements": [{"type": "mrkdwn", "text": " | ".join(meta_parts)}],
  })

  if case.state.is_open:
    action_elements: list[dict[str, Any]] = [
        {
            "type": "button",
            "text": {"type": "plain_text", "text": "Add Comment"},
            "action_id": ACTION_OPEN_COMMENT_MODAL,
            "value": json.dumps({"case_name": case.name}),
        },
        {
            "type": "button",
            "text": {"type": "plain_text", "text": "Refresh"},
            "action_id": ACTION_REFRESH_CASE,
            "value": json.dumps({"case_name": case.name}),
        },
    ]
    if not case.escalated:
      action_elements.append({
          "type": "button",
          "text": {"type": "plain_text", "text": "Escalate Case"},
          "style": "danger",
          "action_id": ACTION_OPEN_ESCALATE_MODAL,
          "value": json.dumps({"case_name": case.name}),
      })
    action_elements.append({
        "type": "button",
        "text": {"type": "plain_text", "text": "Close Case"},
        "action_id": ACTION_CLOSE_CASE,
        "value": json.dumps({"case_name": case.name}),
        "confirm": {
            "title": {"type": "plain_text", "text": "Close GCP Support Case?"},
            "text": {
                "type": "mrkdwn",
                "text": (
                    f"Are you sure you want to close case *#{case.case_id}*?"
                ),
            },
            "confirm": {"type": "plain_text", "text": "Close Case"},
            "deny": {"type": "plain_text", "text": "Cancel"},
        },
    })
    blocks.append({"type": "actions", "elements": action_elements})

  return fallback_text, blocks


def build_case_update_blocks(
    case: SupportCase, changes: Sequence[str]
) -> tuple[str, list[dict[str, Any]]]:
  """Builds a Slack thread reply summarizing case metadata/status changes."""
  bullet_lines = "\n".join(f"• {item}" for item in changes)
  fallback = f"Case #{case.case_id} updated: {'; '.join(changes)}"
  blocks: list[dict[str, Any]] = [
      {
          "type": "section",
          "text": {
              "type": "mrkdwn",
              "text": (
                  f":bell: *Case #{case.case_id} Updated*\n{bullet_lines}\n"
                  f"<{case.console_url}|View in Cloud Console>"
              ),
          },
      }
  ]
  if case.state == CaseState.ACTION_REQUIRED:
    blocks.append({
        "type": "context",
        "elements": [
            {
                "type": "mrkdwn",
                "text": (
                    ":point_right: *Google Support is waiting for your"
                    " response.* Click *Add Comment* or mention me in this"
                    " thread."
                ),
            }
        ],
    })
  return fallback, blocks


def build_comment_blocks(
    case: SupportCase, comment: CaseComment
) -> tuple[str, list[dict[str, Any]]]:
  """Builds a Slack thread reply for a new case comment."""
  if comment.creator.google_support:
    author_badge = f":shield: *Google Cloud Support* ({comment.creator.friendly_name})"
  else:
    author_badge = f":bust_in_silhouette: *{comment.creator.friendly_name}*"

  body = truncate_text(comment.body.strip(), MAX_SECTION_MRKDWN_LEN - 200)
  fallback = f"New comment on Case #{case.case_id} from {comment.creator.friendly_name}"
  blocks: list[dict[str, Any]] = [
      {
          "type": "section",
          "text": {
              "type": "mrkdwn",
              "text": f"{author_badge}\n\n{body}",
          },
      },
      {
          "type": "context",
          "elements": [
              {
                  "type": "mrkdwn",
                  "text": (
                      f"Case #{case.case_id} | {comment.create_time or 'just now'} |"
                      f" <{case.console_url}|Open in Console>"
                  ),
              }
          ],
      },
  ]
  return fallback, blocks


def build_attachment_blocks(
    case: SupportCase, attachment: CaseAttachment
) -> tuple[str, list[dict[str, Any]]]:
  """Builds a Slack thread reply announcing a new case attachment."""
  size_str = format_bytes(attachment.size_bytes)
  filename = attachment.filename or attachment.name.split("/")[-1]
  fallback = f"New attachment on Case #{case.case_id}: {filename}"
  blocks: list[dict[str, Any]] = [
      {
          "type": "section",
          "text": {
              "type": "mrkdwn",
              "text": (
                  f":paperclip: *New Attachment Added* by"
                  f" {attachment.creator.friendly_name}\n"
                  f"`{filename}` ({size_str})\n"
                  f"<{case.console_url}|Download from Cloud Console>"
              ),
          },
      }
  ]
  return fallback, blocks


def build_sla_alert_blocks(
    *,
    tracked: TrackedCase,
    waited_minutes: int,
    target_minutes: int,
    snooze_hours: int,
) -> tuple[str, list[dict[str, Any]]]:
  """Builds an SLA staleness warning with one-click Escalate and Snooze buttons."""
  waited_str = format_duration_minutes(waited_minutes)
  target_str = format_duration_minutes(target_minutes)
  console_url = build_console_url(tracked.case_name)
  suggested_justification = (
      f"Case #{tracked.case_id} ({tracked.priority}) has been waiting on"
      f" Google Support for {waited_str} (exceeding our {target_str} SLA"
      " target). Requesting immediate escalation and engineering engagement."
  )

  fallback = (
      f"SLA Alert: GCP Case #{tracked.case_id} ({tracked.priority}) has been"
      f" waiting {waited_str} (target {target_str})."
  )

  escalate_payload = json.dumps({
      "case_name": tracked.case_name,
      "reason": EscalationReason.RESOLUTION_TIME.value,
      "justification": suggested_justification,
  })
  snooze_payload = json.dumps({
      "case_name": tracked.case_name,
      "hours": snooze_hours,
  })

  blocks: list[dict[str, Any]] = [
      {
          "type": "section",
          "text": {
              "type": "mrkdwn",
              "text": (
                  f":rotating_light: *SLA Staleness Alert — Case"
                  f" #{tracked.case_id} ({tracked.priority})*\n"
                  f"Waiting on Google Support for *{waited_str}* (target:"
                  f" *{target_str}*).\n"
                  f"*Current State:* `{CaseState.parse(tracked.state).label}`"
              ),
          },
      },
      {
          "type": "actions",
          "elements": [
              {
                  "type": "button",
                  "text": {"type": "plain_text", "text": "Escalate Case"},
                  "style": "danger",
                  "action_id": ACTION_OPEN_ESCALATE_MODAL,
                  "value": escalate_payload,
              },
              {
                  "type": "button",
                  "text": {
                      "type": "plain_text",
                      "text": f"Snooze ({snooze_hours}h)",
                  },
                  "action_id": ACTION_SNOOZE_SLA,
                  "value": snooze_payload,
              },
              {
                  "type": "button",
                  "text": {"type": "plain_text", "text": "Open in Console"},
                  "url": console_url,
              },
          ],
      },
  ]
  return fallback, blocks


def build_case_list_blocks(
    cases: Sequence[SupportCase], *, parent: str, filter_label: str = "OPEN"
) -> tuple[str, list[dict[str, Any]]]:
  """Builds a summary list of GCP support cases."""
  fallback = f"Found {len(cases)} {filter_label.lower()} GCP support case(s) under {parent}."
  if not cases:
    return fallback, [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": (
                    f"No `{filter_label}` support cases found under `{parent}`."
                ),
            },
        }
    ]

  lines: list[str] = []
  for case in cases[:20]:
    emoji = _PRIORITY_EMOJI.get(case.priority, ":white_circle:")
    esc = " :rotating_light:" if case.escalated else ""
    lines.append(
        f"{emoji} *<{case.console_url}|#{case.case_id}>* [{case.priority.value}]"
        f" `{case.state.label}`{esc} — {truncate_text(case.display_name, 90)}"
    )

  footer = (
      f"Showing first 20 of {len(cases)} cases under `{parent}`."
      if len(cases) > 20
      else f"Showing {len(cases)} case(s) under `{parent}`."
  )
  blocks: list[dict[str, Any]] = [
      {
          "type": "header",
          "text": {
              "type": "plain_text",
              "text": truncate_text(
                  f"GCP Support Cases ({filter_label})", MAX_HEADER_TEXT_LEN
              ),
          },
      },
      {
          "type": "section",
          "text": {
              "type": "mrkdwn",
              "text": truncate_text("\n".join(lines), MAX_SECTION_MRKDWN_LEN),
          },
      },
      {
          "type": "context",
          "elements": [{"type": "mrkdwn", "text": footer}],
      },
  ]
  return fallback, blocks


def build_help_blocks(command_name: str) -> tuple[str, list[dict[str, Any]]]:
  """Builds the Slack usage help card."""
  fallback = f"GCP Cloud Support Bot commands ({command_name})"
  help_text = (
      f"*{command_name} Commands*\n"
      f"• `{command_name} open` — Open a new GCP support case (interactive modal)\n"
      f"• `{command_name} escalate [case_id]` — Escalate an active support case\n"
      f"• `{command_name} status <case_id>` — Fetch live case status and actions\n"
      f"• `{command_name} list [open|closed|all]` — List support cases under the configured scope\n"
      f"• `{command_name} comment <case_id> [message]` — Add a comment to a case (or open modal)\n"
      f"• `{command_name} priority <case_id> <P1|P2|P3|P4>` — Update case priority\n"
      f"• `{command_name} close <case_id>` — Close a support case\n"
      f"• `{command_name} sync` — Trigger an immediate poll for case updates and SLA checks\n"
      f"• `@bot <message>` inside a tracked case thread — Post a comment directly to Google Support"
  )
  return fallback, [
      {"type": "section", "text": {"type": "mrkdwn", "text": help_text}}
  ]
