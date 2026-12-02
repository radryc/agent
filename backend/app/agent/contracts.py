"""Typed contracts shared by the SRE flow, Nightwatch, and the UI.

Keeping these models in one module prevents the interactive agent, the
background investigator, and the WebSocket event layer from drifting apart.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

EvidenceKind = Literal["metric", "log", "trace", "topology", "code"]
EvidenceSource = Literal["doctor", "guardian", "monofs"]
SignalKind = Literal[
    "trace_leaf",
    "rollout_change",
    "topology_probe",
    "alert_precedence",
    "log_spike",
    "metric_shift",
]
RecommendedAction = Literal[
    "none",
    "notify",
    "ack",
    "silence",
    "escalate",
    "handoff",
    "reconcile",
    "restart",
    "scale",
    "rollback",
    "patch_code",
]


class EvidenceRecord(BaseModel):
    id: str = ""
    kind: EvidenceKind
    source: EvidenceSource
    query: str
    result_summary: str
    raw_hash: str = ""
    empty: bool = False
    metadata: dict[str, Any] = Field(default_factory=dict)


class SignalContribution(BaseModel):
    signal: SignalKind
    weight: float = Field(default=0.0, ge=0.0, le=1.0)
    summary: str
    evidence_ids: list[str] = Field(default_factory=list)


class CausalStep(BaseModel):
    stage: Literal["change", "root_cause", "propagation", "symptom", "impact"]
    timestamp: str | None = None
    partition: str = ""
    service: str = ""
    summary: str
    evidence_ids: list[str] = Field(default_factory=list)


class TimelineItem(BaseModel):
    ts: str
    kind: Literal[
        "rollout",
        "alert",
        "metric_shift",
        "log_spike",
        "trace_error",
        "probe_failure",
        "guardian_event",
    ]
    partition: str = ""
    service: str = ""
    title: str
    detail: str = ""
    severity: str = "info"
    evidence_id: str = ""


class ChangeCorrelation(BaseModel):
    intent: str
    revision: str = ""
    applied_at: str = ""
    minutes_before_onset: float | None = None
    assets: list[str] = Field(default_factory=list)
    health_status: str = ""
    rollback: bool = False
    rollback_reason: str = ""
    summary: str = ""


class SLOImpact(BaseModel):
    slo_id: str
    name: str = ""
    service: str = ""
    status: str = ""
    objective: float = 0.0
    current_sli: float | None = None
    budget_remaining: float | None = None
    fast_burn: float | None = None
    slow_burn: float | None = None


class DeepLink(BaseModel):
    label: str
    product: Literal["doctor", "guardian"]
    path: str


class FollowUpAction(BaseModel):
    label: str
    prompt: str
    persona: Literal["otto", "steve"] = "otto"


class ObservabilityGap(BaseModel):
    title: str
    category: Literal[
        "metrics", "logs", "traces", "labels", "alerting", "dashboard", "docs"
    ]
    rationale: str
    proposed_change: str
    target: str
    confidence: float = Field(default=0.8, ge=0.0, le=1.0)


class TelemetryReport(BaseModel):
    partition: str
    metrics_queried: list[str] = Field(default_factory=list)
    anomalous_metrics: list[str] = Field(default_factory=list)
    error_logs: list[str] = Field(default_factory=list)
    failing_spans: list[str] = Field(default_factory=list)
    empty_signals: list[str] = Field(default_factory=list)
    observability_gaps: list[ObservabilityGap] = Field(default_factory=list)
    evidence: list[EvidenceRecord] = Field(default_factory=list)


class TopologyReport(BaseModel):
    partition: str
    health_status: str = "unknown"
    drifted_intents: list[str] = Field(default_factory=list)
    failing_assets: list[str] = Field(default_factory=list)
    recent_events: list[str] = Field(default_factory=list)
    cross_partition_targets: list[str] = Field(default_factory=list)
    evidence: list[EvidenceRecord] = Field(default_factory=list)


class RootCauseCandidate(BaseModel):
    partition: str
    service: str
    score: float = Field(default=0.0, ge=0.0, le=1.0)
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    rationale: str
    relation: str = ""
    signals: list[SignalContribution] = Field(default_factory=list)


class GoldenSignalCoverage(BaseModel):
    signal: Literal["latency", "traffic", "errors", "saturation"]
    covered: bool
    status: Literal["covered_with_data", "covered_zero", "gap", "unknown"] = "gap"
    evidence: list[str] = Field(default_factory=list)
    gap: str = ""
    recommended_query: str = ""


class IncidentVerdict(BaseModel):
    summary: str
    root_cause_partition: str
    root_cause_service: str
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    cross_partition: bool = False
    escalate: bool = False
    escalation_target: str = ""
    escalation_reason: str = ""
    recommended_action: RecommendedAction = "none"
    recommendation_target: str = ""
    rationale: str = ""
    falsification: str = ""
    evidence_ids: list[str] = Field(default_factory=list)
    candidates: list[RootCauseCandidate] = Field(default_factory=list)
    improvements: list[ObservabilityGap] = Field(default_factory=list)
    golden_signals: list[GoldenSignalCoverage] = Field(default_factory=list)
    causal_chain: list[CausalStep] = Field(default_factory=list)
    correlated_timeline: list[TimelineItem] = Field(default_factory=list)
    change_correlations: list[ChangeCorrelation] = Field(default_factory=list)
    slo_impacts: list[SLOImpact] = Field(default_factory=list)
    evidence: list[EvidenceRecord] = Field(default_factory=list)
    deep_links: list[DeepLink] = Field(default_factory=list)
    follow_ups: list[FollowUpAction] = Field(default_factory=list)
    otto_response: str = Field(
        default="",
        description="Final response written in OutageOtto's dry, technical SRE voice.",
    )


class SteveProposalReport(BaseModel):
    files_changed: list[str] = Field(default_factory=list)
    unified_diff: str = ""
    validation_result: str = ""
    verification_command: str = ""
    summary: str = ""
    harness_version: str = ""
    gate_triggers: list[str] = Field(default_factory=list)
    quote_repairs: int = 0


# ---------------------------------------------------------------------------
# WebSocket event payloads
# ---------------------------------------------------------------------------


class CrewStepEvent(BaseModel):
    type: Literal["crew_step"] = "crew_step"
    agent_id: Literal[
        "rca_correlator",
        "telemetry_hound",
        "topology_auditor",
        "software_steve",
        "outage_otto",
    ]
    agent_name: str
    task_name: str
    status: Literal["started", "tool_call", "tool_result", "completed", "failed"]
    tool: str | None = None
    tool_args: dict | None = None
    summary: str | None = None
    ts: str


class VerdictEvent(BaseModel):
    type: Literal["verdict"] = "verdict"
    verdict: IncidentVerdict
    session_id: str = ""


class ApprovalRequestEvent(BaseModel):
    type: Literal["approval_required"] = "approval_required"
    id: str
    tool: Literal[
        "guardian_reconcile",
        "guardian_deploy_partition",
        "workspace_apply_draft",
        "workspace_commit",
        "workspace_push",
    ]
    args: dict = Field(default_factory=dict)
    rationale: str
    diff: str | None = None
