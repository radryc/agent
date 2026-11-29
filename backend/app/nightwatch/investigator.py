from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from app.agent import rca_engine
from app.config import settings
from app.nightwatch.actions import ALLOWED_RECOMMENDATIONS
from app.nightwatch.doctor import DoctorClient
from app.nightwatch.guardian import GuardianClient, NightwatchUpstreamError

logger = logging.getLogger(__name__)

DEFAULT_METRIC_QUERIES = (
    'up{guardian_partition="__PARTITION__"}',
    'guardian_probe_up{guardian_partition="__PARTITION__"}',
    'sum by (service) (rate(process_cpu_seconds_total{guardian_partition="__PARTITION__"}[5m]))',
    'sum by (service) (process_resident_memory_bytes{guardian_partition="__PARTITION__"})',
    'sum by (service, code) (rate(http_requests_total{guardian_partition="__PARTITION__"}[5m]))',
    # Metrics that exist under service labels rather than a partition label.
    # Use a character class for the literal dot: PromQL string literals reject
    # regex escapes such as `\.` ("unknown escape sequence U+002E").
    'up{service=~"__PARTITION__[.].*"}',
    'process_cpu_seconds_total{service=~"__PARTITION__[.].*"}',
    'process_resident_memory_bytes{service=~"__PARTITION__[.].*"}',
    'http_requests_total{service=~"__PARTITION__[.].*"}',
    'count by (__name__) ({guardian_partition="__PARTITION__"})',
    'guardian_registry_pusher_heartbeat_age_seconds',
    'guardian_registry_pushers',
    'guardian_pusher_task_failures',
    'guardian_pusher_task_executions',
)


@dataclass
class EvidenceDraft:
    kind: str
    query: str
    from_ts: datetime | None
    to_ts: datetime | None
    result_summary: str
    result_hash: str
    source: str
    id: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class Candidate:
    partition: str
    service: str
    score: float
    confidence: float
    rationale: str
    relation: str = ""
    signals: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class ImprovementDraft:
    title: str
    category: str
    rationale: str
    proposed_change: str
    target: str
    confidence: float


@dataclass
class InvestigationResult:
    summary: str
    root_cause_partition: str
    root_cause_service: str
    confidence: float
    recommended_action: str
    recommendation_target: str
    rationale: str
    cross_partition: bool
    escalate: bool = False
    escalation_target: str = ""
    escalation_reason: str = ""
    evidence: list[EvidenceDraft] = field(default_factory=list)
    candidates: list[Candidate] = field(default_factory=list)
    improvements: list[ImprovementDraft] = field(default_factory=list)
    error: str = ""
    falsification: str = ""
    evidence_ids: list[str] = field(default_factory=list)
    causal_chain: list[dict[str, Any]] = field(default_factory=list)
    correlated_timeline: list[dict[str, Any]] = field(default_factory=list)
    change_correlations: list[dict[str, Any]] = field(default_factory=list)
    slo_impacts: list[dict[str, Any]] = field(default_factory=list)
    golden_signals: list[dict[str, Any]] = field(default_factory=list)
    deep_links: list[dict[str, Any]] = field(default_factory=list)


