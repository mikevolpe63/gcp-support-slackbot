"""Flask + Slack Bolt Cloud Run HTTP entrypoint."""

from __future__ import annotations

import logging
import os
from typing import Any

from bot.auth import AuthError, GcpOidcAuthenticator
from bot.config import BotConfig
from bot.monitor import CaseMonitor
from bot.slack_handlers import SupportSlackHandlers
from bot.state_store import FirestoreStateStore, InMemoryStateStore, StateStore
from bot.support_client import CloudSupportClient, SupportClientProtocol

logger = logging.getLogger(__name__)


def _build_state_store(config: BotConfig) -> StateStore:
  if config.state_backend == "memory":
    return InMemoryStateStore()
  return FirestoreStateStore(
      project=config.firestore_project,
      database=config.firestore_database,
      collection_prefix=config.firestore_collection_prefix,
  )


def create_flask_app(
    *,
    config: BotConfig | None = None,
    support_client: SupportClientProtocol | None = None,
    state_store: StateStore | None = None,
    bolt_app: Any = None,
    authenticator: GcpOidcAuthenticator | None = None,
) -> Any:
  """Constructs and wires the Flask + Slack Bolt application."""
  from flask import Flask, jsonify, request  # type: ignore[import-not-found]
  from slack_bolt import App as SlackBoltApp  # type: ignore[import-not-found]
  from slack_bolt.adapter.flask import SlackRequestHandler  # type: ignore[import-not-found]

  cfg = config or BotConfig.from_env()
  logging.basicConfig(
      level=getattr(logging, cfg.log_level, logging.INFO),
      format="%(asctime)s %(levelname)s %(name)s: %(message)s",
  )

  if bolt_app is None:
    cfg.validate_for_runtime()
    bolt_app = SlackBoltApp(
        token=cfg.slack_bot_token,
        signing_secret=cfg.slack_signing_secret,
        process_before_response=cfg.slack_process_before_response,
    )

  store = state_store or _build_state_store(cfg)
  support = support_client or CloudSupportClient(
      classification_cache_ttl_seconds=cfg.classification_cache_ttl_seconds
  )
  monitor = CaseMonitor(
      config=cfg,
      support_client=support,
      state_store=store,
      slack_client=bolt_app.client,
  )
  handlers = SupportSlackHandlers(
      config=cfg,
      support_client=support,
      state_store=store,
      monitor=monitor,
  )
  handlers.register(bolt_app)

  oidc_auth = authenticator or GcpOidcAuthenticator(cfg)
  slack_handler = SlackRequestHandler(bolt_app)
  flask_app = Flask(__name__)

  @flask_app.route("/healthz", methods=["GET"])
  def healthz() -> tuple[Any, int]:
    return jsonify({"status": "ok"}), 200

  @flask_app.route("/slack/events", methods=["POST"])
  def slack_events() -> Any:
    return slack_handler.handle(request)

  @flask_app.route("/pubsub/push", methods=["POST"])
  def pubsub_push() -> tuple[Any, int]:
    try:
      oidc_auth.verify_request(
          request.headers.get("Authorization"), expected_path="/pubsub/push"
      )
    except AuthError as exc:
      return jsonify({"error": str(exc)}), 401

    envelope = request.get_json(silent=True)
    if not envelope:
      return jsonify({"error": "Invalid or missing JSON envelope"}), 400

    try:
      result = monitor.handle_pubsub_envelope(envelope)
      if result.get("status") == "ignored":
        return jsonify(result), 200
      return "", 204
    except ValueError as exc:
      return jsonify({"error": str(exc)}), 400
    except Exception as exc:  # pylint: disable=broad-exception-caught
      logger.exception("Error handling Pub/Sub push message")
      return jsonify({"error": str(exc)}), 500

  @flask_app.route("/jobs/poll", methods=["POST"])
  def jobs_poll() -> tuple[Any, int]:
    try:
      oidc_auth.verify_request(
          request.headers.get("Authorization"), expected_path="/jobs/poll"
      )
    except AuthError as exc:
      return jsonify({"error": str(exc)}), 401

    try:
      summary = monitor.poll_for_updates()
      status_code = 200 if not summary.get("errors") else 207
      return jsonify(summary), status_code
    except Exception as exc:  # pylint: disable=broad-exception-caught
      logger.exception("Error during scheduled polling sweep")
      return jsonify({"error": str(exc)}), 500

  @flask_app.route("/jobs/sla-check", methods=["POST"])
  def jobs_sla_check() -> tuple[Any, int]:
    try:
      oidc_auth.verify_request(
          request.headers.get("Authorization"), expected_path="/jobs/sla-check"
      )
    except AuthError as exc:
      return jsonify({"error": str(exc)}), 401

    try:
      summary = monitor.check_sla_staleness()
      status_code = 200 if not summary.get("errors") else 207
      return jsonify(summary), status_code
    except Exception as exc:  # pylint: disable=broad-exception-caught
      logger.exception("Error during SLA staleness check")
      return jsonify({"error": str(exc)}), 500

  return flask_app


def get_wsgi_app() -> Any:
  """Gunicorn WSGI factory entrypoint (`gunicorn 'bot.app:get_wsgi_app()'`)."""
  return create_flask_app()


if __name__ == "__main__":
  cfg = BotConfig.from_env()
  wsgi_app = create_flask_app(config=cfg)
  wsgi_app.run(host="0.0.0.0", port=int(os.environ.get("PORT", cfg.port)))
