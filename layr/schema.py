from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Dict, List, Mapping, Tuple

# Review columns. Omitted from ``to_dict`` when empty so ordinary track
# payloads stay the same shape.
_EVIDENCE_FIELDS: Tuple[str, ...] = (
    "evidence_kind",
    "decision_id",
    "prev_hash",
    "evidence_hash",
    "chain_id",
)


@dataclass
class LayrEvent:
    agent_id: str
    agent_name: str
    agent_version: str
    framework: str
    environment: str
    model: str
    session_id: str
    session_start: str
    triggered_by: str
    action_type: str
    action_target: str
    action_duration_ms: int
    action_success: bool
    action_error: str
    intent: str
    reasoning: str
    confidence: float
    tools_considered: List[str]
    tools_used: List[str]
    input_tokens: int
    output_tokens: int
    total_tokens: int
    estimated_cost_usd: float
    model_latency_ms: int
    prompt_version: str
    parent_agent_id: str
    handoff_count: int
    delegation_depth: int
    network_id: str
    actions_per_hour: float
    cost_per_hour_usd: float
    error_rate: float
    deviation_from_baseline: float
    timestamp: str
    layr_sdk_version: str
    metadata: Dict[str, object] = field(default_factory=dict)
    evidence_kind: str = ""
    decision_id: str = ""
    prev_hash: str = ""
    evidence_hash: str = ""
    chain_id: str = ""

    def to_dict(self) -> Dict[str, object]:
        data = asdict(self)
        for key in _EVIDENCE_FIELDS:
            if data.get(key) == "":
                data.pop(key, None)
        return data


def _as_str(value: object, default: str = "") -> str:
    if isinstance(value, str):
        return value
    return default


def _as_int(value: object, default: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return value


def _as_float(value: object, default: float = 0.0) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return float(value)


def _as_str_list(value: object) -> List[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str)]


def event_from_dict(data: Mapping[str, object]) -> LayrEvent:
    """Rebuild a ``LayrEvent`` from ``to_dict`` output, including JSON.

    Evidence fields omitted from ``to_dict`` when empty are filled with ``""``.
    """
    metadata = data.get("metadata")
    if isinstance(metadata, dict):
        meta: Dict[str, object] = dict(metadata)
    else:
        meta = {}
    return LayrEvent(
        agent_id=_as_str(data.get("agent_id")),
        agent_name=_as_str(data.get("agent_name")),
        agent_version=_as_str(data.get("agent_version")),
        framework=_as_str(data.get("framework")),
        environment=_as_str(data.get("environment")),
        model=_as_str(data.get("model")),
        session_id=_as_str(data.get("session_id")),
        session_start=_as_str(data.get("session_start")),
        triggered_by=_as_str(data.get("triggered_by")),
        action_type=_as_str(data.get("action_type")),
        action_target=_as_str(data.get("action_target")),
        action_duration_ms=_as_int(data.get("action_duration_ms")),
        action_success=bool(data.get("action_success", True)),
        action_error=_as_str(data.get("action_error")),
        intent=_as_str(data.get("intent")),
        reasoning=_as_str(data.get("reasoning")),
        confidence=_as_float(data.get("confidence"), 1.0),
        tools_considered=_as_str_list(data.get("tools_considered")),
        tools_used=_as_str_list(data.get("tools_used")),
        input_tokens=_as_int(data.get("input_tokens")),
        output_tokens=_as_int(data.get("output_tokens")),
        total_tokens=_as_int(data.get("total_tokens")),
        estimated_cost_usd=_as_float(data.get("estimated_cost_usd")),
        model_latency_ms=_as_int(data.get("model_latency_ms")),
        prompt_version=_as_str(data.get("prompt_version")),
        parent_agent_id=_as_str(data.get("parent_agent_id")),
        handoff_count=_as_int(data.get("handoff_count")),
        delegation_depth=_as_int(data.get("delegation_depth")),
        network_id=_as_str(data.get("network_id")),
        actions_per_hour=_as_float(data.get("actions_per_hour")),
        cost_per_hour_usd=_as_float(data.get("cost_per_hour_usd")),
        error_rate=_as_float(data.get("error_rate")),
        deviation_from_baseline=_as_float(data.get("deviation_from_baseline")),
        timestamp=_as_str(data.get("timestamp")),
        layr_sdk_version=_as_str(data.get("layr_sdk_version")),
        metadata=meta,
        evidence_kind=_as_str(data.get("evidence_kind")),
        decision_id=_as_str(data.get("decision_id")),
        prev_hash=_as_str(data.get("prev_hash")),
        evidence_hash=_as_str(data.get("evidence_hash")),
        chain_id=_as_str(data.get("chain_id")),
    )