def _hash(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()


def _prom_summary(payload: dict) -> str:
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return "no data"
    result = data.get("result")
    if not isinstance(result, list) or not result:
        return "no samples"
    result_type = str(data.get("resultType") or "vector")
    lines: list[str] = []
    for item in result[:5]:
        if not isinstance(item, dict):
            continue
        metric = item.get("metric") or {}
        label_text = ",".join(f"{k}={v}" for k, v in sorted(metric.items()) if k != "__name__")
        if result_type == "matrix":
            values = item.get("values") or []
            if values:
                first = values[0][1] if len(values[0]) > 1 else ""
                last = values[-1][1] if len(values[-1]) > 1 else ""
                lines.append(f"{label_text or 'series'}: {first} -> {last} ({len(values)} points)")
        else:
            value = item.get("value") or []
            sample = value[1] if len(value) > 1 else ""
            lines.append(f"{label_text or 'series'}: {sample}")
    suffix = f" (+{len(result) - 5} more)" if len(result) > 5 else ""
    return f"{len(result)} series; " + "; ".join(lines) + suffix


def _metric_values(payload: dict) -> list[float]:
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return []
    result = data.get("result")
    if not isinstance(result, list):
        return []
    values: list[float] = []
    for item in result:
        if not isinstance(item, dict):
            continue
        raw = item.get("value")
        if isinstance(raw, list) and len(raw) > 1:
            try:
                values.append(float(raw[1]))
            except (TypeError, ValueError):
                continue
        elif isinstance(item.get("values"), list):
            for point in item["values"]:
                if isinstance(point, list) and len(point) > 1:
                    try:
                        values.append(float(point[1]))
                    except (TypeError, ValueError):
                        continue
    return values


class Investigator:
    def __init__(
        self,
        guardian: GuardianClient,
        doctor: DoctorClient,
        *,
        assessor=None,
        metric_queries: tuple[str, ...] = DEFAULT_METRIC_QUERIES,
        max_candidates: int = 5,
    ):
        self.guardian = guardian
        self.doctor = doctor
        self.assessor = assessor
        self.metric_queries = metric_queries
        self.max_candidates = max_candidates

    async def investigate(
        self,
        incident: dict,
        alerts: list[dict],
        *,
        evidence_prefix: str = "ev",
    ) -> InvestigationResult:
        partition = str(incident.get("partition") or "")
        now = datetime.now(timezone.utc)
        bundle = await rca_engine.run_investigation(
            partition=partition,
            alerts=alerts,
            guardian=self.guardian,
            doctor=self.doctor,
            now=now,
            evidence_prefix=evidence_prefix,
            max_candidates=self.max_candidates,
            max_parallel=settings.triage_max_parallel_queries,
        )

        evidence: list[EvidenceDraft] = [
            EvidenceDraft(
                id=item.id or f"{evidence_prefix}-{idx}",
                kind=item.kind,
                query=item.query,
                from_ts=bundle.onset,
                to_ts=now,
                result_summary=item.result_summary,
                result_hash=item.raw_hash,
                source=item.source,
                metadata=item.metadata,
            )
            for idx, item in enumerate(bundle.evidence)
        ]
        candidates: list[Candidate] = [
            Candidate(
                partition=c.partition,
                service=c.service,
                score=c.score,
                confidence=c.confidence,
                rationale=c.rationale,
                relation=c.relation,
                signals=[s.model_dump() for s in c.signals],
            )
            for c in bundle.candidates
        ]

        assessment = await self._assess(
            incident=incident,
            alerts=alerts,
            evidence=evidence,
            candidates=candidates,
            affected_service=bundle.affected_service,
            evidence_prefix=evidence_prefix,
            bundle=bundle,
        )
        result = self._merge_assessment(
            incident=incident,
            assessment=assessment,
            evidence=evidence,
            candidates=candidates,
            affected_service=bundle.affected_service,
            errors=bundle.errors,
            bundle=bundle,
        )
        if not any(Investigator._evidence_failed(item) for item in evidence):
            result.improvements = self._merge_improvements(
                self._llm_improvements(assessment.get("improvements")),
                self._derive_improvements(incident, alerts, evidence),
            )
        return result

    # Legacy helper kept for direct unit tests (fixed to use directed edges
    # and never drop guardian_target_* candidates when seeds are empty).
    async def _collect_fleet_anomalies(
        self,
        partition: str,
        at: datetime,
        evidence: list[EvidenceDraft],
        errors: list[str],
    ) -> list[Candidate]:
        queries = (
            f'up{{guardian_partition!="{partition}"}} == 0',
            f'guardian_probe_up{{guardian_partition!="{partition}"}} == 0',
        )
        found: dict[tuple[str, str], Candidate] = {}
        for query in queries:
            try:
                payload = await self.doctor.metric(query, at=at)
            except NightwatchUpstreamError as exc:
                errors.append(f"fleet metric failed: {exc}")
                continue
            evidence.append(
                EvidenceDraft(
                    kind="metric",
                    query=query,
                    from_ts=at - timedelta(minutes=5),
                    to_ts=at,
                    result_summary=_prom_summary(payload),
                    result_hash=_hash(payload),
                    source="doctor",
                )
            )
            data = payload.get("data") if isinstance(payload, dict) else None
            result = data.get("result") if isinstance(data, dict) else None
            if not isinstance(result, list):
                continue
            for series in result:
                if not isinstance(series, dict):
                    continue
                metric = series.get("metric") or {}
                candidate_partition = str(metric.get("guardian_partition") or "").strip()
                if not candidate_partition or candidate_partition == partition:
                    continue
                service = str(
                    metric.get("service")
                    or metric.get("guardian_service_full")
                    or metric.get("guardian_asset")
                    or candidate_partition
                ).strip()
                key = (candidate_partition, service)
                score = 0.7 if "guardian_probe_up" in query else 0.55
                existing = found.get(key)
                if existing is None or existing.score < score:
                    found[key] = Candidate(
                        partition=candidate_partition,
                        service=service,
                        score=score,
                        confidence=0.35,
                        rationale=f"fleet metric indicates a down target ({query})",
                    )
        return sorted(found.values(), key=lambda item: item.score, reverse=True)[: self.max_candidates]

    @staticmethod
    def _affected_service(partition: str, alerts: list[dict]) -> str:
        for alert in alerts:
            service = str(alert.get("service") or "").strip()
            if service:
                return service
            labels = alert.get("labels") or {}
            asset = labels.get("guardian_asset")
            if asset:
                return f"{partition}.{asset}"
        return partition

    def _rank_cross_partition_candidates(
        self,
        partition: str,
        alerts: list[dict],
        fleet: dict,
    ) -> list[Candidate]:
        if not isinstance(fleet, dict):
            fleet = {}
        nodes = fleet.get("nodes") or []
        edges = fleet.get("edges") or []
        if not isinstance(nodes, list):
            nodes = []
        if not isinstance(edges, list):
            edges = []

        affected = self._affected_service(partition, alerts)
        candidates: list[Candidate] = []
        seen_candidates: set[tuple[str, str]] = set()

        for alert in alerts:
            target_partition = str(alert.get("target_partition") or "").strip()
            target_service = str(alert.get("target_service") or "").strip()
            if not target_partition or target_partition == partition:
                continue
            key = (target_partition, target_service or target_partition)
            if key in seen_candidates:
                continue
            seen_candidates.add(key)
            candidates.append(
                Candidate(
                    partition=target_partition,
                    service=target_service or target_partition,
                    score=0.85,
                    confidence=0.6,
                    rationale="alert carries guardian_target_* labels for another partition",
                    relation="cross_partition_target",
                )
            )

        seeds: set[str] = set()
        for node in nodes:
            if not isinstance(node, dict):
                continue
            node_partition = str(node.get("partition") or "")
            name = str(node.get("name") or node.get("asset") or "")
            if node_partition != partition:
                continue
            if not affected or affected == partition or affected.endswith(name) or name in affected:
                seeds.add(str(node.get("id") or name))
        if not seeds:
            return candidates[: self.max_candidates]

        outgoing: dict[str, set[str]] = {}
        for edge in edges:
            if not isinstance(edge, dict):
                continue
            src = str(edge.get("from") or "")
            dst = str(edge.get("to") or "")
            if src and dst:
                outgoing.setdefault(src, set()).add(dst)

        by_id = {
            str(node.get("id") or node.get("name")): node
            for node in nodes
            if isinstance(node, dict)
        }
        seen: set[str] = set(seeds)
        frontier = set(seeds)
        for depth in (1, 2):
            next_frontier: set[str] = set()
            for node_id in frontier:
                for neighbor in outgoing.get(node_id, set()):
                    if neighbor in seen:
                        continue
                    seen.add(neighbor)
                    next_frontier.add(neighbor)
                    node = by_id.get(neighbor)
                    if not node:
                        continue
                    node_partition = str(node.get("partition") or "")
                    if not node_partition or node_partition == partition:
                        continue
                    service = str(node.get("asset") or node.get("name") or neighbor)
                    key = (node_partition, service)
                    if key in seen_candidates:
                        continue
                    seen_candidates.add(key)
                    health_obj = node.get("health") if isinstance(node.get("health"), dict) else {}
                    health = str(health_obj.get("level") or node.get("status") or "").lower()
                    score = 0.6 if depth == 1 else 0.4
                    if health in {"critical", "failing", "unhealthy", "down"}:
                        score += 0.2
                    candidates.append(
                        Candidate(
                            partition=node_partition,
                            service=service,
                            score=min(1.0, score),
                            confidence=0.0,
                            rationale=f"downstream topology distance {depth} from {affected or partition}",
                            relation="downstream_dependency",
                        )
                    )
            frontier = next_frontier
        candidates.sort(key=lambda item: item.score, reverse=True)
        return candidates[: self.max_candidates]

    async def _assess(
        self,
        *,
        incident: dict,
        alerts: list[dict],
        evidence: list[EvidenceDraft],
        candidates: list[Candidate],
        affected_service: str,
        evidence_prefix: str,
        bundle: rca_engine.CorrelationBundle | None = None,
    ) -> dict:
        if self.assessor is None:
            return {}
        pack = {
            "incident": {
                "id": incident.get("id"),
                "partition": incident.get("partition"),
                "title": incident.get("title"),
                "severity": incident.get("severity"),
            },
            "alerts": [
                {
                    "alertname": alert.get("alertname"),
                    "severity": alert.get("severity"),
                    "labels": alert.get("labels"),
                    "annotations": alert.get("annotations"),
                }
                for alert in alerts[:10]
            ],
            "affected_service": affected_service,
            "topology_candidates": [candidate.__dict__ for candidate in candidates],
            "causal_chain": [step.model_dump() for step in bundle.causal_chain] if bundle else [],
            "change_correlations": [ch.model_dump() for ch in bundle.change_correlations] if bundle else [],
            "slo_impacts": [s.model_dump() for s in bundle.slo_impacts] if bundle else [],
            "evidence": [
                {
                    "id": item.id or f"{evidence_prefix}-{index}",
                    "kind": item.kind,
                    "query": item.query,
                    "summary": item.result_summary,
                    "metadata": item.metadata,
                }
                for index, item in enumerate(evidence)
            ],
        }
        try:
            result = await self.assessor(pack)
            return result if isinstance(result, dict) else {}
        except Exception as exc:  # pragma: no cover - network/model failure path
            logger.warning("Nightwatch assessment failed: %s", exc)
            return {"error": str(exc)}

    def _merge_assessment(
        self,
        *,
        incident: dict,
        assessment: dict,
        evidence: list[EvidenceDraft],
        candidates: list[Candidate],
        affected_service: str,
        errors: list[str],
        bundle: rca_engine.CorrelationBundle | None = None,
    ) -> InvestigationResult:
        partition = str(incident.get("partition") or "")
        top = candidates[0] if candidates else None
        candidate = assessment.get("root_cause_candidate") or {}
        if not isinstance(candidate, dict):
            candidate = {}
        root_partition = str(candidate.get("partition") or (top.partition if top else partition))
        root_service = str(candidate.get("service") or (top.service if top else affected_service))
        raw_conf = candidate.get("confidence")
        if raw_conf is None or (raw_conf == 0.0 and top and top.confidence > 0.0 and "no valid evidence" in str(assessment.get("escalation_reason") or "")):
            confidence = top.confidence if top else 0.2
        else:
            try:
                confidence = float(raw_conf if raw_conf is not None else (top.confidence if top else 0.2))
            except (TypeError, ValueError):
                confidence = 0.2
        confidence = max(0.0, min(1.0, confidence))

        recommended_action = str(assessment.get("recommended_action") or "").strip().lower()
        if recommended_action not in ALLOWED_RECOMMENDATIONS or recommended_action == "none":
            det_action = self._deterministic_recommendation(evidence, bundle)
            if det_action != "none":
                recommended_action = det_action
            elif recommended_action not in ALLOWED_RECOMMENDATIONS:
                recommended_action = "none"
        target = str(assessment.get("recommended_target") or root_service or "")
        cross_partition = bool(root_partition and root_partition != partition)
        if cross_partition:
            recommended_action = "handoff"
            target = root_service

        summary = str(assessment.get("summary") or "").strip()
        if not summary:
            summary = self._deterministic_summary(
                partition=partition,
                affected_service=affected_service,
                candidate_partition=root_partition,
                candidate_service=root_service,
                confidence=confidence,
                evidence_count=len(evidence),
                cross_partition=cross_partition,
            )
        rationale = str(assessment.get("rationale") or "").strip()
        if not rationale and top:
            rationale = top.rationale
        falsification = str(assessment.get("falsification") or "").strip()
        if not falsification:
            falsification = (
                f"Re-checking {root_service or partition} traces/logs shows no errors and probes stay healthy."
            )

        escalation_reasons: list[str] = []
        if cross_partition:
            escalation_reasons.append("root-cause candidate is outside the assigned partition")
        if confidence < settings.nightwatch_escalation_confidence:
            escalation_reasons.append(
                f"confidence {confidence:.2f} is below escalation threshold "
                f"{settings.nightwatch_escalation_confidence:.2f}"
            )
        if recommended_action in {"none", "escalate", "handoff"}:
            escalation_reasons.append("no safe, verifiable action is available")
        if errors and len(evidence) <= 2:
            escalation_reasons.append("investigation could not collect enough evidence")
        llm_reason = str(assessment.get("escalation_reason") or "").strip()
        if llm_reason and "no valid evidence" not in llm_reason:
            escalation_reasons.append(llm_reason)
        elif llm_reason and not (bundle and bundle.candidates):
            escalation_reasons.append(llm_reason)
        escalate = bool(escalation_reasons) or (
            bool(assessment.get("escalate")) and "no valid evidence" not in llm_reason
        )
        escalation_target = str(
            assessment.get("escalation_target")
            or (root_partition if cross_partition else partition)
            or partition
        ).strip()
        escalation_reason = "; ".join(dict.fromkeys(escalation_reasons))
        if escalate and not cross_partition:
            recommended_action = "escalate"
            target = partition

        cited_ids = [
            str(eid)
            for eid in (assessment.get("evidence_ids") or [])
            if str(eid).strip()
        ]
        if not cited_ids:
            cited_ids = [item.id for item in evidence if item.id and not self._evidence_failed(item)][:8]

        return InvestigationResult(
            summary=summary,
            root_cause_partition=root_partition,
            root_cause_service=root_service,
            confidence=confidence,
            recommended_action=recommended_action,
            recommendation_target=target,
            rationale=rationale,
            cross_partition=cross_partition,
            escalate=escalate,
            escalation_target=escalation_target,
            escalation_reason=escalation_reason,
            evidence=evidence,
            candidates=candidates,
            error="; ".join(errors[-5:]),
            falsification=falsification,
            evidence_ids=cited_ids,
            causal_chain=[s.model_dump() for s in bundle.causal_chain] if bundle else [],
            correlated_timeline=[t.model_dump() for t in bundle.correlated_timeline] if bundle else [],
            change_correlations=[c.model_dump() for c in bundle.change_correlations] if bundle else [],
            slo_impacts=[s.model_dump() for s in bundle.slo_impacts] if bundle else [],
            golden_signals=[g.model_dump() for g in bundle.golden_signals] if bundle else [],
            deep_links=[d.model_dump() for d in bundle.deep_links] if bundle else [],
        )

    @staticmethod
    def _evidence_failed(item: EvidenceDraft) -> bool:
        summary = item.result_summary.strip().lower()
        return (
            summary == "no data"
            or summary.startswith("unavailable")
            or "query failed" in summary
        )

    @staticmethod
    def _evidence_text(evidence: list[EvidenceDraft], kind: str) -> str:
        return " ".join(
            f"{item.query} {item.result_summary}" for item in evidence if item.kind == kind
        ).lower()

    @staticmethod
    def _llm_improvements(raw: Any) -> list[ImprovementDraft]:
        if not isinstance(raw, list):
            return []
        allowed = {"metrics", "logs", "traces", "labels", "alerting", "dashboard", "docs"}
        out: list[ImprovementDraft] = []
        seen: set[str] = set()
        for item in raw[:6]:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            rationale = str(item.get("rationale") or "").strip()
            change = str(item.get("proposed_change") or "").strip()
            if not title or not change:
                continue
            key = title.casefold()
            if key in seen:
                continue
            seen.add(key)
            category = str(item.get("category") or "metrics").strip().lower()
            if category not in allowed:
                category = "metrics"
            try:
                confidence = float(item.get("confidence") or 0.5)
            except (TypeError, ValueError):
                confidence = 0.5
            out.append(
                ImprovementDraft(
                    title=title[:180],
                    category=category,
                    rationale=rationale[:1200],
                    proposed_change=change[:2000],
                    target=str(item.get("target") or "").strip()[:240],
                    confidence=max(0.0, min(1.0, confidence)),
                )
            )
        return out

    @staticmethod
    def _derive_improvements(
        incident: dict,
        alerts: list[dict],
        evidence: list[EvidenceDraft],
    ) -> list[ImprovementDraft]:
        partition = str(incident.get("partition") or "platform").strip() or "platform"
        metric_evidence = [item for item in evidence if item.kind == "metric"]
        failed_metric_evidence = [
            item for item in metric_evidence if Investigator._evidence_failed(item)
        ]
        reliable_metric_evidence = [
            item for item in metric_evidence if item not in failed_metric_evidence
        ]
        metric_text = " ".join(
            f"{item.query} {item.result_summary}" for item in reliable_metric_evidence
        ).lower()
        log_text = Investigator._evidence_text(evidence, "log")
        trace_text = Investigator._evidence_text(evidence, "trace")
        alert_names = {str(alert.get("alertname") or "") for alert in alerts}
        pusher_alert = any(name.startswith("GuardianPusher") for name in alert_names)
        pusher_name = next(
            (
                str((alert.get("labels") or {}).get("guardian_pusher") or "").strip()
                for alert in alerts
                if (alert.get("labels") or {}).get("guardian_pusher")
            ),
            "target pusher",
        )
        custom_metrics = any(
            item.query.startswith("count by (__name__)")
            and "no samples" not in item.result_summary.lower()
            for item in reliable_metric_evidence
        )
        standard_metrics_missing = (
            not failed_metric_evidence
            and 'up{guardian_partition="' in metric_text
            and "no samples" in metric_text
            and "guardian_probe_up" in metric_text
        )
        no_error_logs = "0 records" in log_text or "no records" in log_text or "no errors" in log_text
        no_traces = "no traces" in trace_text or "0 traces" in trace_text
        suggestions: list[ImprovementDraft] = []

        if pusher_alert:
            suggestions.append(
                ImprovementDraft(
                    title="Expose a per-pusher heartbeat gauge and alert on it",
                    category="metrics",
                    rationale=(
                        f"The alert targets guardian_pusher={pusher_name}, but the evidence pack "
                        "queries health by guardian_partition. Registry pusher metrics exist, "
                        "yet there is no simple guardian_pusher_healthy/heartbeat series for "
                        "dashboards and paging rules."
                    ),
                    proposed_change=(
                        "Add `guardian_pusher_heartbeat_age_seconds{guardian_pusher,partition}` "
                        "and `guardian_pusher_healthy{guardian_pusher,partition}` gauges (or "
                        "recording rules over guardian_registry_pusher_heartbeat_age_seconds)."
                    ),
                    target="guardian/internal/pusher + stratatools/partitions/monitoring",
                    confidence=0.82,
                )
            )
            suggestions.append(
                ImprovementDraft(
                    title="Log pusher heartbeat and task failures with structured fields",
                    category="logs",
                    rationale=(
                        "The error-log query returned no records for this pusher alert. Heartbeat "
                        "expiry, registration failures, and task failures should log structured context."
                    ),
                    proposed_change=(
                        "Emit structured WARN/ERROR logs on heartbeat expiry, registration failure, "
                        "and task failure including guardian_pusher, partition, task_id, and error."
                    ),
                    target="guardian/internal/pusher",
                    confidence=0.68,
                )
            )

        if standard_metrics_missing:
            suggestions.append(
                ImprovementDraft(
                    title=f"Add standard process and HTTP metrics with partition={partition} labels",
                    category="metrics",
                    rationale=(
                        f"`guardian_probe_up` exists for `{partition}`, while `up` and standard "
                        f"process/HTTP series returned no samples for guardian_partition={partition}."
                    ),
                    proposed_change=(
                        f"Ensure OTel Collector / Prometheus relabeling preserves `guardian_partition={partition}` "
                        "on process/HTTP metrics so investigations can separate idle services from missing scrapes."
                    ),
                    target=f"stratatools/partitions/opentelemetry + {partition}",
                    confidence=0.74,
                )
            )

        if custom_metrics:
            suggestions.append(
                ImprovementDraft(
                    title=f"Use existing {partition}_* and go_* metrics in dashboards and investigations",
                    category="dashboard",
                    rationale=(
                        f"Custom `{partition}_*` / `go_*` series were discovered in `{partition}`, "
                        "while generic process/HTTP queries returned empty."
                    ),
                    proposed_change=(
                        f"Add dashboard panels and recording rules for the `{partition}_*` and `go_*` "
                        "metrics discovered via `count by (__name__)`."
                    ),
                    target=f"stratatools/partitions/monitoring + {partition}",
                    confidence=0.7,
                )
            )

        if no_error_logs and not pusher_alert:
            suggestions.append(
                ImprovementDraft(
                    title=f"Add structured error-path logging for `{partition}`",
                    category="logs",
                    rationale=(
                        f"No error logs matched in `{partition}` during the incident window. "
                        "Structured error logs with trace_id help distinguish clean behavior from silent failures."
                    ),
                    proposed_change=(
                        "Emit structured WARN/ERROR logs on request failures, probe failures, and "
                        "state transitions including service, partition, and trace_id."
                    ),
                    target=partition,
                    confidence=0.55,
                )
            )

        if no_traces:
            suggestions.append(
                ImprovementDraft(
                    title=f"Enable OTLP tracing for `{partition}`",
                    category="traces",
                    rationale=(
                        f"No traces were returned for `{partition}`. Without spans, root-cause "
                        "analysis cannot isolate leaf failing dependencies."
                    ),
                    proposed_change=(
                        "Instrument the service with OTLP and export to Doctor; ensure "
                        "guardian_partition, service.name, and trace context propagate downstream."
                    ),
                    target=partition,
                    confidence=0.6,
                )
            )

        return suggestions[:4]

    @staticmethod
    def _merge_improvements(
        llm: list[ImprovementDraft],
        heuristic: list[ImprovementDraft],
    ) -> list[ImprovementDraft]:
        merged: list[ImprovementDraft] = []
        seen: set[str] = set()
        for item in [*heuristic, *llm]:
            key = item.title.casefold()
            if key in seen:
                continue
            seen.add(key)
            merged.append(item)
        return merged[:4]

    @staticmethod
    def _deterministic_recommendation(
        evidence: list[EvidenceDraft],
        bundle: rca_engine.CorrelationBundle | None = None,
    ) -> str:
        if bundle is not None:
            if bundle.guardian_analysis.get("drifted_intents"):
                return "reconcile"
            if any(c.rollback for c in bundle.change_correlations):
                return "rollback"
            if bundle.change_correlations:
                ch0 = bundle.change_correlations[0]
                if ch0.minutes_before_onset is not None and -5.0 <= ch0.minutes_before_onset <= 20.0:
                    if any(t in ch0.health_status.lower() for t in ("fail", "degrad", "error", "unhealthy")):
                        return "rollback"
        text = " ".join(
            f"{item.query} {item.result_summary}" for item in evidence if item.kind == "metric"
        ).lower()
        if "guardian_probe_up" in text and (" 0" in text or ": 0" in text):
            return "reconcile"
        if "up{" in text and (" 0" in text or ": 0" in text):
            return "restart"
        return "none"

    @staticmethod
    def _deterministic_summary(
        *,
        partition: str,
        affected_service: str,
        candidate_partition: str,
        candidate_service: str,
        confidence: float,
        evidence_count: int,
        cross_partition: bool,
    ) -> str:
        if cross_partition:
            return (
                f"{affected_service or partition} is alerting. Shadow analysis points to "
                f"{candidate_service or candidate_partition} in partition "
                f"{candidate_partition} (confidence {confidence:.2f}); handoff only, no action taken."
            )
        return (
            f"{affected_service or partition} is alerting. Shadow analysis collected "
            f"{evidence_count} evidence items and selected {candidate_service or partition} "
            f"as the best local candidate (confidence {confidence:.2f}). No action taken."
        )
