"""State storage backends (Firestore + In-Memory) for tracked support cases."""

from __future__ import annotations

import abc
import copy
from datetime import datetime
import threading
from typing import Any

from bot.models import (
    CaseState,
    TrackedCase,
    format_rfc3339,
    parse_rfc3339,
)


def _doc_id_for_case_name(case_name: str) -> str:
  """Converts a resource name like 'projects/p/cases/123' to a Firestore ID."""
  return case_name.strip("/").replace("/", "__")


class StateStore(abc.ABC):
  """Persistent mapping between GCP support cases, Slack threads, and cursors."""

  @abc.abstractmethod
  def get_case(self, case_name: str) -> TrackedCase | None:
    """Returns a TrackedCase by canonical case_name, or None."""

  @abc.abstractmethod
  def find_case_by_id(self, case_id: str) -> TrackedCase | None:
    """Finds a TrackedCase by numeric case ID (e.g., '12345678')."""

  @abc.abstractmethod
  def find_case_by_thread(
      self, channel_id: str, thread_ts: str
  ) -> TrackedCase | None:
    """Finds a TrackedCase linked to a specific Slack thread."""

  @abc.abstractmethod
  def save_case(self, tracked: TrackedCase) -> None:
    """Creates or updates a TrackedCase."""

  @abc.abstractmethod
  def list_open_cases(self) -> list[TrackedCase]:
    """Returns all tracked cases whose state is not CLOSED."""

  @abc.abstractmethod
  def get_last_poll_time(self) -> datetime | None:
    """Returns the UTC timestamp of the last successful polling sweep."""

  @abc.abstractmethod
  def set_last_poll_time(self, timestamp: datetime) -> None:
    """Records the UTC timestamp of the latest successful polling sweep."""


class InMemoryStateStore(StateStore):
  """Thread-safe in-memory StateStore for local development and unit tests."""

  def __init__(self) -> None:
    self._lock = threading.RLock()
    self._cases: dict[str, TrackedCase] = {}
    self._last_poll_time: datetime | None = None

  def get_case(self, case_name: str) -> TrackedCase | None:
    with self._lock:
      item = self._cases.get(case_name)
      return copy.deepcopy(item) if item is not None else None

  def find_case_by_id(self, case_id: str) -> TrackedCase | None:
    cleaned = case_id.strip()
    with self._lock:
      for item in self._cases.values():
        if item.case_id == cleaned or item.case_name == cleaned:
          return copy.deepcopy(item)
    return None

  def find_case_by_thread(
      self, channel_id: str, thread_ts: str
  ) -> TrackedCase | None:
    with self._lock:
      for item in self._cases.values():
        if item.channel_id == channel_id and item.thread_ts == thread_ts:
          return copy.deepcopy(item)
    return None

  def save_case(self, tracked: TrackedCase) -> None:
    with self._lock:
      self._cases[tracked.case_name] = copy.deepcopy(tracked)

  def list_open_cases(self) -> list[TrackedCase]:
    with self._lock:
      return [
          copy.deepcopy(item)
          for item in self._cases.values()
          if item.state != CaseState.CLOSED.value
      ]

  def get_last_poll_time(self) -> datetime | None:
    with self._lock:
      return self._last_poll_time

  def set_last_poll_time(self, timestamp: datetime) -> None:
    with self._lock:
      self._last_poll_time = timestamp


class FirestoreStateStore(StateStore):
  """Cloud Firestore StateStore for stateless Cloud Run deployments."""

  def __init__(
      self,
      *,
      project: str = "",
      database: str = "(default)",
      collection_prefix: str = "gcp_support_bot",
      client: Any = None,
  ) -> None:
    if client is None:
      from google.cloud import firestore  # type: ignore[import-not-found]

      kwargs: dict[str, Any] = {"database": database}
      if project:
        kwargs["project"] = project
      client = firestore.Client(**kwargs)

    self._client = client
    self._cases_collection = f"{collection_prefix}_cases"
    self._meta_collection = f"{collection_prefix}_meta"

  def _cases_ref(self) -> Any:
    return self._client.collection(self._cases_collection)

  def _meta_doc(self) -> Any:
    return self._client.collection(self._meta_collection).document("monitor")

  def _where(self, query: Any, field: str, op: str, value: Any) -> Any:
    try:
      from google.cloud.firestore_v1.base_query import FieldFilter  # type: ignore[import-not-found]

      return query.where(filter=FieldFilter(field, op, value))
    except ImportError:
      return query.where(field, op, value)

  def get_case(self, case_name: str) -> TrackedCase | None:
    snap = self._cases_ref().document(_doc_id_for_case_name(case_name)).get()
    if not snap.exists:
      return None
    data = snap.to_dict()
    return TrackedCase.from_dict(data) if data else None

  def find_case_by_id(self, case_id: str) -> TrackedCase | None:
    cleaned = case_id.strip()
    if "/cases/" in cleaned:
      return self.get_case(cleaned)
    query = self._where(self._cases_ref(), "case_id", "==", cleaned).limit(1)
    for snap in query.stream():
      data = snap.to_dict()
      if data:
        return TrackedCase.from_dict(data)
    return None

  def find_case_by_thread(
      self, channel_id: str, thread_ts: str
  ) -> TrackedCase | None:
    query = self._where(self._cases_ref(), "channel_id", "==", channel_id)
    query = self._where(query, "thread_ts", "==", thread_ts).limit(1)
    for snap in query.stream():
      data = snap.to_dict()
      if data:
        return TrackedCase.from_dict(data)
    return None

  def save_case(self, tracked: TrackedCase) -> None:
    doc_ref = self._cases_ref().document(
        _doc_id_for_case_name(tracked.case_name)
    )
    doc_ref.set(tracked.to_dict())

  def list_open_cases(self) -> list[TrackedCase]:
    query = self._where(
        self._cases_ref(), "state", "!=", CaseState.CLOSED.value
    )
    results: list[TrackedCase] = []
    for snap in query.stream():
      data = snap.to_dict()
      if data:
        results.append(TrackedCase.from_dict(data))
    return results

  def get_last_poll_time(self) -> datetime | None:
    snap = self._meta_doc().get()
    if not snap.exists:
      return None
    data = snap.to_dict() or {}
    return parse_rfc3339(data.get("last_poll_time"))

  def set_last_poll_time(self, timestamp: datetime) -> None:
    self._meta_doc().set(
        {"last_poll_time": format_rfc3339(timestamp)}, merge=True
    )
