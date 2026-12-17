"""Evidence delivery, chain identity, reviewer identity, and signed callbacks."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from typing import List

import pytest

from layr import ReviewError
from layr.agent import Agent
from layr.evidence import GENESIS_HASH, verify_evidence_chain, verify_events
from layr.exceptions import ExportError
from layr.exporters.base import BaseExporter
from layr.review import (
    CallbackReviewBackend,
    ReviewRequest,
    ReviewResolution,
    WebhookReviewBackend,
    sign_payload,
)
from layr.schema import LayrEvent
from layr.utils import utc_now_iso


def _agent(**kwargs: object) -> Agent:
    config: dict[str, object] = {
        "api_key": "k",
        "exporter": "local",
        "mode": "local",
        "agent_name": "refund-agent",
        "environment": "production",
    }
    config.update(kwargs)
    return Agent(**config)  # type: ignore[arg-type]


def _approve(request: ReviewRequest) -> ReviewResolution:
    return ReviewResolution(
        outcome="approved",
        reviewer=request.reviewer,
        reason="checked",
        reviewer_id=request.reviewer_id,
        reviewer_id_source=request.reviewer_id_source,
        reviewer_verification=request.reviewer_verification,
    )


class BoomExporter(BaseExporter):
    def __init__(self) -> None:
        self.calls = 0

    async def export(self, events: List[LayrEvent]) -> None:
        self.calls += 1
        raise RuntimeError("export down")


class CaptureExporter(BaseExporter):
    def __init__(self) -> None:
        self.events: List[LayrEvent] = []

    async def export(self, events: List[LayrEvent]) -> None:
        self.events.extend(list(events))


async def _no_sleep(_delay: float) -> None:
    return None


def _hold_worker(agent: Agent) -> asyncio.Task[None]:
    agent._worker_loop = asyncio.get_running_loop()
    task: asyncio.Task[None] = asyncio.create_task(asyncio.Event().wait())
    agent._worker = task
    return task


async def _stop_worker(task: asyncio.Task[None]) -> None:
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_full_queue_holds_evidence_and_counts_telemetry_drops(
    caplog: pytest.LogCaptureFixture,
) -> None:
    agent = _agent(mode="production", exporter="local", fail_silent=True)
    worker = _hold_worker(agent)
    agent._queue = asyncio.Queue(maxsize=1)
    await agent.track(action="filler")
    with caplog.at_level("ERROR", logger="layr.agent"):
        dropped = await agent.track(action="dropped")
    assert dropped.action_type == "dropped"
    assert agent.delivery_stats.dropped == 1
    assert "export queue is full" in caplog.text

    noted: List[str] = []
    agent._on_delivery_failure = noted.append
    await agent.track(action="dropped-again")
    assert noted

    decision = await agent.require_review(
        decision_id="loan_full",
        action="approve_loan",
        reviewer="ava@example.com",
        timeout_s=0,
        on_timeout="deny",
    )
    assert decision.outcome == "timed_out"
    assert agent.delivery_stats.dropped == 2
    assert agent.delivery_stats.outbox_pending == 2
    assert agent.evidence_log.verify().ok
    await _stop_worker(worker)
    await agent.aclose()


@pytest.mark.asyncio
async def test_queue_full_still_raises_when_not_silent() -> None:
    agent = _agent(mode="production", exporter="local", fail_silent=False)
    worker = _hold_worker(agent)
    agent._queue = asyncio.Queue(maxsize=1)
    await agent.track(action="filler")
    with pytest.raises(ExportError, match="queue is full"):
        await agent.track(action="again")
    await _stop_worker(worker)
    await agent.aclose()


@pytest.mark.asyncio
async def test_export_failure_keeps_evidence_and_reports_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    notes: List[str] = []
    agent = _agent(
        mode="production",
        exporter="local",
        evidence_fail_closed=True,
        on_delivery_failure=notes.append,
    )
    agent._exporter = BoomExporter()
    worker = _hold_worker(agent)
    decision = await agent.require_review(
        decision_id="loan_keep",
        action="approve_loan",
        reviewer="ava@example.com",
        backend=CallbackReviewBackend(_approve),
    )
    await agent.flush()
    stats = agent.delivery_stats
    assert stats.dropped == 0
    assert stats.outbox_pending == 2
    assert stats.export_failures >= 5
    assert "export down" in stats.last_error
    assert notes
    assert decision.evidence_hash
    assert agent.evidence_log.verify().ok
    await _stop_worker(worker)
    await agent.aclose()


@pytest.mark.asyncio
async def test_giving_up_on_evidence_records_a_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    agent = _agent(
        mode="production",
        exporter="local",
        evidence_fail_closed=False,
    )
    agent._exporter = BoomExporter()
    worker = _hold_worker(agent)
    await agent.require_review(
        decision_id="loan_gap",
        action="approve_loan",
        reviewer="ava@example.com",
        backend=CallbackReviewBackend(_approve),
    )
    await agent.flush()
    stats = agent.delivery_stats
    assert stats.dropped == 2
    assert stats.gaps_recorded == 1
    assert stats.outbox_pending == 1
    check = agent.evidence_log.verify()
    assert check.ok
    assert check.gaps == 1
    gap = agent.evidence_log.records()[-1]
    assert gap.payload["evidence_kind"] == "gap"
    assert gap.payload["gap_reason"] == "export_exhausted"
    assert gap.payload["dropped_count"] == 2
    dropped = gap.payload["dropped_hashes"]
    assert isinstance(dropped, list)
    assert len(dropped) == 2
    await _stop_worker(worker)
    await agent.aclose()


@pytest.mark.asyncio
async def test_chain_id_is_stable_and_agent_id_can_be_pinned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = _agent()
    second = _agent()
    assert first.agent_id != second.agent_id
    assert first.chain_id == second.chain_id == "refund-agent/production"
    pinned = _agent(agent_id="agent_fixed", chain_id="org/refund/production")
    assert pinned.agent_id == "agent_fixed"
    assert pinned.chain_id == "org/refund/production"
    monkeypatch.setenv("LAYR_AGENT_ID", "from-env")
    monkeypatch.setenv("LAYR_CHAIN_ID", "env-chain")
    from_env = _agent()
    assert from_env.agent_id == "from-env"
    assert from_env.chain_id == "env-chain"

    decision = await pinned.require_review(
        decision_id="loan_id",
        action="approve_loan",
        reviewer="ava@example.com",
        backend=CallbackReviewBackend(_approve),
    )
    approved = decision.events[-1]
    assert approved.chain_id == "org/refund/production"
    assert approved.metadata["chain_id"] == "org/refund/production"
    assert approved.metadata["evidence_payload"]["chain_id"] == "org/refund/production"  # type: ignore[index]
    assert "chain_id" not in (await pinned.track(action="send_email")).to_dict()
    raw = json.loads(json.dumps([event.to_dict() for event in decision.events]))
    raw[-1]["metadata"]["chain_id"] = "other"
    raw[-1]["metadata"]["evidence_payload"]["chain_id"] = "other"
    raw[-1]["chain_id"] = "other"
    assert not verify_events(raw).ok
    await first.aclose()
    await second.aclose()
    await pinned.aclose()
    await from_env.aclose()


@pytest.mark.asyncio
async def test_chain_store_resumes_the_tip(tmp_path: pytest.TempPathFactory) -> None:
    path = tmp_path / "chain.db"  # type: ignore[operator]
    agent = _agent(
        chain_store=str(path),
        chain_id="refund-agent/production",
        agent_id="stable-agent",
    )
    first = await agent.require_review(
        decision_id="loan_resume",
        action="approve_loan",
        reviewer="ava@example.com",
        backend=CallbackReviewBackend(_approve),
    )
    tip = agent.evidence_log.tip
    last_index = first.events[-1].metadata["evidence_index"]
    assert (path.stat().st_mode & 0o777) == 0o600
    await agent.aclose()

    resumed = _agent(
        chain_store=str(path),
        chain_id="refund-agent/production",
        agent_id="stable-agent",
    )
    assert resumed.agent_id == "stable-agent"
    assert resumed.evidence_log.tip == tip
    assert len(resumed.evidence_log) == 0
    second = await resumed.require_review(
        decision_id="loan_resume_2",
        action="approve_loan",
        reviewer="ava@example.com",
        backend=CallbackReviewBackend(_approve),
    )
    assert second.events[0].prev_hash == tip
    assert second.events[0].metadata["evidence_index"] == last_index + 1
    assert resumed._store is not None
    records = resumed._store.read_records()
    check = verify_evidence_chain(records)
    assert check.ok
    assert check.gaps == 0
    assert records[0].prev_hash == GENESIS_HASH
    assert records[-1].evidence_hash == resumed.evidence_log.tip
    await resumed.aclose()


@pytest.mark.asyncio
async def test_tampered_store_records_a_gap(tmp_path: pytest.TempPathFactory) -> None:
    path = tmp_path / "tamper.db"  # type: ignore[operator]
    agent = _agent(chain_store=str(path), chain_id="refund-agent/production")
    await agent.require_review(
        decision_id="loan_tamper",
        action="approve_loan",
        reviewer="ava@example.com",
        backend=CallbackReviewBackend(_approve),
    )
    await agent.aclose()

    connection = sqlite3.connect(path)
    connection.execute(
        """
        UPDATE chain_records
        SET payload = ?
        WHERE idx = (SELECT MAX(idx) FROM chain_records)
        """,
        ('{"tampered":true}',),
    )
    connection.commit()
    connection.close()

    resumed = _agent(chain_store=str(path), chain_id="refund-agent/production")
    assert resumed._store is not None
    records = resumed._store.read_records()
    check = verify_evidence_chain(records)
    assert check.ok
    assert check.gaps == 1
    assert records[-1].payload["gap_reason"] == "store_integrity"
    assert records[-1].payload["dropped_count"] == 1
    quarantined = sqlite3.connect(path).execute(
        "SELECT COUNT(*) FROM chain_quarantine"
    ).fetchone()
    assert quarantined is not None
    assert quarantined[0] == 1
    await resumed.aclose()


@pytest.mark.asyncio
async def test_outbox_is_delivered_after_restart(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pytest.TempPathFactory
) -> None:
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    path = tmp_path / "outbox.db"  # type: ignore[operator]
    agent = _agent(
        mode="production",
        exporter="local",
        chain_store=str(path),
        chain_id="refund-agent/production",
    )
    agent._exporter = BoomExporter()
    worker = _hold_worker(agent)
    await agent.require_review(
        decision_id="loan_outbox",
        action="approve_loan",
        reviewer="ava@example.com",
        backend=CallbackReviewBackend(_approve),
    )
    await agent.flush()
    assert agent.delivery_stats.outbox_pending == 2
    await _stop_worker(worker)
    await agent.aclose()

    capture = CaptureExporter()
    resumed = _agent(
        mode="production",
        exporter="local",
        chain_store=str(path),
        chain_id="refund-agent/production",
    )
    resumed._exporter = capture
    resumed_worker = _hold_worker(resumed)
    await resumed.flush()
    assert [event.action_type for event in capture.events] == [
        "review_requested",
        "review_approved",
    ]
    assert resumed.delivery_stats.outbox_pending == 0
    assert verify_events(capture.events).ok
    await _stop_worker(resumed_worker)
    await resumed.aclose()


@pytest.mark.asyncio
async def test_reviewer_identity_is_part_of_the_hash() -> None:
    agent = _agent(review_backend=CallbackReviewBackend(_approve))
    decision = await agent.require_review(
        decision_id="loan_who",
        action="approve_loan",
        reviewer="Ava Chen",
        reviewer_id="U123SLACK",
        reviewer_id_source="slack",
        reviewer_verification="slack_user",
    )
    payload = decision.events[-1].metadata["evidence_payload"]
    assert isinstance(payload, dict)
    assert payload["reviewer"] == "Ava Chen"
    assert payload["reviewer_id"] == "U123SLACK"
    assert payload["reviewer_id_source"] == "slack"
    assert payload["reviewer_verification"] == "slack_user"
    assert decision.reviewer_id == "U123SLACK"
    assert decision.reviewer_verification == "slack_user"

    declared = await agent.human_review(
        decision_id="loan_declared",
        reviewer="Ava Chen",
        outcome="approved",
        reason="named only by id",
        reviewer_id="user_9",
    )
    assert declared.metadata["reviewer_id"] == "user_9"
    assert declared.metadata["reviewer_verification"] == "unverified"

    raw = json.loads(json.dumps([event.to_dict() for event in decision.events]))
    raw[-1]["metadata"]["reviewer_id"] = "U999"
    raw[-1]["metadata"]["evidence_payload"]["reviewer_id"] = "U999"
    tampered = verify_events(raw)
    assert not tampered.ok
    assert tampered.reason == "evidence_hash mismatch"
    await agent.aclose()


@pytest.mark.asyncio
async def test_webhook_requires_a_secret_timestamp_and_rejects_replays() -> None:
    with pytest.raises(ReviewError, match="webhook secret is required"):
        WebhookReviewBackend(url="https://reviews.example/hook")

    insecure = WebhookReviewBackend(
        secret="",
        deliver=lambda _request: None,
        allow_insecure=True,
    )
    agent = _agent(review_backend=insecure)
    pending = asyncio.create_task(
        agent.require_review(
            decision_id="loan_open",
            action="approve_loan",
            reviewer="ava@example.com",
            timeout_s=2,
            on_timeout="deny",
        )
    )
    review_id = ""
    for _ in range(50):
        found = insecure.pending_ids()
        if found:
            review_id = found[0]
            break
        await asyncio.sleep(0.01)
    unsigned = json.dumps(
        {
            "review_id": review_id,
            "outcome": "approved",
            "reviewer": "ava@example.com",
            "reason": "unsigned on purpose",
        }
    ).encode("utf-8")
    insecure.handle_callback(unsigned, "")
    decision = await pending
    assert decision.outcome == "approved"
    assert decision.events[-1].metadata["callback_authenticated"] is False

    signed = WebhookReviewBackend(secret="whsec", deliver=lambda _request: None)
    stale = json.dumps(
        {
            "review_id": "rev_stale",
            "outcome": "approved",
            "reviewer": "ava@example.com",
            "reason": "old",
            "timestamp": "2020-01-01T00:00:00+00:00",
        }
    ).encode("utf-8")
    with pytest.raises(ReviewError, match="outside the allowed window"):
        signed.handle_callback(stale, sign_payload("whsec", stale))
    with pytest.raises(ReviewError, match="invalid webhook signature"):
        signed.handle_callback(stale, "")
    missing_time = json.dumps(
        {
            "review_id": "rev_missing",
            "outcome": "approved",
            "reviewer": "ava@example.com",
            "reason": "no time",
        }
    ).encode("utf-8")
    with pytest.raises(ReviewError, match="timestamp is required"):
        signed.handle_callback(missing_time, sign_payload("whsec", missing_time))

    agent.review_backend = signed
    waiting = asyncio.create_task(
        agent.require_review(
            decision_id="loan_signed",
            action="approve_loan",
            reviewer="Ava Chen",
            timeout_s=2,
            on_timeout="deny",
        )
    )
    signed_id = ""
    for _ in range(50):
        found = signed.pending_ids()
        if found:
            signed_id = found[0]
            break
        await asyncio.sleep(0.01)
    body = json.dumps(
        {
            "review_id": signed_id,
            "outcome": "approved",
            "reviewer": "Ava Chen",
            "reason": "slack confirmed",
            "timestamp": utc_now_iso(),
            "reviewer_id": "U123SLACK",
            "reviewer_id_source": "slack",
            "reviewer_verification": "slack_user",
        }
    ).encode("utf-8")
    signature = sign_payload("whsec", body)
    signed.handle_callback(body, signature)
    approved = await waiting
    assert approved.reviewer_id == "U123SLACK"
    assert approved.reviewer_verification == "slack_user"
    assert approved.callback_authenticated is True
    with pytest.raises(ReviewError, match="replay"):
        signed.handle_callback(body, signature)
    await agent.aclose()
    await insecure.aclose()
    await signed.aclose()


@pytest.mark.asyncio
async def test_timeout_queue_can_be_resolved_later(
    tmp_path: pytest.TempPathFactory,
) -> None:
    path = tmp_path / "queue.db"  # type: ignore[operator]
    agent = _agent(chain_store=str(path), chain_id="refund-agent/production")
    decision = await agent.require_review(
        decision_id="loan_queue",
        action="approve_loan",
        reviewer="ava@example.com",
        reviewer_id="user_9",
        reviewer_id_source="app",
        reviewer_verification="app_session",
        timeout_s=0,
        on_timeout="queue",
    )
    assert decision.outcome == "timed_out"
    assert decision.timeout_action == "queue"
    assert decision.events[-1].metadata["queued"] is True
    queued = agent.queued_reviews()
    assert len(queued) == 1
    assert queued[0].decision_id == "loan_queue"
    assert queued[0].reviewer_id == "user_9"
    await agent.aclose()

    resumed = _agent(chain_store=str(path), chain_id="refund-agent/production")
    restored = resumed.queued_reviews()
    assert len(restored) == 1
    resolved = await resumed.resolve_queued_review(
        restored[0].review_id,
        ReviewResolution(
            outcome="approved",
            reviewer="ava@example.com",
            reason="reviewed the next morning",
            reviewer_id="user_9",
            reviewer_id_source="app",
            reviewer_verification="app_session",
        ),
    )
    assert resolved.outcome == "approved"
    assert resumed.queued_reviews() == []
    assert resolved.events[-1].metadata["resolved_after_timeout"] is True
    assert resolved.events[-1].metadata["reviewer_verification"] == "app_session"
    assert resumed._store is not None
    stored = verify_evidence_chain(resumed._store.read_records())
    assert stored.ok
    with pytest.raises(ReviewError, match="unknown queued review"):
        await resumed.resolve_queued_review(
            restored[0].review_id,
            ReviewResolution(outcome="approved", reviewer="ava@example.com", reason="again"),
        )
    await resumed.aclose()


def test_detaching_the_queue_keeps_events() -> None:
    agent = _agent(mode="production", exporter="local")
    event = LayrEvent(
        agent_id="a",
        agent_name="n",
        agent_version="0.0.1",
        framework="custom",
        environment="production",
        model="gpt-4o",
        session_id="s",
        session_start="t0",
        triggered_by="u",
        action_type="send_email",
        action_target="y",
        action_duration_ms=1,
        action_success=True,
        action_error="",
        intent="",
        reasoning="",
        confidence=1.0,
        tools_considered=[],
        tools_used=[],
        input_tokens=0,
        output_tokens=0,
        total_tokens=0,
        estimated_cost_usd=0.0,
        model_latency_ms=1,
        prompt_version="",
        parent_agent_id="",
        handoff_count=0,
        delegation_depth=0,
        network_id="",
        actions_per_hour=0.0,
        cost_per_hour_usd=0.0,
        error_rate=0.0,
        deviation_from_baseline=0.0,
        timestamp="t",
        layr_sdk_version="0.5.0",
    )
    agent._queue.put_nowait(event)
    agent._detach_queue()
    assert agent._queue.empty()
    assert agent._overflow == [event]
