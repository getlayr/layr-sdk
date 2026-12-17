from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from threading import Lock
from typing import Callable, Dict, List, Mapping, Optional, Sequence, Union, cast

from layr.anomaly import Baselines, compute_deviation, is_anomalous
from layr.chainstore import ChainGap, ChainStore, MemoryOutbox
from layr.event import build_event
from layr.evidence import EvidenceLog, EvidenceRecord
from layr.exceptions import ConfigurationError, EvidenceError, ExportError, ReviewError
from layr.exporters.base import BaseExporter
from layr.exporters.datadog import DatadogExporter
from layr.exporters.grafana import GrafanaExporter
from layr.exporters.layr_cloud import LayrCloudExporter
from layr.exporters.local import LocalExporter
from layr.exporters.otlp import OTLPExporter
from layr.review import (
    ESCALATED,
    OVERRIDDEN,
    REJECTED,
    SHADOW,
    TIMED_OUT,
    CallbackReviewBackend,
    EnforcementMode,
    RecordedOutcome,
    ReviewBackend,
    ReviewDecision,
    QueuedReview,
    ReviewRequest,
    ReviewResolution,
    TimeoutAction,
    _assert_never,
    action_for_outcome,
    decision_from_events,
    evidence_kind_for_outcome,
    reviewer_evidence,
    validate_enforcement,
    validate_explicit_outcome,
    validate_timeout_action,
    _require_text,
)
from layr.schema import LayrEvent
from layr.session import SessionContext, SessionState, new_session
from layr.utils import env, generate_id, utc_now_iso

logger = logging.getLogger("layr.agent")
_LOGGED_EXPORTER_CHOICES: set[str] = set()


def _log_exporter_choice(
    *,
    configured: str,
    mode: str,
    api_key_from_env: bool,
    implicit_layr: bool,
) -> None:
    """Log the active exporter once per distinct message.

    Called when Layr Cloud was selected because LAYR_API_KEY is set, when that
    key is present, or when local mode replaces another exporter.
    """
    effective = "local" if mode == "local" or configured == "local" else configured
    if mode == "local" and configured != "local":
        message = (
            "Layr exporter active: local. "
            f"LAYR_MODE=local overrides exporter={configured!r}."
        )
    elif implicit_layr:
        message = (
            "Layr exporter active: layr "
            "(LAYR_API_KEY is set and no exporter was given)."
        )
    elif api_key_from_env:
        message = f"Layr exporter active: {effective}."
    else:
        return
    if message in _LOGGED_EXPORTER_CHOICES:
        return
    _LOGGED_EXPORTER_CHOICES.add(message)
    logger.info(message)


@dataclass
class DeliveryStats:
    """What happened to events after ``track`` accepted them.

    ``outbox_pending`` is evidence still waiting to be exported. ``dropped``
    counts events that will not be retried. ``last_error`` is the most recent
    export or queue failure, including ones that were kept in the outbox.
    """

    enqueued: int = 0
    exported: int = 0
    dropped: int = 0
    export_failures: int = 0
    outbox_pending: int = 0
    gaps_recorded: int = 0
    last_error: str = ""


@dataclass
class AgentConfig:
    api_key: str
    agent_name: str
    agent_version: str
    environment: str
    framework: str
    model: str
    exporter: str
    mode: str


