"""Deterministic, stdlib-only screening task/history state.

This module is an inert contract reducer. It creates no IDs, authenticates no
actor, persists nothing, and performs no network, database, model, or device
work. Callers supply trusted context, time, resource limits, and stable IDs.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum
import hashlib
import json
import math
import re
from types import MappingProxyType


MAX_U64 = (1 << 64) - 1
MAX_TEXT = 256
MAX_FILTERS = 32


class TaskState(str, Enum):
    CREATED = "created"
    QUEUED = "queued"
    RUNNING = "running"
    BLOCKED = "blocked"
    PARTIAL = "partial"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCEL_REQUESTED = "cancel_requested"
    CANCELLED = "cancelled"


class StopState(str, Enum):
    NONE = "none"
    PENDING = "pending"
    UNCONFIRMED = "unconfirmed"
    CONFIRMED = "confirmed"


class InputState(str, Enum):
    VALIDATED = "validated"
    REJECTED = "rejected"
    UNKNOWN = "unknown"


class ModelState(str, Enum):
    BOUND = "bound"
    UNKNOWN = "unknown"
    BLOCKED = "blocked"


class Evaluation(str, Enum):
    HIT = "hit"
    NO_HIT = "no_hit"
    ERROR = "error"
    NOT_EVALUATED = "not_evaluated"
    UNKNOWN = "unknown"


class Availability(str, Enum):
    AVAILABLE = "available"
    MISSING = "missing"
    ERROR = "error"
    UNKNOWN = "unknown"


class ReceiptState(str, Enum):
    PENDING = "pending"
    UNKNOWN = "unknown"
    COMMITTED = "committed"
    FAILED = "failed"


class DeliveryState(str, Enum):
    PENDING = "pending"
    UNKNOWN = "unknown"
    CONFIRMED = "confirmed"


class HistoryState(str, Enum):
    UNKNOWN = "unknown"
    STALE = "stale"
    FORBIDDEN = "forbidden"
    EMPTY = "empty"
    PARTIAL = "partial"
    COMPLETE = "complete"


class EventState(str, Enum):
    ACCEPTED = "accepted"
    DUPLICATE = "duplicate"
    RESET_REQUIRED = "reset-required"
    FORBIDDEN = "forbidden"
    STALE = "stale"
    OVERFLOW = "overflow"


_EVENT_TYPES = frozenset({
    "task.created", "task.queued", "task.running", "task.blocked",
    "task.partial", "task.succeeded", "task.failed", "task.cancel_requested",
    "task.cancelled", "task.stop_unconfirmed", "task.result_committed",
    "task.capture_committed", "task.dispatch_pending", "task.dispatch_resolved",
})


@dataclass(frozen=True, slots=True)
class ActorContext:
    """Trusted caller-supplied session context; construction is not auth."""

    actor_id: str
    display_name: str
    auth_epoch: int
    permission_revision: int
    scope_id: str
    generation: int

    def __post_init__(self) -> None:
        _text(self.actor_id, "actor_id")
        _text(self.display_name, "display_name")
        _text(self.scope_id, "scope_id")
        for name in ("auth_epoch", "permission_revision", "generation"):
            _u64(getattr(self, name), name)

    def identity(self) -> tuple[str, int, int, str, int]:
        return (self.actor_id, self.auth_epoch, self.permission_revision, self.scope_id, self.generation)


@dataclass(frozen=True, slots=True)
class ModelBinding:
    state: ModelState
    requested_tier: str | None = None
    release_id: str | None = None
    weight_sha256: str | None = None
    architecture: str | None = None
    model_version: str | None = None
    class_map_digest: str | None = None
    policy_version: str | None = None
    reason: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.state, ModelState):
            raise ValueError("model state must be ModelState")
        for name in ("requested_tier", "release_id", "architecture", "model_version",
                     "class_map_digest", "policy_version", "reason"):
            value = getattr(self, name)
            if value is not None:
                _text(value, name)
        if self.weight_sha256 is not None:
            _digest(self.weight_sha256, "weight_sha256")
        if self.class_map_digest is not None:
            _digest(self.class_map_digest, "class_map_digest")
        if self.state is ModelState.BOUND:
            required = (self.release_id, self.weight_sha256, self.architecture, self.model_version,
                        self.class_map_digest, self.policy_version)
            if any(value is None for value in required):
                raise ValueError("bound model requires a complete immutable release snapshot")
        elif self.release_id is not None or self.weight_sha256 is not None:
            raise ValueError("unknown/blocked model cannot claim an actual release")


@dataclass(frozen=True, slots=True)
class TaskInput:
    input_id: str
    index: int
    display_name: str
    byte_size: int | None
    content_sha256: str | None
    state: InputState
    reason: str | None = None

    def __post_init__(self) -> None:
        _text(self.input_id, "input_id")
        _text(self.display_name, "display_name")
        _u64(self.index, "index")
        if self.byte_size is not None:
            _u64(self.byte_size, "byte_size")
        if self.content_sha256 is not None and re.fullmatch(r"[0-9a-f]{64}", self.content_sha256) is None:
            raise ValueError("content_sha256 must be lowercase SHA256")
        if not isinstance(self.state, InputState):
            raise ValueError("input state must be InputState")
        if self.state is InputState.VALIDATED and (self.byte_size is None or self.content_sha256 is None):
            raise ValueError("validated input requires measured size and content digest")
        if self.reason is not None:
            _text(self.reason, "reason")


@dataclass(frozen=True, slots=True)
class Detection:
    class_id: int
    label_snapshot: str
    score: float
    bbox_xyxy: tuple[float, float, float, float]
    coordinate_space: str
    frame_width: int
    frame_height: int

    def __post_init__(self) -> None:
        _u64(self.class_id, "class_id")
        _text(self.label_snapshot, "label_snapshot")
        if isinstance(self.score, bool) or not isinstance(self.score, (int, float)) or not math.isfinite(self.score) or not 0 <= self.score <= 1:
            raise ValueError("score must be finite in [0,1]")
        if type(self.bbox_xyxy) is not tuple or len(self.bbox_xyxy) != 4:
            raise ValueError("bbox_xyxy must be a four-number tuple")
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in self.bbox_xyxy):
            raise ValueError("bbox coordinates must be finite numbers")
        _text(self.coordinate_space, "coordinate_space")
        _u64(self.frame_width, "frame_width", positive=True)
        _u64(self.frame_height, "frame_height", positive=True)
        x1, y1, x2, y2 = self.bbox_xyxy
        if not 0 <= x1 < x2 <= self.frame_width or not 0 <= y1 < y2 <= self.frame_height:
            raise ValueError("bbox must be ordered and inside the stated frame")


@dataclass(frozen=True, slots=True)
class ScreeningResult:
    result_id: str
    task_id: str
    input_id: str
    ordinal: int
    evaluation: Evaluation
    observed_at: int
    detections: tuple[Detection, ...] = ()
    sample_id: str | None = None
    frame_index: int | None = None
    pts_ms: int | None = None
    release_id: str | None = None
    error_code: str | None = None

    def __post_init__(self) -> None:
        for name in ("result_id", "task_id", "input_id"):
            _text(getattr(self, name), name)
        _u64(self.ordinal, "ordinal")
        _u64(self.observed_at, "observed_at")
        if not isinstance(self.evaluation, Evaluation):
            raise ValueError("evaluation must be Evaluation")
        if type(self.detections) is not tuple or any(not isinstance(x, Detection) for x in self.detections):
            raise ValueError("detections must be an immutable tuple")
        if self.sample_id is not None:
            _text(self.sample_id, "sample_id")
        if self.frame_index is not None:
            _u64(self.frame_index, "frame_index")
        if self.pts_ms is not None:
            _u64(self.pts_ms, "pts_ms")
        if self.release_id is not None:
            _text(self.release_id, "release_id")
        if self.error_code is not None:
            _text(self.error_code, "error_code")
        if self.evaluation is Evaluation.HIT and not self.detections:
            raise ValueError("hit requires at least one detection")
        if self.evaluation is Evaluation.NO_HIT and self.detections:
            raise ValueError("no_hit cannot carry detections")
        if self.evaluation in {Evaluation.ERROR, Evaluation.NOT_EVALUATED, Evaluation.UNKNOWN} and self.detections:
            raise ValueError("non-evaluated/error/unknown result cannot claim detections")
        if self.evaluation is Evaluation.ERROR and self.error_code is None:
            raise ValueError("error result requires a stable error_code")


@dataclass(frozen=True, slots=True)
class Capture:
    capture_id: str
    task_id: str
    result_id: str
    actor_id: str
    created_at: int
    availability: Availability
    content_sha256: str | None = None
    thumbnail_ref: str | None = None

    def __post_init__(self) -> None:
        for name in ("capture_id", "task_id", "result_id", "actor_id"):
            _text(getattr(self, name), name)
        _u64(self.created_at, "created_at")
        if not isinstance(self.availability, Availability):
            raise ValueError("availability must be Availability")
        if self.content_sha256 is not None and re.fullmatch(r"[0-9a-f]{64}", self.content_sha256) is None:
            raise ValueError("content_sha256 must be lowercase SHA256")
        if self.thumbnail_ref is not None:
            _text(self.thumbnail_ref, "thumbnail_ref")
        if self.availability is Availability.AVAILABLE and self.content_sha256 is None:
            raise ValueError("available capture requires confirmed content digest")


@dataclass(frozen=True, slots=True)
class DispatchReceipt:
    dispatch_id: str
    task_id: str
    capture_id: str
    actor_id: str
    target_scope: str
    intent_id: str
    payload_sha256: str
    state: ReceiptState
    created_at: int
    message_id: str | None = None
    repeat_of: str | None = None
    resolved_at: int | None = None

    def __post_init__(self) -> None:
        for name in ("dispatch_id", "task_id", "capture_id", "actor_id", "target_scope", "intent_id"):
            _text(getattr(self, name), name)
        if re.fullmatch(r"[0-9a-f]{64}", self.payload_sha256) is None:
            raise ValueError("payload_sha256 must be lowercase SHA256")
        if not isinstance(self.state, ReceiptState):
            raise ValueError("state must be ReceiptState")
        _u64(self.created_at, "created_at")
        if self.resolved_at is not None:
            _u64(self.resolved_at, "resolved_at")
            if self.resolved_at < self.created_at:
                raise ValueError("receipt resolution precedes intent")
        if self.message_id is not None:
            _text(self.message_id, "message_id")
        if self.repeat_of is not None:
            _text(self.repeat_of, "repeat_of")
        if self.state is ReceiptState.COMMITTED and self.message_id is None:
            raise ValueError("committed receipt requires durable message_id")
        if self.state is not ReceiptState.COMMITTED and self.message_id is not None:
            raise ValueError("uncommitted receipt cannot claim message_id")
        if self.state is not ReceiptState.PENDING and self.resolved_at is None:
            raise ValueError("resolved receipt requires resolution time")


@dataclass(frozen=True, slots=True)
class TaskSnapshot:
    task_id: str
    input_kind: str
    actor_id: str
    actor_display_snapshot: str
    actor_context: ActorContext
    scope_id: str
    created_at: int
    updated_at: int
    state: TaskState
    state_version: int
    inputs: tuple[TaskInput, ...]
    model_binding: ModelBinding
    results: tuple[ScreeningResult, ...] = ()
    captures: tuple[Capture, ...] = ()
    dispatch_receipts: tuple[DispatchReceipt, ...] = ()
    stop_state: StopState = StopState.NONE
    execution_generation: int = 0
    worker_lease_id: str | None = None
    retry_of: str | None = None
    plan_complete: bool = False
    failure_code: str | None = None

    def __post_init__(self) -> None:
        for name in ("task_id", "input_kind", "actor_id", "actor_display_snapshot", "scope_id"):
            _text(getattr(self, name), name)
        if not isinstance(self.actor_context, ActorContext):
            raise ValueError("actor_context must be typed")
        if (self.actor_context.actor_id, self.actor_context.display_name, self.actor_context.scope_id) != (
            self.actor_id, self.actor_display_snapshot, self.scope_id
        ):
            raise ValueError("actor snapshots must match trusted creation context")
        _u64(self.created_at, "created_at")
        _u64(self.updated_at, "updated_at")
        _u64(self.state_version, "state_version")
        _u64(self.execution_generation, "execution_generation")
        if self.updated_at < self.created_at:
            raise ValueError("updated_at precedes created_at")
        if not isinstance(self.state, TaskState) or not isinstance(self.stop_state, StopState):
            raise ValueError("task and stop states must use their enums")
        if not isinstance(self.model_binding, ModelBinding):
            raise ValueError("model_binding must be ModelBinding")
        for name, seq, typ in (("inputs", self.inputs, TaskInput), ("results", self.results, ScreeningResult),
                               ("captures", self.captures, Capture), ("dispatch_receipts", self.dispatch_receipts, DispatchReceipt)):
            if type(seq) is not tuple or any(not isinstance(item, typ) for item in seq):
                raise ValueError(f"{name} must be an immutable tuple")
        if self.state is TaskState.CANCELLED and self.stop_state is not StopState.CONFIRMED:
            raise ValueError("cancelled requires confirmed stop")
        if self.state is TaskState.CANCEL_REQUESTED and self.stop_state not in {StopState.PENDING, StopState.UNCONFIRMED}:
            raise ValueError("cancel_requested requires pending or unconfirmed stop state")
        if self.worker_lease_id is not None:
            _text(self.worker_lease_id, "worker_lease_id")
        if self.retry_of is not None:
            _text(self.retry_of, "retry_of")
        if type(self.plan_complete) is not bool:
            raise ValueError("plan_complete must be a boolean")
        if self.failure_code is not None:
            _text(self.failure_code, "failure_code")

    @property
    def evaluated_count(self) -> int:
        return sum(result.evaluation in {Evaluation.HIT, Evaluation.NO_HIT} for result in self.results)

    @property
    def hit_result_count(self) -> int:
        return sum(result.evaluation is Evaluation.HIT for result in self.results)

    @property
    def boxes_count(self) -> int:
        return sum(len(result.detections) for result in self.results)

    @property
    def confirmed_dispatch_count(self) -> int:
        return len({receipt.message_id for receipt in self.dispatch_receipts if receipt.state is ReceiptState.COMMITTED})


@dataclass(frozen=True, slots=True)
class TaskEvent:
    event_id: str
    task_id: str
    seq: int
    revision: int
    event_type: str
    payload_sha256: str
    committed_at: int
    actor_context: ActorContext
    delivery: DeliveryState = DeliveryState.PENDING

    def __post_init__(self) -> None:
        for name in ("event_id", "task_id", "event_type"):
            _text(getattr(self, name), name)
        _u64(self.seq, "seq", positive=True)
        _u64(self.revision, "revision", positive=True)
        _u64(self.committed_at, "committed_at")
        if not isinstance(self.actor_context, ActorContext):
            raise ValueError("event actor context must be typed")
        if re.fullmatch(r"[0-9a-f]{64}", self.payload_sha256) is None:
            raise ValueError("payload_sha256 must be lowercase SHA256")
        if not isinstance(self.delivery, DeliveryState):
            raise ValueError("delivery must be DeliveryState")
        if self.event_type not in _EVENT_TYPES:
            raise ValueError("unknown event type")


@dataclass(frozen=True, slots=True)
class StopConfirmation:
    task_id: str
    execution_generation: int
    worker_lease_id: str | None
    resources_released: bool
    no_worker_owned: bool
    observed_at: int

    def __post_init__(self) -> None:
        _text(self.task_id, "task_id")
        _u64(self.execution_generation, "execution_generation")
        if self.worker_lease_id is not None:
            _text(self.worker_lease_id, "worker_lease_id")
        if type(self.resources_released) is not bool or type(self.no_worker_owned) is not bool:
            raise ValueError("stop confirmation flags must be boolean")
        _u64(self.observed_at, "observed_at")
        if not self.resources_released:
            raise ValueError("stop confirmation must prove resources_released")


@dataclass(frozen=True, slots=True)
class ResourceLimits:
    max_tasks: int
    max_inputs_per_task: int
    max_results_per_task: int
    max_captures_per_task: int
    max_dispatches_per_task: int
    max_events_per_task: int
    max_intents: int
    max_event_keys: int
    max_cursors: int
    max_history_items: int
    max_page_size: int
    max_actor_contexts: int
    max_detections_per_result: int

    def __post_init__(self) -> None:
        for name in self.__dataclass_fields__:
            _u64(getattr(self, name), name, positive=True)


@dataclass(frozen=True, slots=True)
class HistoryFilter:
    states: tuple[TaskState, ...] = ()
    input_kinds: tuple[str, ...] = ()
    owner_actor_id: str | None = None
    created_from: int | None = None
    created_before: int | None = None
    evaluations: tuple[Evaluation, ...] = ()

    def __post_init__(self) -> None:
        for name, values, typ in (("states", self.states, TaskState), ("input_kinds", self.input_kinds, str),
                                  ("evaluations", self.evaluations, Evaluation)):
            if type(values) is not tuple or len(values) > MAX_FILTERS or any(not isinstance(v, typ) for v in values):
                raise ValueError(f"{name} must be a bounded tuple")
            if len(set(values)) != len(values):
                raise ValueError(f"{name} cannot contain duplicates")
        for value in self.input_kinds:
            _text(value, "input_kind")
        if self.owner_actor_id is not None:
            _text(self.owner_actor_id, "owner_actor_id")
        for value in self.input_kinds:
            if value not in {"images", "video", "network_camera"}:
                raise ValueError("unsupported input kind")
        for name in ("created_from", "created_before"):
            value = getattr(self, name)
            if value is not None:
                _u64(value, name)
        if self.created_from is not None and self.created_before is not None and self.created_from > self.created_before:
            raise ValueError("invalid created time interval")

    def digest(self) -> str:
        payload = {
            "states": sorted(v.value for v in self.states), "input_kinds": sorted(self.input_kinds),
            "owner_actor_id": self.owner_actor_id, "created_from": self.created_from,
            "created_before": self.created_before, "evaluations": sorted(v.value for v in self.evaluations),
        }
        return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class HistoryCursor:
    cursor_id: str
    actor_id: str
    auth_epoch: int
    permission_revision: int
    scope_id: str
    filter_sha256: str
    order: str
    watermark: int
    expires_at: int
    snapshot_items: tuple[TaskSnapshot, ...]
    position: int
    generation: int

    def __post_init__(self) -> None:
        for name in ("cursor_id", "actor_id", "scope_id"):
            _text(getattr(self, name), name)
        for name in ("auth_epoch", "permission_revision", "watermark", "expires_at", "position", "generation"):
            _u64(getattr(self, name), name)
        if re.fullmatch(r"[0-9a-f]{64}", self.filter_sha256) is None:
            raise ValueError("filter_sha256 must be lowercase SHA256")
        if self.order not in {"created_asc", "created_desc"}:
            raise ValueError("unsupported history order")
        if type(self.snapshot_items) is not tuple or any(not isinstance(x, TaskSnapshot) for x in self.snapshot_items):
            raise ValueError("snapshot_items must be an immutable tuple")
        if self.position > len(self.snapshot_items):
            raise ValueError("cursor position outside snapshot")


@dataclass(frozen=True, slots=True)
class HistoryPage:
    state: HistoryState
    items: tuple[TaskSnapshot, ...]
    total: int | None
    has_more: bool | None
    watermark: int | None
    next_cursor: HistoryCursor | None


@dataclass(frozen=True, slots=True)
class PresenceMetrics:
    presence_state: str = "unknown"
    presence_count: int | None = None
    presence_as_of: int | None = None
    metrics_state: str = "unknown"
    metrics_value: int | float | str | None = None
    metrics_as_of: int | None = None

    def __post_init__(self) -> None:
        if self.presence_state not in {"unknown", "known", "stale", "forbidden"}:
            raise ValueError("invalid presence state")
        if self.metrics_state not in {"unknown", "known", "stale", "forbidden"}:
            raise ValueError("invalid metrics state")
        if self.presence_state == "unknown" and (self.presence_count is not None or self.presence_as_of is not None):
            raise ValueError("unknown presence cannot carry values")
        if self.presence_state == "known":
            _u64(self.presence_count, "presence_count")
            _u64(self.presence_as_of, "presence_as_of")
        if self.presence_state == "forbidden" and (self.presence_count is not None or self.presence_as_of is not None):
            raise ValueError("forbidden presence cannot expose values")
        if self.metrics_state == "unknown" and (self.metrics_value is not None or self.metrics_as_of is not None):
            raise ValueError("unknown metrics cannot carry values")
        if self.metrics_state == "known":
            if self.metrics_value is None or type(self.metrics_value) not in (int, float, str):
                raise ValueError("known metric requires a typed value")
            if isinstance(self.metrics_value, float) and not math.isfinite(self.metrics_value):
                raise ValueError("metric must be finite")
            _u64(self.metrics_as_of, "metrics_as_of")
            if isinstance(self.metrics_value, str):
                _text(self.metrics_value, "metrics_value")
        if self.metrics_state == "forbidden" and (self.metrics_value is not None or self.metrics_as_of is not None):
            raise ValueError("forbidden metrics cannot expose values")
        if self.presence_count is not None:
            _u64(self.presence_count, "presence_count")
        for value in (self.presence_as_of, self.metrics_as_of):
            if value is not None:
                _u64(value, "as_of")
        if isinstance(self.metrics_value, float) and not math.isfinite(self.metrics_value):
            raise ValueError("metric must be finite")


@dataclass(frozen=True, slots=True)
class EventDecision:
    state: EventState
    reason: str
    changed: bool = False


def _text(value: str, name: str) -> None:
    if not isinstance(value, str) or not value or len(value) > MAX_TEXT:
        raise ValueError(f"{name} must be a non-empty bounded string")


def _u64(value: int | None, name: str, *, positive: bool = False) -> None:
    if type(value) is not int or value < (1 if positive else 0) or value > MAX_U64:
        raise ValueError(f"{name} must be a {'positive' if positive else 'non-negative'} uint64 integer")


def _digest(value: str, name: str) -> None:
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise ValueError(f"{name} must be lowercase SHA256")


class ScreeningTaskReducer:
    """In-memory deterministic task reducer; caller supplies all identities."""

    def __init__(self, limits: ResourceLimits):
        if not isinstance(limits, ResourceLimits):
            raise ValueError("finite ResourceLimits are required; there are no defaults")
        self.limits = limits
        self._tasks: dict[str, TaskSnapshot] = {}
        self._intent: dict[tuple[str, str], tuple[str, str]] = {}
        self._events: dict[tuple[str, int], TaskEvent] = {}
        self._event_ids: set[str] = set()
        self._last_seq: dict[str, int] = {}
        self._event_reset: set[str] = set()
        self._revoked_epoch: dict[tuple[str, str], int] = {}
        self._revision = 0
        self._cursor_ids: set[str] = set()
        self._cursor_registry: dict[str, HistoryCursor] = {}
        self._observed_events: dict[tuple[str, int], TaskEvent] = {}
        self._observed_seq: dict[str, int] = {}
        self._dispatch_intents: dict[tuple[str, str], tuple[str, str]] = {}
        self._actor_contexts: set[tuple[str, int, int, str, int]] = set()
        self._revocation_halted = False

    @property
    def tasks(self):
        """Read-only task snapshot map; all reducer mutations are explicit."""

        return MappingProxyType(self._tasks)

    @property
    def events(self):
        """Read-only committed outbox event map."""

        return MappingProxyType(self._events)

    def create_task(
        self, *, actor: ActorContext, task_id: str, intent_id: str, payload_sha256: str,
        input_kind: str, inputs: tuple[TaskInput, ...], model_binding: ModelBinding,
        created_at: int, event_id: str, retry_of: str | None = None,
    ) -> tuple[TaskSnapshot, bool]:
        _context(actor)
        if not self._authorized(actor):
            raise PermissionError("actor authorization revoked or reducer held")
        for name, value in (("task_id", task_id), ("intent_id", intent_id), ("input_kind", input_kind), ("event_id", event_id)):
            _text(value, name)
        _digest(payload_sha256, "payload_sha256")
        if input_kind not in {"images", "video", "network_camera"}:
            raise ValueError("unsupported input kind; fourth source remains undecided")
        _u64(created_at, "created_at")
        if type(inputs) is not tuple or not 1 <= len(inputs) <= self.limits.max_inputs_per_task:
            raise ValueError("inputs must be a non-empty bounded tuple")
        if any(not isinstance(x, TaskInput) for x in inputs):
            raise ValueError("inputs must contain TaskInput")
        if not any(x.state is InputState.VALIDATED for x in inputs):
            raise ValueError("task creation requires at least one validated input")
        if len({x.input_id for x in inputs}) != len(inputs) or sorted(x.index for x in inputs) != list(range(len(inputs))):
            raise ValueError("input IDs and indexes must be unique and contiguous")
        if not isinstance(model_binding, ModelBinding):
            raise ValueError("model_binding must be typed")
        key = (actor.actor_id, intent_id)
        prior = self._intent.get(key)
        if prior is not None:
            prior_task, prior_digest = prior
            if prior_digest != payload_sha256:
                raise ValueError("idempotency_conflict: intent payload digest changed")
            existing = self._tasks[prior_task]
            if (existing.actor_context != actor or existing.input_kind != input_kind
                    or existing.inputs != inputs or existing.model_binding != model_binding
                    or existing.retry_of != retry_of):
                raise ValueError("idempotency_conflict: semantic payload/context changed")
            return self._tasks[prior_task], False
        if len(self.tasks) >= self.limits.max_tasks or len(self._intent) >= self.limits.max_intents:
            raise OverflowError("task or intent history capacity exhausted")
        if task_id in self._tasks:
            raise ValueError("task_id already exists")
        if event_id in self._event_ids:
            raise ValueError("event_id already exists")
        if len(self._events) >= self.limits.max_event_keys:
            raise OverflowError("event history capacity exhausted")
        if self.limits.max_events_per_task < 1:
            raise OverflowError("task event capacity exhausted")
        if retry_of is not None:
            _text(retry_of, "retry_of")
            old = self._tasks.get(retry_of)
            if (old is None or old.actor_id != actor.actor_id or old.scope_id != actor.scope_id
                    or old.state not in {TaskState.BLOCKED, TaskState.FAILED, TaskState.CANCELLED}):
                raise ValueError("retry_of requires an owned terminal attempt in the same scope")
        task = TaskSnapshot(task_id, input_kind, actor.actor_id, actor.display_name, actor, actor.scope_id,
                            created_at, created_at, TaskState.CREATED, 1, inputs, model_binding, retry_of=retry_of)
        revision = self._revision + 1
        event = TaskEvent(event_id, task_id, 1, revision, "task.created", payload_sha256, created_at, actor)
        self._register_actor_context(actor)
        self._tasks[task_id] = task
        self._intent[key] = (task_id, payload_sha256)
        self._last_seq[task_id] = 1
        self._events[(task_id, 1)] = event
        self._event_ids.add(event_id)
        self._revision = revision
        return task, True

    def transition(
        self, *, task_id: str, actor: ActorContext, target: TaskState, now: int, event_id: str,
        execution_generation: int | None = None, worker_lease_id: str | None = None,
        stop_confirmed: bool | None = None, plan_complete: bool | None = None,
        failure_code: str | None = None,
    ) -> TaskSnapshot:
        _context(actor)
        _text(task_id, "task_id")
        _text(event_id, "event_id")
        _u64(now, "now")
        if not isinstance(target, TaskState):
            raise ValueError("target must be TaskState")
        current = self._task_for_context(task_id, actor)
        if now < current.created_at:
            raise ValueError("transition time precedes task creation")
        if target is TaskState.CANCEL_REQUESTED and current.state in {
            TaskState.BLOCKED, TaskState.PARTIAL, TaskState.SUCCEEDED, TaskState.FAILED,
            TaskState.CANCELLED, TaskState.CANCEL_REQUESTED,
        }:
            return current
        allowed = {
            TaskState.CREATED: {TaskState.QUEUED, TaskState.BLOCKED, TaskState.CANCEL_REQUESTED},
            TaskState.QUEUED: {TaskState.RUNNING, TaskState.BLOCKED, TaskState.CANCEL_REQUESTED},
            TaskState.RUNNING: {TaskState.PARTIAL, TaskState.SUCCEEDED, TaskState.FAILED, TaskState.CANCEL_REQUESTED},
            TaskState.CANCEL_REQUESTED: {TaskState.CANCELLED},
        }
        if target not in allowed.get(current.state, set()):
            raise ValueError(f"invalid transition {current.state.value}->{target.value}")
        stop = current.stop_state
        lease = current.worker_lease_id
        generation = current.execution_generation
        complete = current.plan_complete
        if target is TaskState.QUEUED and current.model_binding.state is not ModelState.BOUND:
            target = TaskState.BLOCKED
            failure_code = failure_code or "model_unavailable"
        if target is TaskState.BLOCKED and not failure_code:
            failure_code = "capability_unavailable"
        if target is TaskState.RUNNING:
            if worker_lease_id is None or execution_generation is None:
                raise ValueError("running requires a worker lease and execution generation")
            _text(worker_lease_id, "worker_lease_id")
            _u64(execution_generation, "execution_generation", positive=True)
            if execution_generation <= current.execution_generation:
                raise ValueError("execution generation must increase")
            if current.model_binding.state is not ModelState.BOUND:
                raise ValueError("running requires an immutable bound model release")
            generation, lease = execution_generation, worker_lease_id
        if target is TaskState.CANCEL_REQUESTED:
            if stop_confirmed is not None and type(stop_confirmed) is not bool:
                raise ValueError("stop_confirmed is a legacy boolean and cannot prove release")
            if stop_confirmed is True:
                raise ValueError("cancel request cannot self-confirm resource release")
            stop = StopState.PENDING
        elif target is TaskState.CANCELLED:
            raise ValueError("cancelled requires typed StopConfirmation")
        elif target in {TaskState.SUCCEEDED, TaskState.PARTIAL, TaskState.FAILED}:
            # Completion is a worker-originated write. Require explicit proof
            # that this caller still owns the current execution; never fill
            # omitted values from the task snapshot.
            if execution_generation is None or worker_lease_id is None:
                raise ValueError("running completion requires the current worker lease and generation")
            _u64(execution_generation, "execution_generation", positive=True)
            _text(worker_lease_id, "worker_lease_id")
            if (execution_generation != current.execution_generation
                    or worker_lease_id != current.worker_lease_id):
                raise ValueError("running completion worker fencing mismatch")
            if type(plan_complete) is not bool:
                raise ValueError("plan_complete must be an explicit boolean proof")
            complete = plan_complete
            if target is TaskState.SUCCEEDED:
                accepted_inputs = {item.input_id for item in current.inputs if item.state is InputState.VALIDATED}
                evaluated_inputs = {result.input_id for result in current.results
                                    if result.evaluation in {Evaluation.HIT, Evaluation.NO_HIT}}
                if not complete or any(item.state is not InputState.VALIDATED for item in current.inputs):
                    raise ValueError("succeeded requires a complete plan and all inputs accepted")
                if (not accepted_inputs <= evaluated_inputs
                        or any(r.evaluation not in {Evaluation.HIT, Evaluation.NO_HIT} for r in current.results)
                        or any(c.availability is not Availability.AVAILABLE for c in current.captures)):
                    raise ValueError("succeeded requires every accepted input evaluated without errors")
            if target is TaskState.PARTIAL:
                usable = any(r.evaluation in {Evaluation.HIT, Evaluation.NO_HIT} for r in current.results)
                failed_input = any(r.evaluation in {Evaluation.ERROR, Evaluation.UNKNOWN, Evaluation.NOT_EVALUATED}
                                   for r in current.results)
                failed_input = (failed_input or any(x.state is not InputState.VALIDATED for x in current.inputs)
                                or any(c.availability is not Availability.AVAILABLE for c in current.captures))
                if not complete or not usable or not failed_input:
                    raise ValueError("partial requires a complete plan, usable results, and a recorded failure/unknown")
            if target is TaskState.FAILED and not failure_code:
                raise ValueError("failed requires a stable failure code")
            if failure_code is not None:
                _text(failure_code, "failure_code")
            lease = None
        return self._commit_task(current, target, actor, now, event_id, stop, generation, lease, complete,
                                 "task." + target.value, failure_code)

    def mark_stop_unconfirmed(self, *, task_id: str, actor: ActorContext, now: int, event_id: str) -> TaskSnapshot:
        current = self._task_for_context(task_id, actor)
        if current.state is not TaskState.CANCEL_REQUESTED:
            raise ValueError("stop can only be unconfirmed after cancellation is requested")
        return self._commit_task(current, TaskState.CANCEL_REQUESTED, actor, now, event_id,
                                 StopState.UNCONFIRMED, current.execution_generation, current.worker_lease_id,
                                 current.plan_complete, "task.stop_unconfirmed", None)

    def confirm_cancelled(self, *, task_id: str, actor: ActorContext, confirmation: StopConfirmation,
                          event_id: str) -> TaskSnapshot:
        """Finish cancellation only after correlated worker/source release evidence."""
        if not isinstance(confirmation, StopConfirmation):
            raise ValueError("typed StopConfirmation is required")
        current = self._task_for_context(task_id, actor)
        if confirmation.task_id != task_id:
            raise ValueError("stop confirmation task mismatch")
        if current.state is not TaskState.CANCEL_REQUESTED:
            if current.state is TaskState.CANCELLED:
                return current
            raise ValueError("cancellation is not pending")
        if confirmation.execution_generation != current.execution_generation:
            raise ValueError("stop confirmation generation mismatch")
        if current.worker_lease_id is None:
            if not confirmation.no_worker_owned or confirmation.worker_lease_id is not None:
                raise ValueError("queued cancellation requires explicit no-worker proof")
        elif confirmation.worker_lease_id != current.worker_lease_id or confirmation.no_worker_owned:
            raise ValueError("running cancellation requires the exact worker lease")
        if confirmation.observed_at < current.updated_at:
            raise ValueError("stop confirmation time regressed")
        return self._commit_task(current, TaskState.CANCELLED, actor, confirmation.observed_at, event_id,
                                 StopState.CONFIRMED, current.execution_generation, None,
                                 current.plan_complete, "task.cancelled", "resources_released")

    def add_result(self, *, task_id: str, actor: ActorContext, worker_generation: int,
                   worker_lease_id: str, result: ScreeningResult, event_id: str) -> TaskSnapshot:
        _u64(worker_generation, "worker_generation", positive=True)
        _text(worker_lease_id, "worker_lease_id")
        _text(event_id, "event_id")
        if not isinstance(result, ScreeningResult):
            raise ValueError("typed result required")
        current = self._task_for_context(task_id, actor)
        if current.state is not TaskState.RUNNING or current.execution_generation != worker_generation or current.worker_lease_id != worker_lease_id:
            raise ValueError("stale worker generation/lease")
        if result.task_id != task_id or result.input_id not in {x.input_id for x in current.inputs}:
            raise ValueError("result does not belong to this task/input")
        source_input = next(x for x in current.inputs if x.input_id == result.input_id)
        if source_input.state is not InputState.VALIDATED:
            raise ValueError("rejected/unknown input cannot receive an evaluated result")
        if current.model_binding.state is not ModelState.BOUND or result.release_id != current.model_binding.release_id:
            raise ValueError("result must use the exact bound model release")
        prior_by_id = next((x for x in current.results if x.result_id == result.result_id), None)
        if prior_by_id is not None:
            if prior_by_id != result:
                raise ValueError("result_id payload conflict")
            return current
        if len(current.results) >= self.limits.max_results_per_task:
            raise OverflowError("result capacity exhausted")
        if any(x.result_id == result.result_id for task in self._tasks.values() for x in task.results):
            raise ValueError("result_id already exists on another task")
        identity = (result.input_id, result.sample_id)
        if any((x.input_id, x.sample_id) == identity or x.ordinal == result.ordinal for x in current.results):
            raise ValueError("duplicate detection unit")
        if current.input_kind == "images" and result.sample_id is not None:
            raise ValueError("static input has no independent sample identity")
        if current.input_kind != "images" and (result.sample_id is None or result.frame_index is None or result.pts_ms is None):
            raise ValueError("stream result requires stable sample/frame/PTS")
        if len(result.detections) > self.limits.max_detections_per_result:
            raise OverflowError("detection capacity exhausted")
        return self._commit_task(replace(current, results=current.results + (result,)), current.state, actor,
                                 result.observed_at, event_id, current.stop_state, current.execution_generation,
                                 current.worker_lease_id, current.plan_complete, "task.result_committed", result.result_id)

    def add_capture(self, *, task_id: str, actor: ActorContext, worker_generation: int,
                    worker_lease_id: str, capture: Capture, event_id: str) -> TaskSnapshot:
        _u64(worker_generation, "worker_generation", positive=True)
        _text(worker_lease_id, "worker_lease_id")
        _text(event_id, "event_id")
        if not isinstance(capture, Capture):
            raise ValueError("typed capture required")
        current = self._task_for_context(task_id, actor)
        if current.state is not TaskState.RUNNING or current.execution_generation != worker_generation or current.worker_lease_id != worker_lease_id:
            raise ValueError("stale worker generation/lease")
        if capture.task_id != task_id or capture.actor_id != current.actor_id:
            raise ValueError("capture ownership mismatch")
        if not any(x.result_id == capture.result_id and x.evaluation is Evaluation.HIT for x in current.results):
            raise ValueError("capture must reference a committed hit result")
        prior = next((x for x in current.captures if x.capture_id == capture.capture_id), None)
        if prior is not None:
            if prior != capture:
                raise ValueError("capture_id payload conflict")
            return current
        if len(current.captures) >= self.limits.max_captures_per_task:
            raise OverflowError("capture capacity exhausted")
        if any(x.capture_id == capture.capture_id for task in self._tasks.values() for x in task.captures):
            raise ValueError("capture_id already exists on another task")
        return self._commit_task(replace(current, captures=current.captures + (capture,)), current.state, actor,
                                 capture.created_at, event_id, current.stop_state, current.execution_generation,
                                 current.worker_lease_id, current.plan_complete, "task.capture_committed", capture.capture_id)

    def dispatch(self, *, task_id: str, actor: ActorContext, dispatch_id: str, capture_id: str,
                 target_scope: str, intent_id: str, payload_sha256: str, now: int,
                 event_id: str, repeat_of: str | None = None) -> tuple[TaskSnapshot, DispatchReceipt, bool]:
        current = self._task_for_context(task_id, actor)
        _text(dispatch_id, "dispatch_id")
        _text(event_id, "event_id")
        _text(intent_id, "intent_id")
        _text(target_scope, "target_scope")
        _text(capture_id, "capture_id")
        _digest(payload_sha256, "payload_sha256")
        _u64(now, "now")
        if not any(x.capture_id == capture_id and x.availability is Availability.AVAILABLE for x in current.captures):
            raise ValueError("dispatch requires an available task capture")
        key = (actor.actor_id, intent_id)
        prior = self._dispatch_intents.get(key)
        if prior is not None:
            prior_id, prior_digest = prior
            if prior_digest != payload_sha256:
                raise ValueError("dispatch intent payload conflict")
            if prior_id not in {x.dispatch_id for x in current.dispatch_receipts}:
                raise ValueError("dispatch intent is already bound to another task")
            receipt = next(x for x in current.dispatch_receipts if x.dispatch_id == prior_id)
            if (receipt.capture_id, receipt.target_scope, receipt.repeat_of) != (capture_id, target_scope, repeat_of):
                raise ValueError("dispatch intent semantic payload conflict")
            return current, receipt, False
        if any(x.dispatch_id == dispatch_id for task in self._tasks.values() for x in task.dispatch_receipts):
            raise ValueError("dispatch_id already exists")
        if repeat_of is not None:
            _text(repeat_of, "repeat_of")
            if not any(x.dispatch_id == repeat_of and x.capture_id == capture_id
                       and x.target_scope == target_scope for x in current.dispatch_receipts):
                raise ValueError("repeat_of must reference the same capture and target")
        if len(current.dispatch_receipts) >= self.limits.max_dispatches_per_task or len(self._dispatch_intents) >= self.limits.max_intents:
            raise OverflowError("dispatch capacity exhausted")
        receipt = DispatchReceipt(dispatch_id, task_id, capture_id, actor.actor_id, target_scope, intent_id,
                                  payload_sha256, ReceiptState.PENDING, now, repeat_of=repeat_of)
        updated = replace(current, dispatch_receipts=current.dispatch_receipts + (receipt,))
        updated = self._commit_task(updated, updated.state, actor, now, event_id, updated.stop_state,
                                    updated.execution_generation, updated.worker_lease_id, updated.plan_complete,
                                    "task.dispatch_pending", dispatch_id)
        self._dispatch_intents[key] = (dispatch_id, payload_sha256)
        return updated, receipt, True

    def resolve_dispatch(self, *, task_id: str, actor: ActorContext, dispatch_id: str,
                         state: ReceiptState, now: int, event_id: str, message_id: str | None = None) -> tuple[TaskSnapshot, DispatchReceipt]:
        current = self._task_for_context(task_id, actor)
        _text(dispatch_id, "dispatch_id")
        _text(event_id, "event_id")
        _u64(now, "now")
        if not isinstance(state, ReceiptState) or state is ReceiptState.PENDING:
            raise ValueError("dispatch resolution must be unknown, failed, or committed")
        old = next((x for x in current.dispatch_receipts if x.dispatch_id == dispatch_id), None)
        if old is None:
            raise ValueError("unknown dispatch receipt")
        if old.state in {ReceiptState.COMMITTED, ReceiptState.FAILED}:
            if old.state is not state or old.message_id != message_id:
                raise ValueError("terminal dispatch receipt conflict")
            return current, old
        if old.state is state and old.message_id == message_id:
            return current, old
        if state is ReceiptState.COMMITTED and message_id is None:
            raise ValueError("committed dispatch requires durable message_id")
        new = replace(old, state=state, message_id=message_id, created_at=old.created_at, resolved_at=now)
        updated = replace(current, dispatch_receipts=tuple(new if x.dispatch_id == dispatch_id else x for x in current.dispatch_receipts))
        updated = self._commit_task(updated, updated.state, actor, now, event_id, updated.stop_state,
                                    updated.execution_generation, updated.worker_lease_id, updated.plan_complete,
                                    "task.dispatch_resolved", dispatch_id)
        return updated, new

    def mark_delivery(self, *, task_id: str, actor: ActorContext, seq: int,
                      delivery: DeliveryState) -> TaskEvent:
        self._task_for_context(task_id, actor)
        _u64(seq, "seq", positive=True)
        if not isinstance(delivery, DeliveryState):
            raise ValueError("delivery must be typed")
        old = self._events.get((task_id, seq))
        if old is None:
            raise ValueError("unknown committed event")
        if old.delivery is DeliveryState.CONFIRMED:
            return old
        # Delivery evidence is separate from committed task/result counts.
        if delivery is DeliveryState.CONFIRMED:
            new = replace(old, delivery=DeliveryState.CONFIRMED)
            self._events[(task_id, seq)] = new
            return new
        new = replace(old, delivery=delivery)
        self._events[(task_id, seq)] = new
        return new

    def ingest_event(self, *, actor: ActorContext, expected_context: ActorContext,
                     event: TaskEvent) -> EventDecision:
        """Validate ordered notifications against this reducer's committed facts.

        An event never creates results or business counts. A remote/future fact
        requires a new authoritative snapshot, not trusting a notification.
        """
        _context(actor)
        _context(expected_context)
        if not isinstance(event, TaskEvent):
            raise ValueError("event must be TaskEvent")
        if actor != expected_context:
            return EventDecision(EventState.STALE, "subscription_context_changed")
        if not self._authorized(actor):
            return EventDecision(EventState.FORBIDDEN, "authorization_revoked")
        task = self._tasks.get(event.task_id)
        if task is None or task.scope_id != actor.scope_id:
            return EventDecision(EventState.FORBIDDEN, "task_scope_not_authorized")
        if task.actor_context != event.actor_context:
            return EventDecision(EventState.STALE, "event_origin_context_mismatch")
        if actor.actor_id == event.actor_context.actor_id and actor.auth_epoch < event.actor_context.auth_epoch:
            return EventDecision(EventState.STALE, "actor_epoch_older_than_task_context")
        if event.task_id in self._event_reset:
            return EventDecision(EventState.RESET_REQUIRED, "task_stream_reset_latched")
        key = (event.task_id, event.seq)
        fact = replace(event, delivery=DeliveryState.PENDING)
        prior = self._observed_events.get(key)
        if prior is not None:
            if prior == fact:
                return EventDecision(EventState.DUPLICATE, "duplicate_task_seq")
            self._event_reset.add(event.task_id)
            return EventDecision(EventState.RESET_REQUIRED, "conflicting_task_seq", True)
        source = self._events.get(key)
        if (event.seq != self._observed_seq.get(event.task_id, 0) + 1
                or source is None or replace(source, delivery=DeliveryState.PENDING) != fact):
            self._event_reset.add(event.task_id)
            return EventDecision(EventState.RESET_REQUIRED, "gap_or_unverified_fact", True)
        if (len(self._observed_events) >= self.limits.max_event_keys
                or event.seq > self.limits.max_events_per_task):
            self._event_reset.add(event.task_id)
            return EventDecision(EventState.OVERFLOW, "event_history_capacity", True)
        self._observed_events[key] = fact
        self._observed_seq[event.task_id] = event.seq
        return EventDecision(EventState.ACCEPTED, "committed_contiguous_event", True)

    def history_page(
        self, *, actor: ActorContext, authorized: bool, filters: HistoryFilter, order: str,
        page_size: int, now: int, cursor_id: str, cursor_expires_at: int,
        cursor: HistoryCursor | None = None, available: bool = True,
        expected_context: ActorContext | None = None,
    ) -> HistoryPage:
        _context(actor)
        _u64(now, "now")
        _u64(cursor_expires_at, "cursor_expires_at")
        _u64(page_size, "page_size", positive=True)
        _text(cursor_id, "cursor_id")
        if type(authorized) is not bool or type(available) is not bool:
            raise ValueError("authorization and availability must be explicit boolean observations")
        if not authorized or not self._authorized(actor):
            return HistoryPage(HistoryState.FORBIDDEN, (), None, None, None, None)
        if expected_context is not None:
            _context(expected_context)
            if actor != expected_context:
                return HistoryPage(HistoryState.STALE, (), None, None, None, None)
        if not available:
            return HistoryPage(HistoryState.UNKNOWN, (), None, None, None, None)
        if not isinstance(filters, HistoryFilter):
            raise ValueError("filters must be typed")
        if order not in {"created_asc", "created_desc"}:
            raise ValueError("unsupported history order")
        if page_size > self.limits.max_page_size:
            return HistoryPage(HistoryState.PARTIAL, (), None, None, None, None)
        filter_hash = filters.digest()
        if cursor is None:
            if now >= cursor_expires_at:
                return HistoryPage(HistoryState.STALE, (), None, None, None, None)
            if cursor_id in self._cursor_ids:
                raise ValueError("cursor_id already issued")
            if len(self._cursor_ids) >= self.limits.max_cursors:
                return HistoryPage(HistoryState.PARTIAL, (), None, None, None, None)
            items = [task for task in self._tasks.values() if task.scope_id == actor.scope_id and _matches(task, filters)]
            if len(items) > self.limits.max_history_items:
                return HistoryPage(HistoryState.PARTIAL, (), None, None, None, None)
            items.sort(key=lambda x: (x.created_at, x.task_id), reverse=(order == "created_desc"))
            snapshot, watermark, position = tuple(items), self._revision, 0
        else:
            if not isinstance(cursor, HistoryCursor):
                raise ValueError("cursor must be HistoryCursor")
            if self._cursor_registry.get(cursor.cursor_id) != cursor:
                return HistoryPage(HistoryState.STALE, (), None, None, None, None)
            expected = (actor.actor_id, actor.auth_epoch, actor.permission_revision, actor.scope_id,
                        actor.generation, filter_hash, order, cursor_expires_at)
            actual = (cursor.actor_id, cursor.auth_epoch, cursor.permission_revision, cursor.scope_id,
                      cursor.generation, cursor.filter_sha256, cursor.order, cursor.expires_at)
            if actual != expected or cursor.cursor_id != cursor_id or now >= cursor.expires_at:
                state = HistoryState.FORBIDDEN if actual[:5] != expected[:5] else HistoryState.STALE
                return HistoryPage(state, (), None, None, None, None)
            snapshot, watermark, position = cursor.snapshot_items, cursor.watermark, cursor.position
        stop = min(position + page_size, len(snapshot))
        page_items, more = snapshot[position:stop], stop < len(snapshot)
        next_cursor = None
        if more:
            # Fixed length, deterministic handle, bound to parent handle and position.
            next_id = hashlib.sha256((cursor_id + ":" + str(stop)).encode()).hexdigest()
            next_cursor = HistoryCursor(next_id, actor.actor_id, actor.auth_epoch, actor.permission_revision,
                                        actor.scope_id, filter_hash, order, watermark, cursor_expires_at,
                                        snapshot, stop, actor.generation)
            old = self._cursor_registry.get(next_id)
            new_ids = {cursor_id, next_id} - self._cursor_ids
            if old is not None and old != next_cursor:
                raise ValueError("cursor identity conflict")
            if len(self._cursor_ids) + len(new_ids) > self.limits.max_cursors:
                return HistoryPage(HistoryState.PARTIAL, (), None, None, None, None)
            self._cursor_registry[next_id] = next_cursor
            self._cursor_ids.update(new_ids)
        else:
            self._cursor_ids.add(cursor_id)
        state = HistoryState.EMPTY if not snapshot else (HistoryState.PARTIAL if more else HistoryState.COMPLETE)
        return HistoryPage(state, page_items, len(snapshot), more, watermark, next_cursor)

    def _task_for_context(self, task_id: str, actor: ActorContext) -> TaskSnapshot:
        _context(actor)
        _text(task_id, "task_id")
        current = self._tasks.get(task_id)
        if current is None:
            raise ValueError("unknown task")
        if not self._authorized(actor):
            raise PermissionError("actor authorization revoked")
        if actor != current.actor_context:
            raise PermissionError("stale actor/auth/permission/generation callback")
        if current.created_at > MAX_U64:
            raise ValueError("invalid task")
        return current

    def _authorized(self, actor: ActorContext) -> bool:
        if not isinstance(actor, ActorContext) or self._revocation_halted:
            return False
        revoked = self._revoked_epoch.get((actor.actor_id, actor.scope_id), -1)
        return actor.auth_epoch > revoked

    def revoke(self, *, actor_id: str, scope_id: str, auth_epoch: int) -> None:
        _text(actor_id, "actor_id")
        _text(scope_id, "scope_id")
        _u64(auth_epoch, "auth_epoch")
        key = (actor_id, scope_id)
        if self._revocation_halted:
            raise OverflowError("revocation history held fail closed")
        if len(self._revoked_epoch) >= self.limits.max_actor_contexts and key not in self._revoked_epoch:
            self._revocation_halted = True
            raise OverflowError("revocation history capacity exhausted; reducer held fail closed")
        self._revoked_epoch[key] = max(auth_epoch, self._revoked_epoch.get(key, -1))

    def _commit_task(self, proposed: TaskSnapshot, target: TaskState, actor: ActorContext,
                     now: int, event_id: str, stop: StopState, generation: int,
                     lease: str | None, plan_complete: bool, event_type: str,
                     detail: str | None) -> TaskSnapshot:
        current = self._task_for_context(proposed.task_id, actor)
        _u64(now, "now")
        if len(self._events) >= self.limits.max_event_keys:
            raise OverflowError("event history capacity exhausted")
        if len([key for key in self._events if key[0] == current.task_id]) >= self.limits.max_events_per_task:
            raise OverflowError("task event capacity exhausted")
        _text(event_id, "event_id")
        if event_id in self._event_ids:
            raise ValueError("event_id already exists")
        if now < current.updated_at:
            raise ValueError("event time regressed")
        revision = self._revision + 1
        seq = self._last_seq.get(current.task_id, 0) + 1
        payload = json.dumps({"task_id": proposed.task_id, "type": event_type, "detail": detail,
                              "state": target.value, "revision": revision}, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        event = TaskEvent(event_id, current.task_id, seq, revision, event_type, digest, now, actor)
        updated = replace(proposed, state=target, state_version=current.state_version + 1,
                          updated_at=now, stop_state=stop, execution_generation=generation,
                          worker_lease_id=lease, plan_complete=plan_complete,
                          failure_code=(detail if event_type in {"task.failed", "task.blocked"}
                                        else proposed.failure_code))
        self._tasks[current.task_id] = updated
        self._last_seq[current.task_id] = seq
        self._events[(current.task_id, seq)] = event
        self._event_ids.add(event_id)
        self._revision = revision
        return updated

    def _register_actor_context(self, actor: ActorContext) -> None:
        if self._revocation_halted:
            raise PermissionError("revocation ledger exhausted; reducer held fail closed")
        key = actor.identity()
        if key not in self._actor_contexts and len(self._actor_contexts) >= self.limits.max_actor_contexts:
            raise OverflowError("actor context history capacity exhausted")
        self._actor_contexts.add(key)


def _context(actor: ActorContext) -> None:
    if not isinstance(actor, ActorContext):
        raise ValueError("trusted ActorContext is required")


def _matches(task: TaskSnapshot, filters: HistoryFilter) -> bool:
    if filters.states and task.state not in filters.states:
        return False
    if filters.input_kinds and task.input_kind not in filters.input_kinds:
        return False
    if filters.owner_actor_id is not None and task.actor_id != filters.owner_actor_id:
        return False
    if filters.created_from is not None and task.created_at < filters.created_from:
        return False
    if filters.created_before is not None and task.created_at >= filters.created_before:
        return False
    if filters.evaluations and not any(result.evaluation in filters.evaluations for result in task.results):
        return False
    return True
