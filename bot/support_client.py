"""Thread-safe Google Cloud Support API v2 client with retry and caching."""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from typing import Any, Callable, Protocol, Sequence

from bot.models import (
    CaseAttachment,
    CaseClassification,
    CaseComment,
    CasePriority,
    EscalationReason,
    SupportCase,
)

logger = logging.getLogger(__name__)

DISCOVERY_URL_V2 = (
    "https://cloudsupport.googleapis.com/$discovery/rest?version=v2"
)
CLOUD_SUPPORT_SCOPES = ("https://www.googleapis.com/auth/cloud-platform",)
TRANSIENT_HTTP_STATUSES = frozenset({429, 500, 502, 503, 504})
SLACK_OPTION_VALUE_MAX_LEN = 150


class SupportApiError(Exception):
  """Structured error raised when a Cloud Support API v2 call fails."""

  def __init__(
      self,
      message: str,
      *,
      status_code: int | None = None,
      details: str = "",
  ) -> None:
    super().__init__(message)
    self.status_code = status_code
    self.details = details

  def to_slack_message(self) -> str:
    """Formats an actionable error message for Slack users."""
    if self.status_code == 403:
      return (
          f":no_entry: *Permission denied by Cloud Support API* ({self}).\n"
          "Verify the bot's service account has"
          " `roles/cloudsupport.techSupportEditor` and"
          " `roles/resourcemanager.organizationViewer` on the target"
          " project/organization."
      )
    if self.status_code == 404:
      return (
          f":mag: *Support resource not found* ({self}).\n"
          "Double-check the case ID and parent project/organization."
      )
    if self.status_code == 400:
      return (
          f":warning: *Invalid Cloud Support API request* ({self}).\n"
          "Check required fields, classification ID, or whether your support"
          " tier enables escalations."
      )
    return f":x: *Cloud Support API error*: {self}"


class SupportClientProtocol(Protocol):
  """Interface implemented by CloudSupportClient and test fakes."""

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
  ) -> SupportCase: ...

  def get_case(self, case_name: str) -> SupportCase: ...

  def search_cases(
      self,
      *,
      parent: str,
      query: str = "",
      max_results: int = 100,
  ) -> list[SupportCase]: ...

  def update_case_priority(
      self, case_name: str, priority: CasePriority | str
  ) -> SupportCase: ...

  def escalate_case(
      self,
      *,
      case_name: str,
      reason: EscalationReason | str,
      justification: str,
  ) -> SupportCase: ...

  def close_case(self, case_name: str) -> SupportCase: ...

  def list_comments(
      self, case_name: str, *, max_results: int = 200
  ) -> list[CaseComment]: ...

  def get_comment(self, comment_name: str) -> CaseComment: ...

  def create_comment(self, case_name: str, body: str) -> CaseComment: ...

  def get_attachment(self, attachment_name: str) -> CaseAttachment: ...

  def search_case_classifications(
      self, query: str = "", *, use_cache: bool = True
  ) -> list[CaseClassification]: ...

  def encode_classification_value(self, classification_id: str) -> str: ...

  def resolve_classification_value(self, value: str) -> str: ...


def _extract_http_error(exc: Exception) -> tuple[int | None, str]:
  """Extracts HTTP status code and detail text from googleapiclient HttpError."""
  resp = getattr(exc, "resp", None)
  status = getattr(resp, "status", None)
  if status is not None:
    try:
      status = int(status)
    except (TypeError, ValueError):
      status = None

  detail = ""
  content = getattr(exc, "content", None)
  if isinstance(content, (bytes, bytearray)):
    raw = content.decode("utf-8", errors="replace")
    try:
      parsed = json.loads(raw)
      detail = parsed.get("error", {}).get("message", raw)
    except json.JSONDecodeError:
      detail = raw
  elif content:
    detail = str(content)

  return status, detail or str(exc)


def _classification_hash_key(classification_id: str) -> str:
  digest = hashlib.sha256(classification_id.encode("utf-8")).hexdigest()[:24]
  return f"hash:{digest}"