class Agent:
    def __init__(
        self,
        api_key: Optional[str] = None,
        agent_name: Optional[str] = None,
        environment: Optional[str] = None,
        framework: Optional[str] = None,
        model: Optional[str] = None,
        exporter: Optional[str] = None,
        mode: Optional[str] = None,
        agent_version: Optional[str] = None,
        otlp_endpoint: Optional[str] = None,
        datadog_api_key: Optional[str] = None,
        datadog_site: Optional[str] = None,
        grafana_endpoint: Optional[str] = None,
        grafana_token: Optional[str] = None,
        anomaly_detection: bool = False,
        baselines: Optional[Dict[str, float]] = None,
        on_anomaly: Optional[Callable[[LayrEvent], None]] = None,
        fail_silent: bool = True,
        review_backend: Optional[ReviewBackend] = None,
        retention_days: Optional[int] = None,
        storage_region: Optional[str] = None,
        retention_immutable: Optional[bool] = None,
        endpoint: Optional[str] = None,
        raise_on_export_error: bool = False,
        agent_id: Optional[str] = None,
        chain_id: Optional[str] = None,
        chain_store: Optional[str] = None,
        evidence_fail_closed: bool = True,
        on_delivery_failure: Optional[Callable[[str], None]] = None,
    ) -> None:
        resolved_api_key = api_key or env("LAYR_API_KEY")
        if not resolved_api_key:
            raise ConfigurationError("api_key is required")

        resolved_exporter, implicit_layr = _resolve_exporter(exporter)
        self.config = AgentConfig(
            api_key=resolved_api_key,
            agent_name=agent_name or env("LAYR_AGENT_NAME", "agent") or "agent",
            agent_version=agent_version
            or env("LAYR_AGENT_VERSION", "0.0.1")
            or "0.0.1",
            environment=environment
            or env("LAYR_ENVIRONMENT", "production")
            or "production",
            framework=framework or env("LAYR_FRAMEWORK", "custom") or "custom",
            model=model or env("LAYR_MODEL", "gpt-4o") or "gpt-4o",
            exporter=resolved_exporter,
            mode=mode or env("LAYR_MODE", "production") or "production",
        )
        self.agent_id = _resolve_agent_id(agent_id)
        self.chain_id = _resolve_chain_id(
            chain_id,
            agent_name=self.config.agent_name,
            environment=self.config.environment,
        )
        self._session: SessionState = new_session("sdk_init")
        self._lock = Lock()
        self._queue: "asyncio.Queue[LayrEvent]" = asyncio.Queue(maxsize=5000)
        self._batch_size = 100
        self._flush_interval = 5.0
        self._worker: Optional[asyncio.Task[None]] = None
        self._shutdown = False
        self._fail_silent = fail_silent
        self._raise_on_export_error = raise_on_export_error
        self._evidence_fail_closed = evidence_fail_closed
        self._on_delivery_failure = on_delivery_failure
        self._stats = DeliveryStats()
        self._overflow: List[LayrEvent] = []
        self._outbox_in_queue: set[str] = set()
        self._outbox_not_before = 0.0
        self._startup_events: List[LayrEvent] = []
        self._recording_gap = False
        self._queued: Dict[str, QueuedReview] = {}
        store_path = chain_store if chain_store else env("LAYR_CHAIN_STORE")
        self._store: Optional[ChainStore] = None
        if isinstance(store_path, str) and store_path.strip():
            self._store = ChainStore(store_path.strip(), self.chain_id)
        self._outbox: Union[MemoryOutbox, ChainStore] = (
            self._store if self._store is not None else MemoryOutbox()
        )
        self._anomaly_detection = anomaly_detection
        self._on_anomaly = on_anomaly
        self._baselines = Baselines(
            actions_per_hour=(baselines or {}).get("actions_per_hour", 50.0),
            tokens_per_session=(baselines or {}).get("tokens_per_session", 10000.0),
            cost_per_hour_usd=(baselines or {}).get("cost_per_hour_usd", 5.0),
            error_rate=(baselines or {}).get("error_rate", 0.02),
        )
        self._network_id = ""
        self._parent_agent_id = ""
        self._handoff_count = 0
        self._delegation_depth = 0
        self._worker_loop: Optional[asyncio.AbstractEventLoop] = None
        self._evidence_log = EvidenceLog()
        self.review_backend: ReviewBackend = review_backend or CallbackReviewBackend()
        self._retention_days = _optional_retention_days(retention_days)
        self._storage_region = _optional_region(storage_region)
        self._retention_immutable = retention_immutable
        self._exporter = self._make_exporter(
            otlp_endpoint=otlp_endpoint,
            datadog_api_key=datadog_api_key,
            datadog_site=datadog_site,
            grafana_endpoint=grafana_endpoint,
            grafana_token=grafana_token,
            endpoint=endpoint,
            raise_on_export_error=raise_on_export_error,
        )
        _log_exporter_choice(
            configured=self.config.exporter,
            mode=self.config.mode,
            api_key_from_env=env("LAYR_API_KEY") is not None,
            implicit_layr=implicit_layr,
        )
        if self._store is not None:
            self._resume_chain()
            self._load_queued_reviews()

    def _make_exporter(
        self,
        *,
        otlp_endpoint: Optional[str],
        datadog_api_key: Optional[str],
        datadog_site: Optional[str],
        grafana_endpoint: Optional[str],
        grafana_token: Optional[str],
        endpoint: Optional[str],
        raise_on_export_error: bool,
    ) -> BaseExporter:
        if self.config.mode == "local" or self.config.exporter == "local":
            return LocalExporter()
        if self.config.exporter == "otlp":
            return OTLPExporter(
                otlp_endpoint
                or env("LAYR_OTLP_ENDPOINT", "http://localhost:4318/v1/traces")
                or ""
            )
        if self.config.exporter == "datadog":
            return DatadogExporter(
                datadog_api_key or env("LAYR_DATADOG_API_KEY", "") or "",
                datadog_site
                or env("LAYR_DATADOG_SITE", "datadoghq.com")
                or "datadoghq.com",
            )
        if self.config.exporter == "grafana":
            return GrafanaExporter(
                grafana_endpoint
                or env("LAYR_GRAFANA_ENDPOINT", "http://localhost:3000")
                or "",
                grafana_token or env("LAYR_GRAFANA_TOKEN", "") or "",
            )
        return LayrCloudExporter(
            self.config.api_key,
            endpoint=endpoint,
            raise_on_export_error=raise_on_export_error,
        )

    async def _ensure_worker(self) -> None:
        loop = asyncio.get_running_loop()
        if self._worker_loop is not None and self._worker_loop is not loop:
            if self._worker is not None and not self._worker.done():
                raise ExportError("agent is already running on another event loop")
            self._detach_queue()
            self._worker = None
        self._worker_loop = loop
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._run_worker())

    async def _run_worker(self) -> None:
        while not self._shutdown:
            batch = await self._collect_batch(block=True)
            if not batch:
                continue
            try:
                await self._send_with_retry(batch)
            except ExportError as exc:
                self._note_failure(str(exc))
                return

    async def _collect_batch(self, *, block: bool) -> List[LayrEvent]:
        batch: List[LayrEvent] = []
        self._take_overflow(batch)
        if block and not batch:
            try:
                first = await asyncio.wait_for(
                    self._queue.get(), timeout=self._flush_interval
                )
                batch.append(first)
            except asyncio.TimeoutError:
                pass
        self._drain_queue_into(batch)
        self._take_outbox(batch)
        return batch

    def _take_overflow(self, batch: List[LayrEvent]) -> None:
        while self._overflow and len(batch) < self._batch_size:
            batch.append(self._overflow.pop(0))

    def _drain_queue_into(self, batch: List[LayrEvent]) -> None:
        while len(batch) < self._batch_size:
            try:
                batch.append(self._queue.get_nowait())
            except asyncio.QueueEmpty:
                return

    def _take_outbox(self, batch: List[LayrEvent]) -> None:
        if time.monotonic() < self._outbox_not_before:
            return
        for event in self._outbox.pending(self._batch_size):
            if len(batch) >= self._batch_size:
                return
            digest = event.evidence_hash
            if not digest or digest in self._outbox_in_queue:
                continue
            self._outbox_in_queue.add(digest)
            batch.append(event)

    def _detach_queue(self) -> None:
        while True:
            try:
                self._overflow.append(self._queue.get_nowait())
            except asyncio.QueueEmpty:
                break
        self._queue = asyncio.Queue(maxsize=self._queue.maxsize)

    async def _send_with_retry(self, events: List[LayrEvent]) -> None:
        if not events:
            return
        delay = 0.1
        last_exc: Optional[BaseException] = None
        for attempt in range(5):
            try:
                await self._export_once(events)
                return
            except Exception as exc:
                last_exc = exc
                self._stats.export_failures += 1
                if attempt == 4:
                    break
                await asyncio.sleep(delay)
                delay = min(delay * 2, 2.0)
        if last_exc is None:
            last_exc = ExportError("export failed")
        await self._finish_failure(events, last_exc)

    async def _export_once(self, events: Sequence[LayrEvent]) -> None:
        exporter = self._exporter
        if hasattr(exporter, "delivery_error"):
            setattr(exporter, "delivery_error", None)
        try:
            await exporter.export(events)
        except Exception as exc:
            raise ExportError(str(exc)) from exc
        error = getattr(exporter, "delivery_error", None)
        if isinstance(error, str) and error:
            raise ExportError(error)
        self._mark_exported(events)

    def _mark_exported(self, events: Sequence[LayrEvent]) -> None:
        hashes = [event.evidence_hash for event in events if event.evidence_hash]
        if hashes:
            self._outbox.mark_sent(hashes)
            for digest in hashes:
                self._outbox_in_queue.discard(digest)
        self._stats.exported += len(events)

    async def _finish_failure(self, events: Sequence[LayrEvent], exc: BaseException) -> None:
        message = str(exc)
        self._outbox_not_before = time.monotonic() + self._flush_interval
        evidence_events = [event for event in events if event.evidence_hash]
        plain_events = [event for event in events if not event.evidence_hash]
        for event in evidence_events:
            self._outbox_in_queue.discard(event.evidence_hash)
        kept = 0
        drop: List[LayrEvent] = []
        for event in evidence_events:
            if (
                self._evidence_fail_closed
                or event.evidence_kind == "gap"
                or self._recording_gap
            ):
                kept += 1
            else:
                drop.append(event)
        if kept:
            logger.error(
                "Layr kept %s evidence event(s) in the outbox after export failed: %s",
                kept,
                message,
            )
            self._note_failure(f"evidence export failed: {message}")
        if drop:
            self._outbox.discard([event.evidence_hash for event in drop])
            self._stats.dropped += len(drop)
            logger.error(
                "Layr dropped %s evidence event(s) after export failed: %s",
                len(drop),
                message,
            )
            self._note_failure(f"dropped {len(drop)} evidence event(s): {message}")
            await self._record_delivery_gap(drop, "export_exhausted")
        if plain_events and self._fail_silent and not self._raise_on_export_error:
            self._stats.dropped += len(plain_events)
            logger.error(
                "Layr dropped %s event(s) after export failed: %s",
                len(plain_events),
                message,
            )
            self._note_failure(
                f"dropped {len(plain_events)} event(s) after export failed: {message}"
            )
        elif plain_events:
            raise ExportError(message) from exc
        if self._raise_on_export_error and evidence_events:
            raise ExportError(message) from exc
        if (
            self.config.mode == "local"
            and evidence_events
            and self._evidence_fail_closed
            and not self._recording_gap
        ):
            raise ExportError(message) from exc

    def session_start(self, triggered_by: str) -> None:
        with self._lock:
            self._session = new_session(triggered_by)

    def session_end(self) -> None:
        with self._lock:
            self._session = new_session("session_end")

    def session(self, triggered_by: str) -> SessionContext:
        return SessionContext(self, triggered_by)

    async def track(
        self,
        action: str,
        target: str = "",
        intent: str = "",
        reasoning: str = "",
        confidence: float = 1.0,
        tools_considered: Optional[List[str]] = None,
        tools_used: Optional[List[str]] = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        latency_ms: int = 0,
        model: Optional[str] = None,
        success: bool = True,
        metadata: Optional[Mapping[str, object]] = None,
        prompt_version: str = "",
        timestamp: Optional[str] = None,
    ) -> LayrEvent:
        with self._lock:
            self._session.action_count += 1
            if not success:
                self._session.error_count += 1

            actions_per_hour = float(self._session.action_count)
            event = build_event(
                agent_id=self.agent_id,
                agent_name=self.config.agent_name,
                agent_version=self.config.agent_version,
                framework=self.config.framework,
                environment=self.config.environment,
                default_model=self.config.model,
                session=self._session,
                action_type=action,
                action_target=target,
                action_duration_ms=latency_ms,
                action_success=success,
                action_error="" if success else "action_failed",
                intent=intent,
                reasoning=reasoning,
                confidence=confidence,
                tools_considered=tools_considered,
                tools_used=tools_used,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                prompt_version=prompt_version,
                parent_agent_id=self._parent_agent_id,
                handoff_count=self._handoff_count,
                delegation_depth=self._delegation_depth,
                network_id=self._network_id,
                actions_per_hour=actions_per_hour,
                cost_per_hour_usd=self._session.total_cost,
                error_rate=(
                    self._session.error_count / max(self._session.action_count, 1)
                ),
                deviation_from_baseline=0.0,
                metadata=metadata,
                model=model,
                timestamp=timestamp,
            )
            event.deviation_from_baseline = compute_deviation(event, self._baselines)
            self._session.total_cost += event.estimated_cost_usd

        if (
            self._anomaly_detection
            and is_anomalous(event, self._baselines)
            and self._on_anomaly
        ):
            self._on_anomaly(event)

        self._persist_evidence_event(event)
        await self._deliver(event)
        return event

    async def _deliver(self, event: LayrEvent) -> None:
        await self._drain_startup()
        await self._deliver_one(event)

    async def _drain_startup(self) -> None:
        pending = self._startup_events
        if not pending:
            return
        self._startup_events = []
        for event in pending:
            await self._deliver_one(event)

    async def _deliver_one(self, event: LayrEvent) -> None:
        evidence = bool(event.evidence_hash)
        if self.config.mode == "local":
            if evidence and self._store is None:
                self._outbox.put(event)
            await self._export_local(event)
            return
        await self._ensure_worker()
        if evidence and self._store is None:
            self._outbox.put(event)
        try:
            self._queue.put_nowait(event)
        except asyncio.QueueFull:
            if evidence:
                self._stats.enqueued += 1
                logger.warning(
                    "Layr export queue is full; evidence %s is held in the outbox",
                    event.evidence_hash,
                )
                return
            if not self._fail_silent:
                raise ExportError("event queue is full")
            self._stats.dropped += 1
            self._note_failure("event queue is full")
            logger.error(
                "Layr dropped 1 event because the export queue is full (maxsize=%s)",
                self._queue.maxsize,
            )
            return
        if evidence:
            self._outbox_in_queue.add(event.evidence_hash)
        self._stats.enqueued += 1

    async def _export_local(self, event: LayrEvent) -> None:
        try:
            await self._export_once([event])
        except ExportError as exc:
            await self._finish_failure([event], exc)

    @property
    def evidence_log(self) -> EvidenceLog:
        """Hash chain of events recorded by this agent."""
        return self._evidence_log

    async def require_review(
        self,
        decision_id: str,
        action: str,
        summary: Optional[Dict[str, object]] = None,
        reviewer: str = "",
        timeout_s: float = 3600,
        on_timeout: str = "escalate",
        *,
        escalate_to: str = "",
        enforcement: str = "enforce",
        backend: Optional[ReviewBackend] = None,
        review_id: Optional[str] = None,
        reviewer_id: str = "",
        reviewer_id_source: str = "",
        reviewer_verification: str = "",
    ) -> ReviewDecision:
        """Pause a decision until a named human resolves it.

        Emits ``review_requested`` immediately, then one of ``review_approved``,
        ``review_overridden``, ``review_escalated``, or ``review_timed_out``.
        A timeout with ``on_timeout="escalate"`` emits both the timeout and the
        escalation. ``on_timeout="queue"`` records the timeout and keeps the
        review for ``resolve_queued_review``. ``enforcement="shadow"`` records
        the request and returns without waiting.

        ``reviewer_id``, ``reviewer_id_source``, and ``reviewer_verification``
        are stored in the hashed evidence when set. A reviewer id with no
        verification method is recorded as ``unverified``.

        Use ``require_review_sync`` from code that is not already async.
        """
        return await self._require_review(
            decision_id=decision_id,
            action=action,
            summary=summary,
            reviewer=reviewer,
            timeout_s=timeout_s,
            on_timeout=on_timeout,
            escalate_to=escalate_to,
            enforcement=enforcement,
            backend=backend,
            review_id=review_id,
            reviewer_id=reviewer_id,
            reviewer_id_source=reviewer_id_source,
            reviewer_verification=reviewer_verification,
        )

    def require_review_sync(
        self,
        decision_id: str,
        action: str,
        summary: Optional[Dict[str, object]] = None,
        reviewer: str = "",
        timeout_s: float = 3600,
        on_timeout: str = "escalate",
        *,
        escalate_to: str = "",
        enforcement: str = "enforce",
        backend: Optional[ReviewBackend] = None,
        review_id: Optional[str] = None,
        reviewer_id: str = "",
        reviewer_id_source: str = "",
        reviewer_verification: str = "",
    ) -> ReviewDecision:
        """Blocking wrapper around ``require_review`` for sync callers."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(
                self._require_review(
                    decision_id=decision_id,
                    action=action,
                    summary=summary,
                    reviewer=reviewer,
                    timeout_s=timeout_s,
                    on_timeout=on_timeout,
                    escalate_to=escalate_to,
                    enforcement=enforcement,
                    backend=backend,
                    review_id=review_id,
                    reviewer_id=reviewer_id,
                    reviewer_id_source=reviewer_id_source,
                    reviewer_verification=reviewer_verification,
                )
            )
        raise ReviewError(
            "require_review_sync() was called from a running event loop; await agent.require_review()"
        )

    async def human_review(
        self,
        decision_id: str,
        reviewer: str,
        outcome: str,
        reason: str = "",
        summary: Optional[Dict[str, object]] = None,
        reviewer_id: str = "",
        reviewer_id_source: str = "",
        reviewer_verification: str = "",
    ) -> LayrEvent:
        """Record an explicit approve or reject without pausing."""
        explicit = validate_explicit_outcome(outcome)
        if explicit == REJECTED and not reason.strip():
            raise ReviewError("rejected requires a non-empty reason")
        recorded = cast(RecordedOutcome, explicit)
        return await self._emit_evidence(
            action_type=action_for_outcome(recorded),
            evidence_kind=evidence_kind_for_outcome(recorded),
            decision_id=_require_text(decision_id, "decision_id"),
            outcome=explicit,
            reviewer=_require_text(reviewer, "reviewer"),
            reason=reason.strip(),
            summary=summary,
            intent="human_review",
            reviewer_id=reviewer_id,
            reviewer_id_source=reviewer_id_source,
            reviewer_verification=reviewer_verification,
        )

    async def override(
        self,
        decision_id: str,
        reviewer: str,
        from_action: str,
        to_action: str,
        reason: str,
        summary: Optional[Dict[str, object]] = None,
        reviewer_id: str = "",
        reviewer_id_source: str = "",
        reviewer_verification: str = "",
    ) -> LayrEvent:
        """Record a named human replacing one action with another."""
        if not reason.strip():
            raise ReviewError("override requires a non-empty reason")
        return await self._emit_evidence(
            action_type="review_overridden",
            evidence_kind="override",
            decision_id=_require_text(decision_id, "decision_id"),
            outcome=OVERRIDDEN,
            reviewer=_require_text(reviewer, "reviewer"),
            reason=reason.strip(),
            summary=summary,
            intent=_require_text(to_action, "to_action"),
            extra={
                "from_action": _require_text(from_action, "from_action"),
                "to_action": _require_text(to_action, "to_action"),
            },
            reviewer_id=reviewer_id,
            reviewer_id_source=reviewer_id_source,
            reviewer_verification=reviewer_verification,
        )

    async def escalate(
        self,
        decision_id: str,
        from_reviewer: str,
        to_reviewer: str,
        reason: str,
        summary: Optional[Dict[str, object]] = None,
        reviewer_id: str = "",
        reviewer_id_source: str = "",
        reviewer_verification: str = "",
    ) -> LayrEvent:
        """Record a handoff from one named reviewer to another."""
        if not reason.strip():
            raise ReviewError("escalation requires a non-empty reason")
        source = _require_text(from_reviewer, "from_reviewer")
        target = _require_text(to_reviewer, "to_reviewer")
        return await self._emit_evidence(
            action_type="review_escalated",
            evidence_kind="escalation",
            decision_id=_require_text(decision_id, "decision_id"),
            outcome=ESCALATED,
            reviewer=source,
            reason=reason.strip(),
            summary=summary,
            intent="escalate",
            extra={"from_reviewer": source, "to_reviewer": target},
            reviewer_id=reviewer_id,
            reviewer_id_source=reviewer_id_source,
            reviewer_verification=reviewer_verification,
        )

    async def configure_retention(
        self,
        days: Optional[int] = None,
        region: Optional[str] = None,
        immutable: Optional[bool] = None,
    ) -> LayrEvent:
        """Store an optional customer retention setting and record it on the chain.

        Only values passed here are kept. Later review events include the
        settings that have been set. Unset settings are omitted.
        """
        if days is not None:
            self._retention_days = _optional_retention_days(days, ReviewError)
        if region is not None:
            self._storage_region = _optional_region(region, ReviewError)
        if immutable is not None:
            self._retention_immutable = immutable
        return await self._emit_evidence(
            action_type="retention_configured",
            evidence_kind="retention",
            decision_id="retention",
            outcome="configured",
            reviewer="",
            reason="",
            intent="configure_retention",
        )

    async def _require_review(
        self,
        *,
        decision_id: str,
        action: str,
        summary: Optional[Dict[str, object]],
        reviewer: str,
        timeout_s: float,
        on_timeout: str,
        escalate_to: str,
        enforcement: str,
        backend: Optional[ReviewBackend],
        review_id: Optional[str],
        reviewer_id: str,
        reviewer_id_source: str,
        reviewer_verification: str,
    ) -> ReviewDecision:
        decision_key = _require_text(decision_id, "decision_id")
        action_name = _require_text(action, "action")
        reviewer_name = _require_text(reviewer, "reviewer")
        timeout_action = validate_timeout_action(on_timeout)
        mode = validate_enforcement(enforcement)
        timeout_value = _timeout_seconds(timeout_s)
        if summary is not None and not isinstance(summary, dict):
            raise ReviewError("summary must be an object")
        review_key = (
            review_id.strip()
            if isinstance(review_id, str) and review_id.strip()
            else generate_id()
        )
        started = time.monotonic()
        common = {
            "action": action_name,
            "review_id": review_key,
            "timeout_s": timeout_value,
            "on_timeout": timeout_action,
            "enforcement": mode,
            "escalate_to": escalate_to,
        }
        requested = await self._emit_evidence(
            action_type="review_requested",
            evidence_kind="human_review",
            decision_id=decision_key,
            outcome="requested",
            reviewer=reviewer_name,
            reason="",
            summary=summary,
            intent=action_name,
            extra={**common, "review_latency_ms": 0},
            reviewer_id=reviewer_id,
            reviewer_id_source=reviewer_id_source,
            reviewer_verification=reviewer_verification,
        )
        events = [requested]
        if mode == "shadow":
            return decision_from_events(
                outcome=SHADOW,
                reviewer=reviewer_name,
                reason="",
                decision_id=decision_key,
                review_id=review_key,
                events=events,
            )

        active = backend or self.review_backend
        request = ReviewRequest(
            review_id=review_key,
            decision_id=decision_key,
            action=action_name,
            summary=dict(summary or {}),
            reviewer=reviewer_name,
            timeout_s=float(timeout_value),
            on_timeout=timeout_action,
            agent_id=self.agent_id,
            agent_name=self.config.agent_name,
            requested_at=requested.timestamp,
            evidence_hash=requested.evidence_hash,
            escalate_to=escalate_to,
            reviewer_id=reviewer_id,
            reviewer_id_source=reviewer_id_source,
            reviewer_verification=reviewer_verification,
            chain_id=self.chain_id,
        )
        try:
            await active.open_review(request)
            resolution = await active.wait_for_resolution(
                review_key, float(timeout_value)
            )
        except Exception:
            active.discard(review_key)
            raise
        active.discard(review_key)

        latency_ms = max(0, int((time.monotonic() - started) * 1000))
        if resolution is None:
            return await self._timeout_decision(
                decision_id=decision_key,
                action=action_name,
                summary=summary,
                reviewer=reviewer_name,
                timeout_action=timeout_action,
                timeout_s=timeout_value,
                escalate_to=escalate_to,
                mode=mode,
                review_id=review_key,
                requested_at=requested.timestamp,
                latency_ms=latency_ms,
                events=events,
                reviewer_id=reviewer_id,
                reviewer_id_source=reviewer_id_source,
                reviewer_verification=reviewer_verification,
            )

        outcome = resolution.outcome
        extra: Dict[str, object] = {
            **common,
            "requested_at": requested.timestamp,
            "review_latency_ms": latency_ms,
            "from_action": action_name,
        }
        to_action = ""
        to_reviewer = ""
        if outcome == "overridden":
            to_action = resolution.to_action
            extra["to_action"] = to_action
        elif outcome == "escalated":
            to_reviewer = resolution.to_reviewer or escalate_to
            extra["from_reviewer"] = reviewer_name
            extra["to_reviewer"] = to_reviewer
        elif outcome == "approved":
            pass
        else:
            _assert_never(outcome)
        event = await self._emit_evidence(
            action_type=action_for_outcome(outcome),
            evidence_kind=evidence_kind_for_outcome(outcome),
            decision_id=decision_key,
            outcome=outcome,
            reviewer=resolution.reviewer,
            reason=resolution.reason,
            summary=summary,
            intent=action_name,
            extra=extra,
            reviewer_id=resolution.reviewer_id,
            reviewer_id_source=resolution.reviewer_id_source,
            reviewer_verification=resolution.reviewer_verification,
            callback_authenticated=resolution.callback_authenticated,
        )
        events.append(event)
        return decision_from_events(
            outcome=outcome,
            reviewer=resolution.reviewer,
            reason=resolution.reason,
            decision_id=decision_key,
            review_id=review_key,
            events=events,
            to_action=to_action,
            to_reviewer=to_reviewer,
        )

    async def _timeout_decision(
        self,
        *,
        decision_id: str,
        action: str,
        summary: Optional[Dict[str, object]],
        reviewer: str,
        timeout_action: TimeoutAction,
        timeout_s: Union[int, float],
        escalate_to: str,
        mode: EnforcementMode,
        review_id: str,
        requested_at: str,
        latency_ms: int,
        events: List[LayrEvent],
        reviewer_id: str = "",
        reviewer_id_source: str = "",
        reviewer_verification: str = "",
    ) -> ReviewDecision:
        timeout_reason = f"review timed out after {timeout_s}s ({timeout_action})"
        base_extra: Dict[str, object] = {
            "action": action,
            "review_id": review_id,
            "timeout_s": timeout_s,
            "on_timeout": timeout_action,
            "enforcement": mode,
            "escalate_to": escalate_to,
            "requested_at": requested_at,
            "review_latency_ms": latency_ms,
        }
        if timeout_action == "queue":
            base_extra["queued"] = True
        timed_out = await self._emit_evidence(
            action_type="review_timed_out",
            evidence_kind="human_review",
            decision_id=decision_id,
            outcome=TIMED_OUT,
            reviewer=reviewer,
            reason=timeout_reason,
            summary=summary,
            success=False,
            intent=action,
            automatic=True,
            extra=base_extra,
            reviewer_id=reviewer_id,
            reviewer_id_source=reviewer_id_source,
            reviewer_verification=reviewer_verification,
        )
        events.append(timed_out)
        if timeout_action == "queue":
            self._remember_queued_review(
                QueuedReview(
                    review_id=review_id,
                    decision_id=decision_id,
                    action=action,
                    reviewer=reviewer,
                    summary=dict(summary or {}),
                    requested_at=requested_at,
                    queued_at=timed_out.timestamp,
                    request_evidence_hash=timed_out.evidence_hash,
                    timeout_s=float(timeout_s),
                    escalate_to=escalate_to,
                    agent_id=self.agent_id,
                    chain_id=self.chain_id,
                    reviewer_id=reviewer_id,
                    reviewer_id_source=reviewer_id_source,
                    reviewer_verification=reviewer_verification,
                )
            )
        if timeout_action == "escalate":
            escalate_reason = f"review timed out after {timeout_s}s and was escalated"
            escalated = await self._emit_evidence(
                action_type="review_escalated",
                evidence_kind="escalation",
                decision_id=decision_id,
                outcome=ESCALATED,
                reviewer=reviewer,
                reason=escalate_reason,
                summary=summary,
                intent=action,
                automatic=True,
                extra={
                    **base_extra,
                    "from_reviewer": reviewer,
                    "to_reviewer": escalate_to,
                },
                reviewer_id=reviewer_id,
                reviewer_id_source=reviewer_id_source,
                reviewer_verification=reviewer_verification,
            )
            events.append(escalated)
            return decision_from_events(
                outcome=ESCALATED,
                reviewer=reviewer,
                reason=escalate_reason,
                decision_id=decision_id,
                review_id=review_id,
                events=events,
                timeout_action="escalate",
                to_reviewer=escalate_to,
            )
        if timeout_action == "deny" or timeout_action == "queue":
            return decision_from_events(
                outcome=TIMED_OUT,
                reviewer=reviewer,
                reason=timeout_reason,
                decision_id=decision_id,
                review_id=review_id,
                events=events,
                timeout_action=timeout_action,
            )
        _assert_never(timeout_action)

    def _retention_metadata(self) -> Dict[str, object]:
        fields: Dict[str, object] = {}
        if self._retention_days is not None:
            fields["retention_days"] = self._retention_days
        if self._storage_region is not None:
            fields["storage_region"] = self._storage_region
        if self._retention_immutable is not None:
            fields["retention_immutable"] = self._retention_immutable
        return fields

    async def _emit_evidence(
        self,
        *,
        action_type: str,
        evidence_kind: str,
        decision_id: str,
        outcome: str,
        reviewer: str,
        reason: str,
        summary: Optional[Dict[str, object]] = None,
        success: bool = True,
        intent: str = "",
        automatic: bool = False,
        extra: Optional[Dict[str, object]] = None,
        reviewer_id: str = "",
        reviewer_id_source: str = "",
        reviewer_verification: str = "",
        callback_authenticated: Optional[bool] = None,
    ) -> LayrEvent:
        if summary is None:
            summary_value: Dict[str, object] = {}
        elif isinstance(summary, dict):
            summary_value = dict(summary)
        else:
            raise ReviewError("summary must be an object")
        timestamp = utc_now_iso()
        with self._lock:
            session_id = self._session.session_id
        payload: Dict[str, object] = {}
        if extra:
            payload.update(extra)
        payload.update(
            {
                "action_type": action_type,
                "evidence_kind": evidence_kind,
                "decision_id": decision_id,
                "outcome": outcome,
                "reviewer": reviewer,
                "reason": reason,
                "agent_id": self.agent_id,
                "agent_name": self.config.agent_name,
                "session_id": session_id,
                "summary": summary_value,
                "timestamp": timestamp,
                "automatic": automatic,
                "chain_id": self.chain_id,
            }
        )
        payload.update(
            reviewer_evidence(
                reviewer_id=reviewer_id,
                reviewer_id_source=reviewer_id_source,
                reviewer_verification=reviewer_verification,
                callback_authenticated=callback_authenticated,
            )
        )
        payload.update(self._retention_metadata())
        try:
            record = self._evidence_log.append(payload, timestamp)
        except EvidenceError as exc:
            raise ReviewError(str(exc)) from exc
        metadata: Dict[str, object] = dict(record.payload)
        metadata["prev_hash"] = record.prev_hash
        metadata["evidence_hash"] = record.evidence_hash
        metadata["decided_at"] = timestamp
        metadata["evidence_payload"] = record.payload
        return await self.track(
            action=action_type,
            target=decision_id,
            intent=intent or action_type,
            reasoning=reason,
            success=success,
            metadata=metadata,
            timestamp=timestamp,
        )

    @property
    def delivery_stats(self) -> DeliveryStats:
        """Export counters, including evidence still sitting in the outbox."""
        return DeliveryStats(
            enqueued=self._stats.enqueued,
            exported=self._stats.exported,
            dropped=self._stats.dropped,
            export_failures=self._stats.export_failures,
            outbox_pending=len(self._outbox),
            gaps_recorded=self._stats.gaps_recorded,
            last_error=self._stats.last_error,
        )

    def queued_reviews(self) -> List[QueuedReview]:
        """Reviews retained after ``on_timeout="queue"``."""
        with self._lock:
            return list(self._queued.values())

    async def resolve_queued_review(
        self, review_id: str, resolution: ReviewResolution
    ) -> ReviewDecision:
        """Record a later human decision for a review that was queued on timeout.

        The original call still returned ``timed_out``. This appends the human
        outcome to the same hash chain and removes the review from the queue.
        """
        if not isinstance(resolution, ReviewResolution):
            raise ReviewError("resolution must be a ReviewResolution")
        item = self._take_queued_review(review_id)
        if item is None:
            raise ReviewError(f"unknown queued review: {review_id}")
        outcome = resolution.outcome
        extra: Dict[str, object] = {
            "action": item.action,
            "review_id": item.review_id,
            "queued": True,
            "resolved_after_timeout": True,
            "requested_at": item.requested_at,
            "on_timeout": "queue",
            "timeout_s": item.timeout_s,
            "escalate_to": item.escalate_to,
            "from_action": item.action,
        }
        to_action = ""
        to_reviewer = ""
        if outcome == "overridden":
            to_action = resolution.to_action
            extra["to_action"] = to_action
        elif outcome == "escalated":
            to_reviewer = resolution.to_reviewer or item.escalate_to
            extra["from_reviewer"] = item.reviewer
            extra["to_reviewer"] = to_reviewer
        elif outcome == "approved":
            pass
        else:
            _assert_never(outcome)
        try:
            event = await self._emit_evidence(
                action_type=action_for_outcome(outcome),
                evidence_kind=evidence_kind_for_outcome(outcome),
                decision_id=item.decision_id,
                outcome=outcome,
                reviewer=resolution.reviewer,
                reason=resolution.reason,
                summary=item.summary,
                intent=item.action,
                extra=extra,
                reviewer_id=resolution.reviewer_id,
                reviewer_id_source=resolution.reviewer_id_source,
                reviewer_verification=resolution.reviewer_verification,
                callback_authenticated=resolution.callback_authenticated,
            )
        except Exception:
            self._remember_queued_review(item)
            raise
        return decision_from_events(
            outcome=outcome,
            reviewer=resolution.reviewer,
            reason=resolution.reason,
            decision_id=item.decision_id,
            review_id=item.review_id,
            events=[event],
            to_action=to_action,
            to_reviewer=to_reviewer,
        )

    async def flush(self) -> None:
        await self._drain_startup()
        attempted: set[str] = set()
        while True:
            self._outbox_not_before = 0.0
            batch: List[LayrEvent] = []
            self._take_overflow(batch)
            self._drain_queue_into(batch)
            self._take_outbox(batch)
            fresh: List[LayrEvent] = []
            for event in batch:
                digest = event.evidence_hash
                if digest and digest in attempted:
                    self._outbox_in_queue.discard(digest)
                    continue
                if digest:
                    attempted.add(digest)
                fresh.append(event)
            if not fresh:
                return
            await self._send_with_retry(fresh)

    async def aclose(self) -> None:
        self._shutdown = True
        try:
            await self.flush()
        finally:
            await self._exporter.close()
            await self.review_backend.aclose()
            if self._store is not None:
                self._store.close()
                self._store = None
                self._outbox = MemoryOutbox()


    def _note_failure(self, message: str) -> None:
        self._stats.last_error = message
        callback = self._on_delivery_failure
        if callback is None:
            return
        try:
            callback(message)
        except Exception:
            logger.exception("on_delivery_failure callback failed")

    def _persist_evidence_event(self, event: LayrEvent) -> None:
        if not event.evidence_hash or self._store is None:
            return
        record = _record_from_event(event)
        try:
            self._store.append_evidence(record, event)
        except Exception as exc:
            _rollback_hash(self._evidence_log, event.evidence_hash)
            raise ExportError(f"evidence could not be stored: {exc}") from exc

    def _resume_chain(self) -> None:
        if self._store is None:
            return
        resume = self._store.inspect()
        self._evidence_log = EvidenceLog(tip=resume.tip, next_index=resume.next_index)
        if resume.gap is not None:
            self._install_gap(resume.gap)

    def _install_gap(self, gap: ChainGap) -> None:
        timestamp = utc_now_iso()
        payload = _gap_payload(
            gap,
            timestamp=timestamp,
            agent_id=self.agent_id,
            agent_name=self.config.agent_name,
            session_id=self._session.session_id,
            chain_id=self.chain_id,
            dropped_hashes=[],
        )
        try:
            record = self._evidence_log.append(payload, timestamp)
        except EvidenceError as exc:
            raise ConfigurationError(f"could not record chain gap: {exc}") from exc
        event = self._event_for_evidence(
            record,
            action_type="chain_gap",
            success=False,
            intent="chain_gap",
            target="chain_gap",
        )
        try:
            if self._store is None:
                self._outbox.put(event)
            else:
                self._store.commit_gap(
                    record,
                    event,
                    quarantine_from=gap.quarantine_from,
                    quarantine_reason=gap.reason,
                )
        except Exception as exc:
            _rollback_hash(self._evidence_log, record.evidence_hash)
            raise ConfigurationError(f"could not record chain gap: {exc}") from exc
        self._startup_events.append(event)
        self._stats.gaps_recorded += 1
        logger.error(
            "Layr recorded a chain gap (%s) at index %s: expected_tip=%s found_tip=%s",
            gap.reason,
            record.index,
            gap.expected_tip,
            gap.found_tip,
        )

    async def _record_delivery_gap(self, events: Sequence[LayrEvent], reason: str) -> None:
        if self._recording_gap:
            return
        self._recording_gap = True
        try:
            hashes = [event.evidence_hash for event in events if event.evidence_hash]
            gap = ChainGap(
                reason=reason,
                expected_tip=self._evidence_log.tip,
                found_tip=self._evidence_log.tip,
                broken_index=self._evidence_log.next_index,
                dropped_count=len(events),
                quarantine_from=None,
            )
            await self._emit_evidence(
                action_type="chain_gap",
                evidence_kind="gap",
                decision_id="chain_gap",
                outcome="gap",
                reviewer="",
                reason=reason,
                success=False,
                intent="chain_gap",
                automatic=True,
                extra=_gap_fields(gap, dropped_hashes=hashes),
            )
            self._stats.gaps_recorded += 1
        except Exception:
            logger.exception("Layr could not record a chain gap")
        finally:
            self._recording_gap = False

    def _event_for_evidence(
        self,
        record: EvidenceRecord,
        *,
        action_type: str,
        success: bool,
        intent: str,
        target: str,
    ) -> LayrEvent:
        metadata: Dict[str, object] = dict(record.payload)
        metadata["prev_hash"] = record.prev_hash
        metadata["evidence_hash"] = record.evidence_hash
        metadata["decided_at"] = record.timestamp
        metadata["evidence_payload"] = dict(record.payload)
        with self._lock:
            session = self._session
            actions_per_hour = float(session.action_count)
            parent = self._parent_agent_id
            handoff = self._handoff_count
            depth = self._delegation_depth
            network = self._network_id
            cost = self._session.total_cost
            error_rate = session.error_count / max(session.action_count, 1)
        return build_event(
            agent_id=self.agent_id,
            agent_name=self.config.agent_name,
            agent_version=self.config.agent_version,
            framework=self.config.framework,
            environment=self.config.environment,
            default_model=self.config.model,
            session=session,
            action_type=action_type,
            action_target=target,
            action_duration_ms=0,
            action_success=success,
            action_error="" if success else "chain_gap",
            intent=intent,
            reasoning=str(record.payload.get("reason", "")),
            confidence=1.0,
            tools_considered=None,
            tools_used=None,
            input_tokens=0,
            output_tokens=0,
            prompt_version="",
            parent_agent_id=parent,
            handoff_count=handoff,
            delegation_depth=depth,
            network_id=network,
            actions_per_hour=actions_per_hour,
            cost_per_hour_usd=cost,
            error_rate=error_rate,
            deviation_from_baseline=0.0,
            metadata=metadata,
            model=None,
            timestamp=record.timestamp,
        )

    def _remember_queued_review(self, item: QueuedReview) -> None:
        with self._lock:
            self._queued[item.review_id] = item
        if self._store is not None:
            self._store.save_queued(
                item.review_id,
                item.queued_at,
                json.dumps(item.to_dict(), sort_keys=True, separators=(",", ":")),
            )

    def _take_queued_review(self, review_id: str) -> Optional[QueuedReview]:
        with self._lock:
            item = self._queued.pop(review_id, None)
        if item is None:
            return None
        if self._store is not None:
            self._store.delete_queued(review_id)
        return item

    def _load_queued_reviews(self) -> None:
        if self._store is None:
            return
        for raw in self._store.load_queued():
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                item = QueuedReview.from_dict(parsed)
                self._queued[item.review_id] = item


def _optional_retention_days(
    days: Optional[int], error: type[Exception] = ConfigurationError
) -> Optional[int]:
    if days is None:
        return None
    if isinstance(days, bool) or not isinstance(days, int) or days < 0:
        raise error("retention days must be a non-negative integer")
    return days


def _optional_region(
    region: Optional[str], error: type[Exception] = ConfigurationError
) -> Optional[str]:
    if region is None:
        return None
    if not isinstance(region, str):
        raise error("storage region must be a string")
    return region


def _resolve_agent_id(explicit: Optional[str]) -> str:
    chosen = explicit.strip() if isinstance(explicit, str) else ""
    if not chosen:
        from_env = env("LAYR_AGENT_ID")
        chosen = from_env.strip() if isinstance(from_env, str) else ""
    if not chosen:
        return generate_id()
    return chosen


def _resolve_chain_id(
    explicit: Optional[str], *, agent_name: str, environment: str
) -> str:
    chosen = explicit.strip() if isinstance(explicit, str) else ""
    if not chosen:
        from_env = env("LAYR_CHAIN_ID")
        chosen = from_env.strip() if isinstance(from_env, str) else ""
    if chosen:
        return chosen
    return f"{agent_name}/{environment}"


def _rollback_hash(log: EvidenceLog, evidence_hash: str) -> None:
    current = log.records()
    if current and current[-1].evidence_hash == evidence_hash:
        log.rollback_last()


def _record_from_event(event: LayrEvent) -> EvidenceRecord:
    payload = event.metadata.get("evidence_payload")
    if not isinstance(payload, dict):
        raise ExportError("evidence event is missing evidence_payload")
    index = payload.get("evidence_index")
    if isinstance(index, bool) or not isinstance(index, int):
        raise ExportError("evidence event is missing evidence_index")
    return EvidenceRecord(
        index=index,
        timestamp=event.timestamp,
        prev_hash=event.prev_hash,
        evidence_hash=event.evidence_hash,
        payload=dict(payload),
    )


def _gap_fields(gap: ChainGap, *, dropped_hashes: Sequence[str]) -> Dict[str, object]:
    return {
        "gap_reason": gap.reason,
        "expected_tip": gap.expected_tip,
        "found_tip": gap.found_tip,
        "broken_index": gap.broken_index,
        "dropped_count": gap.dropped_count,
        "dropped_hashes": list(dropped_hashes),
    }


def _gap_payload(
    gap: ChainGap,
    *,
    timestamp: str,
    agent_id: str,
    agent_name: str,
    session_id: str,
    chain_id: str,
    dropped_hashes: Sequence[str],
) -> Dict[str, object]:
    payload: Dict[str, object] = {
        "action_type": "chain_gap",
        "evidence_kind": "gap",
        "decision_id": "chain_gap",
        "outcome": "gap",
        "reviewer": "",
        "reason": gap.reason,
        "agent_id": agent_id,
        "agent_name": agent_name,
        "session_id": session_id,
        "summary": {},
        "timestamp": timestamp,
        "automatic": True,
        "chain_id": chain_id,
    }
    payload.update(_gap_fields(gap, dropped_hashes=dropped_hashes))
    return payload


def _resolve_exporter(explicit: Optional[str]) -> tuple[str, bool]:
    """Return ``(exporter, implicit_layr)``.

    Precedence is the ``exporter`` argument, then ``LAYR_EXPORTER``, then
    ``layr`` when ``LAYR_API_KEY`` is set, otherwise ``otlp``. ``mode="local"``
    still forces the local exporter later.
    """
    if explicit:
        return explicit, False
    from_env = env("LAYR_EXPORTER")
    if from_env:
        return from_env, False
    if env("LAYR_API_KEY"):
        return "layr", True
    return "otlp", False


def _timeout_seconds(value: float) -> Union[int, float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ReviewError("timeout_s must be a non-negative number")
    if isinstance(value, int):
        if value < 0:
            raise ReviewError("timeout_s must be a non-negative number")
        return value
    if value < 0 or value != value or value == float("inf") or value == float("-inf"):
        raise ReviewError("timeout_s must be a non-negative number")
    return float(value)


class AgentNetwork:
    def __init__(self, api_key: str) -> None:
        self.network_id = generate_id()
        self.api_key = api_key

    def agent(self, name: str) -> Agent:
        a = Agent(api_key=self.api_key, agent_name=name)
        a._network_id = self.network_id
        return a

    async def track_handoff(
        self,
        from_agent: Agent,
        to_agent: Agent,
        task: str,
        context: Optional[Dict[str, object]] = None,
    ) -> None:
        to_agent._parent_agent_id = from_agent.agent_id
        to_agent._handoff_count += 1
        to_agent._delegation_depth += 1
        await from_agent.track(
            action="handoff",
            target=to_agent.config.agent_name,
            intent=task,
            reasoning="delegated_task",
            metadata=context or {},
        )