def _build_default_service_factory() -> Callable[[], Any]:
  """Creates a thread-safe discovery service builder using ADC."""
  import google.auth  # type: ignore[import-not-found]
  import google_auth_httplib2  # type: ignore[import-not-found]
  import googleapiclient.discovery  # type: ignore[import-not-found]
  import httplib2  # type: ignore[import-not-found]

  credentials, _ = google.auth.default(scopes=list(CLOUD_SUPPORT_SCOPES))

  def _factory() -> Any:
    authed_http = google_auth_httplib2.AuthorizedHttp(
        credentials, http=httplib2.Http(timeout=30)
    )
    return googleapiclient.discovery.build(
        serviceName="cloudsupport",
        version="v2",
        discoveryServiceUrl=DISCOVERY_URL_V2,
        http=authed_http,
        cache_discovery=False,
    )

  return _factory


class CloudSupportClient:
  """Production Google Cloud Support API v2 client.

  Uses per-thread discovery clients so concurrent gunicorn/Flask workers never
  share an httplib2 connection, retries transient 429/5xx failures with
  exponential backoff, and caches case classifications in memory.
  """

  def __init__(
      self,
      *,
      service_factory: Callable[[], Any] | None = None,
      classification_cache_ttl_seconds: int = 21600,
      max_retries: int = 3,
      retry_base_seconds: float = 0.5,
      clock: Callable[[], float] = time.monotonic,
      sleeper: Callable[[float], None] = time.sleep,
  ) -> None:
    self._service_factory = service_factory
    self._thread_local = threading.local()
    self._init_lock = threading.Lock()
    self._cache_lock = threading.RLock()
    self._cache_ttl = classification_cache_ttl_seconds
    self._cached_classifications: list[CaseClassification] = []
    self._cache_loaded_at: float = 0.0
    self._hash_to_classification_id: dict[str, str] = {}
    self._max_retries = max_retries
    self._retry_base_seconds = retry_base_seconds
    self._clock = clock
    self._sleep = sleeper

  def _get_service(self) -> Any:
    svc = getattr(self._thread_local, "service", None)
    if svc is None:
      if self._service_factory is None:
        with self._init_lock:
          if self._service_factory is None:
            self._service_factory = _build_default_service_factory()
      svc = self._service_factory()
      self._thread_local.service = svc
    return svc

  def _execute(self, request_builder: Callable[[Any], Any], op_name: str) -> Any:
    """Executes a discovery request with retry on transient HTTP errors."""
    last_exc: Exception | None = None
    for attempt in range(self._max_retries + 1):
      try:
        request = request_builder(self._get_service())
        return request.execute()
      except Exception as exc:  # pylint: disable=broad-exception-caught
        status, detail = _extract_http_error(exc)
        last_exc = exc
        if (
            status in TRANSIENT_HTTP_STATUSES
            and attempt < self._max_retries
        ):
          delay = self._retry_base_seconds * (2**attempt)
          logger.warning(
              "Transient error %s during %s (attempt %d/%d); retrying in %.2fs",
              status,
              op_name,
              attempt + 1,
              self._max_retries + 1,
              delay,
          )
          self._sleep(delay)
          continue
        logger.error("Cloud Support API %s failed (status=%s): %s", op_name, status, detail)
        raise SupportApiError(
            f"{op_name}: {detail}", status_code=status, details=detail
        ) from exc

    raise SupportApiError(f"{op_name} failed: {last_exc}")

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
    """Opens a new GCP support case under a project or organization."""
    resolved_classification_id = self.resolve_classification_value(
        classification_id
    )
    priority_value = (
        priority.value if isinstance(priority, CasePriority) else priority.upper()
    )
    body: dict[str, Any] = {
        "displayName": display_name.strip(),
        "description": description.strip(),
        "priority": priority_value,
        "classification": {"id": resolved_classification_id},
        "testCase": bool(test_case),
    }
    if time_zone:
      body["timeZone"] = time_zone
    if language_code:
      body["languageCode"] = language_code
    cleaned_emails = [e.strip() for e in subscriber_emails if e.strip()]
    if cleaned_emails:
      body["subscriberEmailAddresses"] = cleaned_emails

    response = self._execute(
        lambda svc: svc.cases().create(parent=parent, body=body),
        "cases.create",
    )
    return SupportCase.from_api(response)

  def get_case(self, case_name: str) -> SupportCase:
    """Retrieves a support case by its full resource name."""
    response = self._execute(
        lambda svc: svc.cases().get(name=case_name),
        "cases.get",
    )
    return SupportCase.from_api(response)

  def search_cases(
      self,
      *,
      parent: str,
      query: str = "",
      max_results: int = 100,
  ) -> list[SupportCase]:
    """Searches cases under a parent resource (organization or project)."""
    cases: list[SupportCase] = []
    page_token: str | None = None

    while len(cases) < max_results:
      page_size = min(100, max_results - len(cases))
      params: dict[str, Any] = {
          "parent": parent,
          "pageSize": page_size,
      }
      if query:
        params["query"] = query
      if page_token:
        params["pageToken"] = page_token

      response = self._execute(
          lambda svc, p=params: svc.cases().search(**p),
          "cases.search",
      )
      for raw_case in response.get("cases") or []:
        cases.append(SupportCase.from_api(raw_case))
      page_token = response.get("nextPageToken")
      if not page_token:
        break

    return cases

  def list_cases(
      self,
      *,
      parent: str,
      filter_expr: str = "",
      max_results: int = 100,
  ) -> list[SupportCase]:
    """Lists cases directly parented by a project or organization."""
    cases: list[SupportCase] = []
    page_token: str | None = None

    while len(cases) < max_results:
      page_size = min(100, max_results - len(cases))
      params: dict[str, Any] = {
          "parent": parent,
          "pageSize": page_size,
      }
      if filter_expr:
        params["filter"] = filter_expr
      if page_token:
        params["pageToken"] = page_token

      response = self._execute(
          lambda svc, p=params: svc.cases().list(**p),
          "cases.list",
      )
      for raw_case in response.get("cases") or []:
        cases.append(SupportCase.from_api(raw_case))
      page_token = response.get("nextPageToken")
      if not page_token:
        break

    return cases

  def update_case_priority(
      self, case_name: str, priority: CasePriority | str
  ) -> SupportCase:
    """Updates only the priority field using an explicit FieldMask."""
    priority_value = (
        priority.value if isinstance(priority, CasePriority) else priority.upper()
    )
    response = self._execute(
        lambda svc: svc.cases().patch(
            name=case_name,
            updateMask="priority",
            body={"priority": priority_value},
        ),
        "cases.patch",
    )
    return SupportCase.from_api(response)

  def escalate_case(
      self,
      *,
      case_name: str,
      reason: EscalationReason | str,
      justification: str,
  ) -> SupportCase:
    """Escalates an active support case via CaseService.EscalateCase."""
    reason_value = (
        reason.value
        if isinstance(reason, EscalationReason)
        else EscalationReason.parse(reason).value
    )
    response = self._execute(
        lambda svc: svc.cases().escalate(
            name=case_name,
            body={
                "escalation": {
                    "reason": reason_value,
                    "justification": justification.strip(),
                }
            },
        ),
        "cases.escalate",
    )
    return SupportCase.from_api(response)

  def close_case(self, case_name: str) -> SupportCase:
    """Closes a support case."""
    response = self._execute(
        lambda svc: svc.cases().close(name=case_name),
        "cases.close",
    )
    return SupportCase.from_api(response)

  def list_comments(
      self, case_name: str, *, max_results: int = 200
  ) -> list[CaseComment]:
    """Lists comments for a case, returned oldest-first."""
    comments: list[CaseComment] = []
    page_token: str | None = None

    while len(comments) < max_results:
      page_size = min(100, max_results - len(comments))
      params: dict[str, Any] = {
          "parent": case_name,
          "pageSize": page_size,
      }
      if page_token:
        params["pageToken"] = page_token

      response = self._execute(
          lambda svc, p=params: svc.cases().comments().list(**p),
          "cases.comments.list",
      )
      for raw_comment in response.get("comments") or []:
        comments.append(CaseComment.from_api(raw_comment))
      page_token = response.get("nextPageToken")
      if not page_token:
        break

    comments.sort(key=lambda c: c.create_time)
    return comments

  def get_comment(self, comment_name: str) -> CaseComment:
    """Retrieves a single comment by full resource name."""
    response = self._execute(
        lambda svc: svc.cases().comments().get(name=comment_name),
        "cases.comments.get",
    )
    return CaseComment.from_api(response)

  def create_comment(self, case_name: str, body: str) -> CaseComment:
    """Adds a comment to a support case (max 12,800 characters)."""
    trimmed = body.strip()
    if len(trimmed) > 12800:
      trimmed = trimmed[:12797] + "..."
    response = self._execute(
        lambda svc: svc.cases().comments().create(
            parent=case_name,
            body={"body": trimmed},
        ),
        "cases.comments.create",
    )
    return CaseComment.from_api(response)

  def get_attachment(self, attachment_name: str) -> CaseAttachment:
    """Retrieves attachment metadata by full resource name."""
    response = self._execute(
        lambda svc: svc.cases().attachments().get(name=attachment_name),
        "cases.attachments.get",
    )
    return CaseAttachment.from_api(response)

  def _load_all_classifications(self) -> list[CaseClassification]:
    """Loads all valid classifications into the TTL cache."""
    now = self._clock()
    with self._cache_lock:
      if (
          self._cached_classifications
          and (now - self._cache_loaded_at) < self._cache_ttl
      ):
        return list(self._cached_classifications)

    fetched: list[CaseClassification] = []
    page_token: str | None = None
    while True:
      params: dict[str, Any] = {"pageSize": 100}
      if page_token:
        params["pageToken"] = page_token
      response = self._execute(
          lambda svc, p=params: svc.caseClassifications().search(**p),
          "caseClassifications.search",
      )
      for raw in response.get("caseClassifications") or []:
        item = CaseClassification.from_api(raw)
        if item.id:
          fetched.append(item)
      page_token = response.get("nextPageToken")
      if not page_token:
        break

    with self._cache_lock:
      self._cached_classifications = fetched
      self._cache_loaded_at = self._clock()
      for item in fetched:
        if len(item.id) > SLACK_OPTION_VALUE_MAX_LEN:
          self._hash_to_classification_id[
              _classification_hash_key(item.id)
          ] = item.id

    return list(fetched)

  def search_case_classifications(
      self, query: str = "", *, use_cache: bool = True
  ) -> list[CaseClassification]:
    """Searches valid GCP support case classifications.

    When use_cache=True (default), serves fast local substring matching against
    a TTL-cached full catalog so Slack's 3-second external_select deadline is
    comfortably met.
    """
    cleaned = query.strip().lower()
    if use_cache:
      catalog = self._load_all_classifications()
      if not cleaned:
        return catalog[:100]
      tokens = cleaned.split()
      matches = [
          c
          for c in catalog
          if all(token in c.display_name.lower() for token in tokens)
      ]
      return matches[:100]

    api_query = f'displayName:"*{query.strip()}*"' if query.strip() else ""
    params: dict[str, Any] = {"pageSize": 100}
    if api_query:
      params["query"] = api_query
    response = self._execute(
        lambda svc: svc.caseClassifications().search(**params),
        "caseClassifications.search",
    )
    results = [
        CaseClassification.from_api(raw)
        for raw in (response.get("caseClassifications") or [])
    ]
    with self._cache_lock:
      for item in results:
        if len(item.id) > SLACK_OPTION_VALUE_MAX_LEN:
          self._hash_to_classification_id[
              _classification_hash_key(item.id)
          ] = item.id
    return results

  def encode_classification_value(self, classification_id: str) -> str:
    """Encodes a classification ID safely within Slack's 150-char value limit."""
    if len(classification_id) <= SLACK_OPTION_VALUE_MAX_LEN:
      return classification_id
    key = _classification_hash_key(classification_id)
    with self._cache_lock:
      self._hash_to_classification_id[key] = classification_id
    return key

  def resolve_classification_value(self, value: str) -> str:
    """Resolves a Slack option value back to the full GCP classification ID."""
    if not value.startswith("hash:"):
      return value
    with self._cache_lock:
      resolved = self._hash_to_classification_id.get(value)
    if resolved:
      return resolved
    # Reload full catalog in case another Cloud Run replica encoded the hash.
    self._load_all_classifications()
    with self._cache_lock:
      resolved = self._hash_to_classification_id.get(value)
    if not resolved:
      raise SupportApiError(
          f"Unable to resolve classification token {value!r}; please re-select"
          " the classification in the modal.",
          status_code=400,
      )
    return resolved

  def create_event_subscription(
      self, *, organization_parent: str, pubsub_topic: str
  ) -> dict[str, Any]:
    """Creates a Cloud Support v2 Pub/Sub SupportEventSubscription."""
    return self._execute(
        lambda svc: svc.supportEventSubscriptions().create(
            parent=organization_parent,
            body={"pubSubTopic": pubsub_topic},
        ),
        "supportEventSubscriptions.create",
    )

  def list_event_subscriptions(
      self, *, organization_parent: str
  ) -> list[dict[str, Any]]:
    """Lists Cloud Support v2 Pub/Sub SupportEventSubscriptions."""
    response = self._execute(
        lambda svc: svc.supportEventSubscriptions().list(
            parent=organization_parent
        ),
        "supportEventSubscriptions.list",
    )
    return list(response.get("supportEventSubscriptions") or [])
