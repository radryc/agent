"""Shared deterministic multi-signal RCA engine for Strata Agent & Nightwatch.

All signal analyzers are pure, deterministic functions that can be unit-tested
without an LLM or live cluster. The async ``run_investigation`` entrypoint
collects read-only evidence across Doctor and Guardian with bounded concurrency,
tolerating missing optional endpoints (including lightweight test mocks).
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import re
from typing import Any

from app.agent.contracts import (
    CausalStep,
    ChangeCorrelation,
    DeepLink,
    EvidenceRecord,
    FollowUpAction,
    GoldenSignalCoverage,
    ObservabilityGap,
    RootCauseCandidate,
    SLOImpact,
    SignalContribution,
    TimelineItem,
)
from app.config import get_runtime
from app.nightwatch.sentinel import normalize_alerts

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Timestamp & hashing helpers
# ---------------------------------------------------------------------------

_UUID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I
)
_HEX_RE = re.compile(r"\b[0-9a-f]{16,64}\b", re.I)
_IP_RE = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b")
_ISO_TS_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b"
)
_NUM_RE = re.compile(r"\b\d+(?:\.\d+)?\b")
_TRACE_ID_TEXT_RE = re.compile(
    r"(?:trace[_-]?id|traceID)\s*[=:]\s*['\"]?([0-9a-f]{16,32})['\"]?", re.I
)
_ERROR_TEXT_RE = re.compile(
    r"\b(error|err|fail(?:ed|ure)?|panic|fatal|timeout|timed out|unavailable|"
    r"refused|reset|5\d\d|exception|oom|crashloop|invalid)\b",
    re.I,
)


def _hash(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()


def _parse_dt(value: Any) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)):
        raw_num = float(value)
        if raw_num > 1e15:
            raw_num /= 1e9
        elif raw_num > 1e12:
            raw_num /= 1e3
        try:
            return datetime.fromtimestamp(raw_num, tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    text = str(value).strip()
    if not text:
        return None
    if text.isdigit():
        return _parse_dt(int(text))
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    text = re.sub(r"(\.\d{6})\d+", r"\1", text)
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iso_utc(dt: datetime | None) -> str:
    if dt is None:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _short(text: Any, limit: int = 260) -> str:
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    return s if len(s) <= limit else s[: limit - 1] + "…"


# ---------------------------------------------------------------------------
# 1. Trace waterfall & leaf-span analyzer
# ---------------------------------------------------------------------------

def _span_id(span: dict) -> str:
    return str(span.get("span_id") or span.get("spanID") or "").strip()


def _parent_span_id(span: dict) -> str:
    return str(span.get("parent_span_id") or span.get("parentSpanID") or "").strip()


def _span_service(span: dict) -> str:
    svc = str(span.get("service") or span.get("service_name") or "").strip()
    if svc:
        return svc
    res = span.get("resource_attributes") or span.get("resourceAttributes") or {}
    if isinstance(res, dict):
        return str(res.get("service.name") or res.get("guardian.asset") or "").strip()
    return ""


def _span_partition(span: dict) -> str:
    part = str(span.get("partition") or "").strip()
    if part:
        return part
    for container_key in ("resource_attributes", "resourceAttributes", "attributes"):
        attrs = span.get(container_key) or {}
        if isinstance(attrs, dict):
            val = attrs.get("guardian.partition") or attrs.get("guardian_partition") or attrs.get("partition")
            if val:
                return str(val).strip()
    svc = _span_service(span)
    if "." in svc:
        return svc.split(".", 1)[0]
    return ""


def _span_duration_ms(span: dict) -> float:
    if span.get("duration_ms") is not None:
        try:
            return float(span["duration_ms"])
        except (TypeError, ValueError):
            pass
    if span.get("durationMs") is not None:
        try:
            return float(span["durationMs"])
        except (TypeError, ValueError):
            pass
    start = _parse_dt(span.get("start_time") or span.get("startTime") or span.get("startTimeUnixNano"))
    end = _parse_dt(span.get("end_time") or span.get("endTime") or span.get("endTimeUnixNano"))
    if start and end and end >= start:
        return round((end - start).total_seconds() * 1000.0, 2)
    return 0.0


def _span_is_error(span: dict) -> bool:
    code = str(span.get("status_code") or span.get("statusCode") or "").upper()
    if "ERROR" in code:
        return True
    attrs = span.get("attributes") or {}
    if isinstance(attrs, dict):
        if str(attrs.get("error") or "").lower() == "true":
            return True
        rpc_code = str(
            attrs.get("rpc.response.status_code")
            or attrs.get("rpc_response_status_code")
            or ""
        ).upper()
        if rpc_code and rpc_code not in {"OK", "0"}:
            return True
        for key in ("http.response.status_code", "http.status_code", "http_status_code"):
            raw = attrs.get(key)
            if raw is not None:
                try:
                    if int(raw) >= 500:
                        return True
                except (TypeError, ValueError):
                    pass
    return False


def analyze_trace_tree(trace_payload: dict) -> dict[str, Any]:
    """Reconstruct span tree and isolate leaf error spans and slow bottlenecks."""
    if not isinstance(trace_payload, dict):
        return {
            "trace_id": "",
            "span_count": 0,
            "root_duration_ms": 0.0,
            "error_count": 0,
            "leaf_error_spans": [],
            "error_propagation_paths": [],
            "slow_spans": [],
        }
    spans = [s for s in (trace_payload.get("spans") or []) if isinstance(s, dict)]
    trace_id = str(trace_payload.get("trace_id") or trace_payload.get("traceID") or "")
    if not trace_id and spans:
        trace_id = str(spans[0].get("trace_id") or spans[0].get("traceID") or "")
    if not spans:
        return {
            "trace_id": trace_id,
            "span_count": 0,
            "root_duration_ms": 0.0,
            "error_count": 0,
            "leaf_error_spans": [],
            "error_propagation_paths": [],
            "slow_spans": [],
        }

    by_id: dict[str, dict] = {}
    children: dict[str, list[str]] = defaultdict(list)
    roots: list[str] = []
    for idx, span in enumerate(spans):
        sid = _span_id(span) or f"anon-{idx}"
        by_id[sid] = span
    for sid, span in by_id.items():
        pid = _parent_span_id(span)
        if pid and pid in by_id and pid != sid:
            children[pid].append(sid)
        else:
            roots.append(sid)

    root_duration = max((_span_duration_ms(by_id[r]) for r in roots), default=0.0)
    if root_duration <= 0:
        root_duration = max((_span_duration_ms(s) for s in spans), default=0.0)

    error_ids = {sid for sid, span in by_id.items() if _span_is_error(span)}

    def _has_error_descendant(sid: str, visited: set[str] | None = None) -> bool:
        seen = visited or {sid}
        for child_id in children.get(sid, []):
            if child_id in seen:
                continue
            if child_id in error_ids:
                return True
            if _has_error_descendant(child_id, seen | {child_id}):
                return True
        return False

    leaf_ids = [sid for sid in error_ids if not _has_error_descendant(sid)]
    if not leaf_ids and error_ids:
        leaf_ids = list(error_ids)

    def _path_to_root(sid: str) -> list[dict]:
        chain: list[dict] = []
        curr = sid
        seen: set[str] = set()
        while curr and curr in by_id and curr not in seen:
            seen.add(curr)
            chain.append(by_id[curr])
            curr = _parent_span_id(by_id[curr])
        chain.reverse()
        return chain

    leaf_error_spans: list[dict[str, Any]] = []
    propagation_paths: list[str] = []
    for sid in leaf_ids:
        span = by_id[sid]
        attrs = span.get("attributes") if isinstance(span.get("attributes"), dict) else {}
        svc = _span_service(span)
        part = _span_partition(span)
        msg = str(
            span.get("status_message")
            or span.get("statusMessage")
            or attrs.get("exception.message")
            or attrs.get("error.message")
            or ""
        ).strip()
        leaf_error_spans.append(
            {
                "span_id": sid,
                "trace_id": trace_id,
                "partition": part,
                "service": svc or "unknown",
                "name": str(span.get("name") or "span"),
                "status_code": str(span.get("status_code") or span.get("statusCode") or "ERROR"),
                "status_message": _short(msg, 200),
                "duration_ms": _span_duration_ms(span),
                "peer_service": str(
                    attrs.get("peer.service") or attrs.get("net.peer.name") or attrs.get("db.system") or ""
                ),
                "start_time": _iso_utc(_parse_dt(span.get("start_time") or span.get("startTime"))),
            }
        )
        chain = _path_to_root(sid)
        steps = []
        for node in chain:
            n_svc = _span_service(node) or "unknown"
            n_name = str(node.get("name") or "span")
            n_code = str(node.get("status_code") or node.get("statusCode") or "")
            n_msg = str(node.get("status_message") or node.get("statusMessage") or "").strip()
            suffix = f" ({n_msg})" if n_msg else (f" [{n_code}]" if "ERROR" in n_code.upper() else "")
            steps.append(f"{n_svc}:{n_name}{suffix}")
        propagation_paths.append(" -> ".join(steps))

    slow_threshold = max(200.0, root_duration * 0.5) if root_duration > 0 else 500.0
    slow_spans = []
    for sid, span in sorted(by_id.items(), key=lambda kv: _span_duration_ms(kv[1]), reverse=True):
        dur = _span_duration_ms(span)
        if dur >= slow_threshold:
            slow_spans.append(
                {
                    "span_id": sid,
                    "partition": _span_partition(span),
                    "service": _span_service(span) or "unknown",
                    "name": str(span.get("name") or "span"),
                    "duration_ms": dur,
                    "is_error": sid in error_ids,
                }
            )
        if len(slow_spans) >= 5:
            break

    return {
        "trace_id": trace_id,
        "span_count": len(spans),
        "root_duration_ms": round(root_duration, 2),
        "error_count": len(error_ids),
        "leaf_error_spans": leaf_error_spans,
        "error_propagation_paths": propagation_paths[:5],
        "slow_spans": slow_spans,
    }


# ---------------------------------------------------------------------------
# 2. Log template fingerprinter & baseline diff
# ---------------------------------------------------------------------------

def fingerprint_log_message(text: str) -> str:
    cleaned = re.sub(r"\s+", " ", str(text or "")).strip()
    cleaned = _ISO_TS_RE.sub("<TS>", cleaned)
    cleaned = _UUID_RE.sub("<UUID>", cleaned)
    cleaned = _IP_RE.sub("<IP>", cleaned)
    cleaned = _HEX_RE.sub("<HEX>", cleaned)
    cleaned = _NUM_RE.sub("<NUM>", cleaned)
    return cleaned[:240]


def _log_records_from_payload(payload: Any) -> list[dict]:
    """Normalize both /v1/logs/search and Loki /loki/api/v1/query_range payloads."""
    if isinstance(payload, list):
        return [r for r in payload if isinstance(r, dict)]
    if not isinstance(payload, dict):
        return []
    for key in ("results", "logs", "records", "entries"):
        val = payload.get(key)
        if isinstance(val, list):
            return [r for r in val if isinstance(r, dict)]
    data = payload.get("data")
    if isinstance(data, dict):
        result = data.get("result")
        if isinstance(result, list):
            out: list[dict] = []
            for stream in result:
                if not isinstance(stream, dict):
                    continue
                labels = stream.get("stream") if isinstance(stream.get("stream"), dict) else {}
                for item in stream.get("values") or []:
                    if isinstance(item, list) and len(item) >= 2:
                        out.append(
                            {
                                "timestamp": item[0],
                                "line": item[1],
                                "labels": labels,
                                "service": labels.get("service") or labels.get("guardian_component") or "",
                                "partition": labels.get("guardian_partition") or labels.get("partition") or "",
                                "level": labels.get("level") or labels.get("severity_text") or "",
                            }
                        )
            return out
    return []


def _log_text(rec: dict) -> str:
    for key in ("body", "line", "message", "msg", "text", "raw_message"):
        if rec.get(key):
            return str(rec[key])
    return ""


def _log_level(rec: dict) -> str:
    labels = rec.get("labels") if isinstance(rec.get("labels"), dict) else {}
    return str(
        rec.get("severity_text")
        or rec.get("SeverityText")
        or rec.get("level")
        or labels.get("level")
        or labels.get("severity_text")
        or ""
    ).lower()


def _log_service(rec: dict, default_partition: str = "") -> str:
    labels = rec.get("labels") if isinstance(rec.get("labels"), dict) else {}
    attrs = rec.get("attributes") if isinstance(rec.get("attributes"), dict) else {}
    return str(
        rec.get("service")
        or rec.get("Service")
        or labels.get("service")
        or labels.get("guardian_component")
        or attrs.get("service.name")
        or attrs.get("guardian.component")
        or default_partition
        or "unknown"
    ).strip()


def _log_trace_id(rec: dict, text: str) -> str:
    for key in ("trace_id", "TraceID", "traceID"):
        val = str(rec.get(key) or "").strip()
        if val and val != "0" * len(val):
            return val
    for container in ("attributes", "labels"):
        mapping = rec.get(container)
        if isinstance(mapping, dict):
            for key in ("trace_id", "traceID", "traceId"):
                val = str(mapping.get(key) or "").strip()
                if val and val != "0" * len(val):
                    return val
    match = _TRACE_ID_TEXT_RE.search(text or "")
    return match.group(1) if match else ""


def analyze_logs(
    incident_logs: list[dict],
    baseline_logs: list[dict] | None = None,
    *,
    default_partition: str = "",
) -> dict[str, Any]:
    """Deduplicate error logs into templates and diff against baseline."""
    baseline_counts: dict[tuple[str, str], int] = defaultdict(int)
    for rec in baseline_logs or []:
        if not isinstance(rec, dict):
            continue
        text = _log_text(rec)
        if not text:
            continue
        lvl = _log_level(rec)
        if lvl in {"error", "fatal", "panic", "warn", "warning"} or _ERROR_TEXT_RE.search(text):
            svc = _log_service(rec, default_partition)
            tmpl = fingerprint_log_message(text)
            baseline_counts[(svc, tmpl)] += 1

    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    extracted_trace_ids: list[str] = []
    seen_traces: set[str] = set()
    total_errors = 0

    for rec in incident_logs or []:
        if not isinstance(rec, dict):
            continue
        text = _log_text(rec)
        if not text:
            continue
        lvl = _log_level(rec)
        is_err = lvl in {"error", "fatal", "panic", "warn", "warning"} or bool(_ERROR_TEXT_RE.search(text))
        if not is_err:
            continue
        total_errors += 1
        svc = _log_service(rec, default_partition)
        tmpl = fingerprint_log_message(text)
        ts = _parse_dt(rec.get("timestamp") or rec.get("Timestamp") or rec.get("time"))
        tid = _log_trace_id(rec, text)
        if tid and tid not in seen_traces:
            seen_traces.add(tid)
            extracted_trace_ids.append(tid)

        key = (svc, tmpl)
        entry = grouped.get(key)
        if entry is None:
            entry = {
                "service": svc,
                "template": tmpl,
                "level": lvl or "error",
                "count": 0,
                "baseline_count": baseline_counts.get(key, 0),
                "first_seen": ts,
                "last_seen": ts,
                "sample": _short(text, 240),
                "trace_ids": [],
            }
            grouped[key] = entry
        entry["count"] += 1
        if ts is not None:
            if entry["first_seen"] is None or ts < entry["first_seen"]:
                entry["first_seen"] = ts
            if entry["last_seen"] is None or ts > entry["last_seen"]:
                entry["last_seen"] = ts
        if tid and tid not in entry["trace_ids"] and len(entry["trace_ids"]) < 3:
            entry["trace_ids"].append(tid)

    templates: list[dict[str, Any]] = []
    for entry in grouped.values():
        b_cnt = entry["baseline_count"]
        cnt = entry["count"]
        if b_cnt == 0:
            classification = "new_in_incident"
        elif cnt >= max(3, b_cnt * 3):
            classification = "spiking"
        else:
            classification = "pre_existing"
        templates.append(
            {
                "service": entry["service"],
                "template": entry["template"],
                "level": entry["level"],
                "count": cnt,
                "baseline_count": b_cnt,
                "classification": classification,
                "first_seen": _iso_utc(entry["first_seen"]),
                "last_seen": _iso_utc(entry["last_seen"]),
                "sample": entry["sample"],
                "trace_ids": entry["trace_ids"],
            }
        )

    rank = {"new_in_incident": 0, "spiking": 1, "pre_existing": 2}
    templates.sort(key=lambda item: (rank[item["classification"]], -item["count"], item["service"]))
    return {
        "total_records": len(incident_logs or []),
        "error_records": total_errors,
        "templates": templates[:10],
        "trace_ids": extracted_trace_ids[:5],
    }


# ---------------------------------------------------------------------------
# 3. Dynamic metric discovery & before-vs-during delta detector
# ---------------------------------------------------------------------------

def select_partition_metrics(discovered_names: list[str], partition: str) -> list[dict[str, str]]:
    """Choose high-signal PromQL queries based on metrics actually present."""
    names = {str(n).strip() for n in discovered_names if str(n).strip()}
    queries: list[dict[str, str]] = []
    seen: set[str] = set()

    def add(signal: str, promql: str, label: str) -> None:
        if promql not in seen:
            seen.add(promql)
            queries.append({"signal": signal, "promql": promql, "label": label})

    p_filter = f'guardian_partition="{partition}"'

    # Always check universal availability signals (partition + service prefix)
    add("availability", f'up{{{p_filter}}}', "up (partition)")
    add("availability", f'guardian_probe_up{{{p_filter}}}', "guardian_probe_up")
    if "doctor_component_up" in names:
        add("availability", f'doctor_component_up{{{p_filter}}}', "doctor_component_up")
    if not names:
        add("availability", f'up{{service=~"{partition}[.].*"}}', "up (service prefix)")

    # Traffic & errors from discovered HTTP/RPC counters
    http_dur_counts = [
        n for n in ("http_server_request_duration_count", "http_server_request_duration_seconds_count")
        if n in names
    ]
    if http_dur_counts:
        metric = http_dur_counts[0]
        add("traffic", f'sum by (service) (rate({metric}{{{p_filter}}}[5m]))', f"RPS ({metric})")
        add(
            "errors",
            f'sum by (service) (rate({metric}{{{p_filter},http_response_status_code=~"5.."}}[5m]))',
            f"5xx RPS ({metric})",
        )
    elif "http_requests_total" in names or not names:
        add("traffic", f'sum by (service) (rate(http_requests_total{{{p_filter}}}[5m]))', "RPS (http_requests_total)")
        add(
            "errors",
            f'sum by (service) (rate(http_requests_total{{{p_filter},code=~"5.."}}[5m]))'
            f' or sum by (service) (rate(http_requests_total{{{p_filter},status=~"5.."}}[5m]))',
            "5xx RPS (http_requests_total)",
        )

    for err_name in sorted(n for n in names if ("error" in n or "failure" in n) and n.endswith("_total"))[:2]:
        add("errors", f'sum by (service) (rate({err_name}{{{p_filter}}}[5m]))', err_name)

    # Latency from discovered histogram buckets
    buckets = [
        n
        for n in (
            "http_server_request_duration_bucket",
            "http_server_request_duration_seconds_bucket",
            "http_request_duration_seconds_bucket",
        )
        if n in names
    ]
    if not buckets:
        buckets = sorted(n for n in names if n.endswith("_duration_bucket") or n.endswith("_duration_seconds_bucket"))[:1]
    if buckets:
        b = buckets[0]
        add(
            "latency",
            f'histogram_quantile(0.95, sum by (le, service) (rate({b}{{{p_filter}}}[5m])))',
            f"p95 latency ({b})",
        )

    # Saturation from discovered pod/process/runtime metrics
    if "k8s_top_pod_cpu_usage_millicores" in names:
        add("saturation", f'max by (k8s_pod_name, service) (k8s_top_pod_cpu_usage_millicores{{{p_filter}}})', "pod CPU millicores")
    elif "container_cpu_usage_seconds_total" in names:
        add("saturation", f'sum by (pod, service) (rate(container_cpu_usage_seconds_total{{{p_filter}}}[5m]))', "container CPU")
    elif "process_cpu_seconds_total" in names or not names:
        add("saturation", f'sum by (service) (rate(process_cpu_seconds_total{{{p_filter}}}[5m]))', "process CPU")

    if "k8s_top_pod_memory_working_set_bytes" in names:
        add("saturation", f'max by (k8s_pod_name, service) (k8s_top_pod_memory_working_set_bytes{{{p_filter}}})', "pod memory")
    elif "process_resident_memory_bytes" in names:
        add("saturation", f'max by (service) (process_resident_memory_bytes{{{p_filter}}})', "process RSS")

    return queries[:10]


def _extract_series_points(series: dict) -> list[tuple[float, float]]:
    pts: list[tuple[float, float]] = []
    if isinstance(series.get("values"), list):
        for pair in series["values"]:
            if isinstance(pair, list) and len(pair) >= 2:
                try:
                    val = float(pair[1])
                    if val == val:  # exclude NaN
                        pts.append((float(pair[0]), val))
                except (TypeError, ValueError):
                    continue
    elif isinstance(series.get("value"), list) and len(series["value"]) >= 2:
        try:
            val = float(series["value"][1])
            if val == val:
                pts.append((float(series["value"][0]), val))
        except (TypeError, ValueError):
            pass
    return pts


def analyze_metric_deltas(
    query_results: list[dict[str, Any]],
    onset: datetime,
) -> dict[str, Any]:
    """Compare baseline (before onset) vs incident (at/after onset) for every series."""
    onset_ts = onset.timestamp()
    anomalies: list[dict[str, Any]] = []
    down_services: list[dict[str, Any]] = []
    summaries: list[str] = []

    for entry in query_results:
        signal = str(entry.get("signal") or "metric")
        promql = str(entry.get("promql") or "")
        payload = entry.get("payload") or {}
        data = payload.get("data") if isinstance(payload, dict) else None
        result = data.get("result") if isinstance(data, dict) else None
        if not isinstance(result, list):
            continue

        for series in result:
            if not isinstance(series, dict):
                continue
            metric = series.get("metric") or {}
            service = str(
                metric.get("service")
                or metric.get("guardian_service_full")
                or metric.get("guardian_asset")
                or metric.get("k8s_pod_name")
                or metric.get("pod")
                or ""
            ).strip()
            partition = str(metric.get("guardian_partition") or metric.get("partition") or "").strip()
            pts = _extract_series_points(series)
            if not pts:
                continue

            before = [v for ts, v in pts if ts < onset_ts]
            during = [v for ts, v in pts if ts >= onset_ts]
            if not during:
                during = [v for _, v in pts]
            baseline_avg = sum(before) / len(before) if before else None
            inc_avg = sum(during) / len(during)
            inc_max = max(during)
            inc_min = min(during)

            ratio = None
            delta_pct = None
            if baseline_avg is not None and baseline_avg > 1e-9:
                ratio = inc_avg / baseline_avg
                delta_pct = ((inc_avg - baseline_avg) / baseline_avg) * 100.0

            is_anomaly = False
            reason = ""
            if signal == "availability" or promql.startswith(("up{", "guardian_probe_up{", "doctor_component_up{")):
                if inc_min == 0.0:
                    is_anomaly = True
                    reason = (
                        f"target went down (1 -> 0)"
                        if (baseline_avg is not None and baseline_avg > 0.5)
                        else "target down (= 0)"
                    )
                    down_services.append({"partition": partition, "service": service, "query": promql, "reason": reason})
            elif signal == "errors":
                if inc_max > 0 and (baseline_avg is None or baseline_avg <= 1e-9 or (ratio is not None and ratio >= 2.0)):
                    is_anomaly = True
                    reason = (
                        f"errors jumped from {baseline_avg:.3g} to {inc_avg:.3g}/s"
                        if baseline_avg is not None
                        else f"errors active ({inc_avg:.3g}/s)"
                    )
            elif signal == "latency":
                if inc_avg > 0 and ratio is not None and ratio >= 1.5:
                    is_anomaly = True
                    reason = f"p95 latency +{delta_pct:.0f}% ({baseline_avg:.3g} -> {inc_avg:.3g})"
            elif signal == "saturation":
                if ratio is not None and ratio >= 2.0 and inc_avg > 0:
                    is_anomaly = True
                    reason = f"saturation +{delta_pct:.0f}% ({baseline_avg:.3g} -> {inc_avg:.3g})"

            if is_anomaly:
                item = {
                    "signal": signal,
                    "partition": partition,
                    "service": service,
                    "query": promql,
                    "baseline_avg": round(baseline_avg, 4) if baseline_avg is not None else None,
                    "incident_avg": round(inc_avg, 4),
                    "incident_max": round(inc_max, 4),
                    "delta_pct": round(delta_pct, 1) if delta_pct is not None else None,
                    "reason": reason,
                }
                anomalies.append(item)
                summaries.append(f"{service or partition or signal}: {reason}")

    return {
        "anomalies": anomalies[:10],
        "down_services": down_services[:10],
        "summaries": summaries[:10],
    }


# ---------------------------------------------------------------------------
# 4. Guardian state, rollout, and intent activity analyzer
# ---------------------------------------------------------------------------

_UNHEALTHY_TOKENS = {"failing", "failed", "degraded", "drifted", "attention", "error", "unhealthy", "critical", "down"}


def analyze_guardian_state(
    partition: str,
    detail: dict | None,
    rollouts_payload: dict | None,
    history_payload: dict | None,
    intent_activities: dict[str, dict] | None,
    onset: datetime,
) -> dict[str, Any]:
    """Parse real Guardian detail, rollouts, history, and intent activity."""
    detail = detail if isinstance(detail, dict) else {}
    health_obj = detail.get("health") if isinstance(detail.get("health"), dict) else {}
    health_status = str(
        health_obj.get("status")
        or health_obj.get("displayStatus")
        or (detail.get("health") if isinstance(detail.get("health"), str) else "")
        or "unknown"
    ).lower()

    unhealthy_intents: list[str] = []
    drifted_intents: list[str] = []
    failing_assets: list[str] = []
    failure_messages: list[str] = []

    # Support both real Guardian `intents[]` and simplified test shapes
    for key in ("drifted_intents", "driftedIntents"):
        for v in detail.get(key) or []:
            if str(v) not in drifted_intents:
                drifted_intents.append(str(v))
    for key in ("failing_assets", "failingAssets", "unhealthy_assets"):
        for v in detail.get(key) or []:
            if str(v) not in failing_assets:
                failing_assets.append(str(v))

    for intent in detail.get("intents") or []:
        if not isinstance(intent, dict):
            continue
        iname = str(intent.get("name") or "").strip()
        istatus = str(intent.get("status") or intent.get("displayStatus") or "").lower()
        ihealth = str(intent.get("health") or "").lower()
        isum = str(intent.get("summary") or "").strip()
        if "drift" in istatus or "drift" in ihealth or "drift" in isum.lower():
            if iname and iname not in drifted_intents:
                drifted_intents.append(iname)
        if any(tok in istatus or tok in ihealth for tok in _UNHEALTHY_TOKENS):
            if iname and iname not in unhealthy_intents:
                unhealthy_intents.append(iname)
            if isum:
                failure_messages.append(f"intent {iname}: {_short(isum, 220)}")
        for asset in intent.get("assets") or []:
            if not isinstance(asset, dict):
                continue
            aname = str(asset.get("name") or "").strip()
            astatus = str(asset.get("status") or asset.get("displayStatus") or "").lower()
            ahealth = str(asset.get("health") or asset.get("observedHealth") or "").lower()
            asum = str(asset.get("summary") or "").strip()
            if any(tok in astatus or tok in ahealth for tok in _UNHEALTHY_TOKENS):
                label = f"{partition}.{iname}.{aname}" if iname and aname else (aname or iname)
                if label and label not in failing_assets:
                    failing_assets.append(label)
                if asum:
                    failure_messages.append(f"asset {label}: {_short(asum, 220)}")

    # Parse intent activity drill-downs
    for iname, act in (intent_activities or {}).items():
        if not isinstance(act, dict):
            continue
        for key in ("error", "lastError", "lastTaskError", "summary"):
            val = str(act.get(key) or "").strip()
            if val and any(tok in val.lower() for tok in ("error", "fail", "invalid", "drift", "backoff", "oom")):
                msg = f"intent {iname} activity: {_short(val, 240)}"
                if msg not in failure_messages:
                    failure_messages.append(msg)
        logs = act.get("lastTaskLogs") or act.get("logs") or []
        if isinstance(logs, list):
            for line in logs[-5:]:
                s = str(line or "").strip()
                if s and _ERROR_TEXT_RE.search(s):
                    msg = f"intent {iname} task log: {_short(s, 240)}"
                    if msg not in failure_messages:
                        failure_messages.append(msg)

    # Correlate rollouts against onset
    rollouts_list = []
    if isinstance(rollouts_payload, dict):
        rollouts_list = rollouts_payload.get("rollouts") or []
    elif isinstance(rollouts_payload, list):
        rollouts_list = rollouts_payload

    changes: list[ChangeCorrelation] = []
    for r in rollouts_list:
        if not isinstance(r, dict):
            continue
        ts = _parse_dt(r.get("appliedAt") or r.get("createdAt") or r.get("timestamp"))
        mins_before = round((onset - ts).total_seconds() / 60.0, 1) if ts else None
        if mins_before is not None and (mins_before < -10.0 or mins_before > 120.0):
            continue
        intent = str(r.get("intent") or "").strip()
        rev = str(r.get("deploymentRevision") or r.get("revision") or "").strip()
        r_health = str(r.get("healthStatus") or r.get("healthText") or "").strip()
        rollback = bool(r.get("rollback"))
        rb_reason = str(r.get("rollbackReason") or "").strip()
        assets_str = []
        for a in (r.get("assets") or [])[:6]:
            if isinstance(a, dict):
                aname = str(a.get("name") or "")
                ver = str(a.get("version") or "")
                chg = str(a.get("change") or "")
                assets_str.append(f"{aname}@{ver} ({chg})" if ver else f"{aname} ({chg})")
        summary = str(r.get("healthSummary") or r.get("summary") or "").strip()
        if not summary:
            timing = (
                f"{abs(mins_before):.1f}m {'before' if (mins_before or 0) >= 0 else 'after'} onset"
                if mins_before is not None
                else "recent"
            )
            summary = f"Rollout {rev or '?'} on {intent or partition} ({timing})"
        changes.append(
            ChangeCorrelation(
                intent=intent,
                revision=rev,
                applied_at=_iso_utc(ts),
                minutes_before_onset=mins_before,
                assets=assets_str,
                health_status=r_health,
                rollback=rollback,
                rollback_reason=rb_reason,
                summary=_short(summary, 240),
            )
        )

    changes.sort(
        key=lambda c: abs(c.minutes_before_onset) if c.minutes_before_onset is not None else 999.0
    )

    # Also extract deployment timestamps & error events from Guardian history
    history_events: list[dict[str, Any]] = []
    if isinstance(history_payload, dict):
        for ev in (history_payload.get("events") or [])[:20]:
            if isinstance(ev, dict):
                history_events.append(ev)
        # Fallback if /rollouts unavailable: synthesize changes from deployments[]
        if not changes:
            for dep in (history_payload.get("deployments") or [])[:10]:
                if not isinstance(dep, dict):
                    continue
                ts = _parse_dt(dep.get("appliedAt") or dep.get("createdAt") or dep.get("timestamp"))
                mins_before = round((onset - ts).total_seconds() / 60.0, 1) if ts else None
                if mins_before is not None and (-10.0 <= mins_before <= 120.0):
                    changes.append(
                        ChangeCorrelation(
                            intent=str(dep.get("intent") or ""),
                            revision=str(dep.get("revision") or dep.get("deploymentRevision") or ""),
                            applied_at=_iso_utc(ts),
                            minutes_before_onset=mins_before,
                            health_status=str(dep.get("status") or ""),
                            summary=_short(dep.get("summary") or f"Deployment {dep.get('revision') or ''}", 220),
                        )
                    )

    if failing_assets or unhealthy_intents:
        if health_status in {"unknown", "healthy", "ok"}:
            health_status = "failing" if failing_assets else "degraded"

    return {
        "health_status": health_status,
        "unhealthy_intents": unhealthy_intents,
        "drifted_intents": drifted_intents,
        "failing_assets": failing_assets,
        "failure_messages": failure_messages[:8],
        "changes": changes[:5],
        "history_events": history_events,
    }


# ---------------------------------------------------------------------------
# 5. Multi-signal correlator, candidate ranker, causal chain & timeline
# ---------------------------------------------------------------------------

@dataclass
class CorrelationBundle:
    partition: str
    affected_service: str
    onset: datetime
    candidates: list[RootCauseCandidate] = field(default_factory=list)
    causal_chain: list[CausalStep] = field(default_factory=list)
    correlated_timeline: list[TimelineItem] = field(default_factory=list)
    change_correlations: list[ChangeCorrelation] = field(default_factory=list)
    slo_impacts: list[SLOImpact] = field(default_factory=list)
    evidence: list[EvidenceRecord] = field(default_factory=list)
    golden_signals: list[GoldenSignalCoverage] = field(default_factory=list)
    improvements: list[ObservabilityGap] = field(default_factory=list)
    deep_links: list[DeepLink] = field(default_factory=list)
    follow_ups: list[FollowUpAction] = field(default_factory=list)
    trace_analyses: list[dict[str, Any]] = field(default_factory=list)
    log_analysis: dict[str, Any] = field(default_factory=dict)
    metric_analysis: dict[str, Any] = field(default_factory=dict)
    guardian_analysis: dict[str, Any] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    top_confidence: float = 0.0
    brief_text: str = ""


def _parse_slo_impacts(slos: list[dict]) -> list[SLOImpact]:
    impacts: list[SLOImpact] = []
    for slo in slos or []:
        if not isinstance(slo, dict):
            continue
        status_obj = slo.get("status") if isinstance(slo.get("status"), dict) else {}
        state = str(
            status_obj.get("state")
            or slo.get("state")
            or (slo.get("status") if isinstance(slo.get("status"), str) else "")
            or ""
        ).lower()
        def _flt(val: Any) -> float | None:
            try:
                return float(val) if val is not None else None
            except (TypeError, ValueError):
                return None
        objective = _flt(slo.get("objective"))
        impacts.append(
            SLOImpact(
                slo_id=str(slo.get("id") or slo.get("slo_id") or ""),
                name=str(slo.get("name") or slo.get("id") or ""),
                service=str(slo.get("service") or ""),
                status=state or "unknown",
                objective=99.0 if objective is None else objective,
                current_sli=_flt(status_obj.get("sli") or status_obj.get("currentSli") or slo.get("current_sli")),
                budget_remaining=_flt(
                    status_obj.get("budgetRemaining")
                    or status_obj.get("budget_remaining")
                    or slo.get("budget_remaining")
                ),
                fast_burn=_flt(status_obj.get("fastBurn") or status_obj.get("fast_burn") or slo.get("fast_burn")),
                slow_burn=_flt(status_obj.get("slowBurn") or status_obj.get("slow_burn") or slo.get("slow_burn")),
            )
        )
    impacts.sort(
        key=lambda s: (
            0 if s.status in {"exhausted", "fast_burn"} else (1 if s.status == "slow_burn" else 2),
            s.budget_remaining if s.budget_remaining is not None else 100.0,
        )
    )
    return impacts[:6]


def _parse_failing_probes(probes_payload: dict | None, partition: str) -> list[dict[str, Any]]:
    if not isinstance(probes_payload, dict):
        return []
    out: list[dict[str, Any]] = []
    for p in probes_payload.get("probes") or []:
        if not isinstance(p, dict):
            continue
        ok = p.get("healthy")
        status = str(p.get("status") or "").lower()
        failing = (ok is False) or status in {"failing", "failed", "down", "error", "unhealthy"}
        if not failing:
            continue
        p_part = str(p.get("partition") or "").strip()
        target_part = str(p.get("targetPartition") or p.get("target_partition") or p_part).strip()
        if partition and p_part != partition and target_part != partition:
            continue
        out.append(
            {
                "name": str(p.get("name") or p.get("probe") or "probe"),
                "partition": p_part or partition,
                "target_partition": target_part or p_part or partition,
                "target_service": str(p.get("targetService") or p.get("service") or p.get("target") or ""),
                "error": _short(p.get("error") or p.get("message") or p.get("statusText") or status, 220),
                "http_status": p.get("statusCode") or p.get("httpStatus"),
                "checked_at": _iso_utc(_parse_dt(p.get("checkedAt") or p.get("checked_at"))),
            }
        )
    return out[:10]


def _build_deep_links(
    partition: str,
    onset: datetime,
    end: datetime,
    trace_analyses: list[dict],
    changes: list[ChangeCorrelation],
    slos: list[SLOImpact],
) -> list[DeepLink]:
    links: list[DeepLink] = []
    from_str = _iso_utc(onset - timedelta(minutes=5))
    to_str = _iso_utc(end)
    if partition:
        links.append(
            DeepLink(
                label=f"Doctor Logs ({partition})",
                product="doctor",
                path=f"/logs?partition={partition}&from={from_str}&to={to_str}",
            )
        )
        links.append(
            DeepLink(
                label=f"Guardian Partition ({partition})",
                product="guardian",
                path=f"/?partition={partition}" + ("&panel=rollouts" if changes else ""),
            )
        )
    for ta in trace_analyses[:1]:
        tid = ta.get("trace_id")
        if tid:
            links.append(
                DeepLink(
                    label=f"Trace {str(tid)[:12]}",
                    product="doctor",
                    path=f"/traces/{tid}",
                )
            )
    if any(s.status in {"fast_burn", "slow_burn", "exhausted"} for s in slos):
        links.append(
            DeepLink(
                label="Doctor SLOs",
                product="doctor",
                path=f"/slos?partition={partition}" if partition else "/slos",
            )
        )
    return links[:5]


def build_deep_link_url(product: str, path: str) -> str:
    key = "doctor_public_url" if product == "doctor" else "guardian_public_url"
    base = str(get_runtime(key) or "").strip().rstrip("/")
    return f"{base}{path}" if base else path


def correlate_candidates(
    *,
    partition: str,
    affected_service: str,
    onset: datetime,
    end: datetime,
    alerts: list[dict],
    fleet_alerts: list[dict],
    fleet_topology: dict,
    trace_analyses: list[dict],
    log_analysis: dict,
    metric_analysis: dict,
    guardian_analysis: dict,
    failing_probes: list[dict],
    slos: list[dict],
    evidence: list[EvidenceRecord],
    evidence_ids_by_tag: dict[str, list[str]] | None = None,
    errors: list[str] | None = None,
    max_candidates: int = 5,
) -> CorrelationBundle:
    """Fuse all 6 independent signals into ranked candidates, causal chain, and timeline."""
    tags = evidence_ids_by_tag or {}
    errors = list(errors or [])

    # Accumulator per (partition, service)
    acc: dict[tuple[str, str], dict[str, Any]] = {}

    def _slot(cand_part: str, cand_svc: str, relation: str = "") -> dict[str, Any]:
        p = (cand_part or partition).strip()
        s = (cand_svc or p).strip()
        key = (p, s)
        if key not in acc:
            acc[key] = {
                "partition": p,
                "service": s,
                "relation": relation or ("cross_partition_target" if p != partition else "local"),
                "signals": {},
            }
        elif relation and acc[key]["relation"] == "local":
            acc[key]["relation"] = relation
        return acc[key]

    def _add_signal(
        slot: dict[str, Any],
        sig_name: str,
        weight: float,
        summary: str,
        ev_ids: list[str],
    ) -> None:
        existing = slot["signals"].get(sig_name)
        if existing is None or weight > existing.weight:
            slot["signals"][sig_name] = SignalContribution(
                signal=sig_name,  # type: ignore[arg-type]
                weight=round(min(1.0, weight), 3),
                summary=_short(summary, 200),
                evidence_ids=list(dict.fromkeys(ev_ids))[:5],
            )

    # Signal 1: Trace leaf-error spans
    trace_ev = tags.get("trace", [])
    for ta in trace_analyses:
        for leaf in ta.get("leaf_error_spans") or []:
            lp = str(leaf.get("partition") or partition).strip()
            ls = str(leaf.get("service") or lp).strip()
            rel = "downstream_dependency" if lp != partition else "local"
            slot = _slot(lp, ls, rel)
            msg = leaf.get("status_message") or leaf.get("name") or "error span"
            _add_signal(
                slot,
                "trace_leaf",
                0.42,
                f"leaf error span `{leaf.get('name')}` ({msg}) in trace {str(leaf.get('trace_id'))[:12]}",
                trace_ev,
            )

    # Signal 2: Guardian rollouts & intent activity failures
    rollout_ev = tags.get("rollout", []) + tags.get("guardian", [])
    changes: list[ChangeCorrelation] = list(guardian_analysis.get("changes") or [])
    for ch in changes[:3]:
        mins = ch.minutes_before_onset
        is_close = mins is not None and -5.0 <= mins <= 25.0
        bad_health = ch.rollback or any(
            tok in ch.health_status.lower() for tok in _UNHEALTHY_TOKENS
        )
        weight = 0.35 if (is_close and bad_health) else (0.30 if is_close else 0.18)
        svc = f"{partition}.{ch.intent}" if ch.intent else (affected_service or partition)
        slot = _slot(partition, svc, "local")
        _add_signal(
            slot,
            "rollout_change",
            weight,
            ch.summary or f"Rollout {ch.revision} on {ch.intent}",
            rollout_ev,
        )
    for asset in (guardian_analysis.get("failing_assets") or [])[:3]:
        slot = _slot(partition, asset, "local")
        _add_signal(
            slot,
            "topology_probe",
            0.25,
            f"Guardian reports failing asset `{asset}`",
            tags.get("guardian", []),
        )
    if guardian_analysis.get("failure_messages") and not changes:
        slot = _slot(partition, affected_service or partition, "local")
        _add_signal(
            slot,
            "rollout_change",
            0.28,
            guardian_analysis["failure_messages"][0],
            tags.get("guardian", []),
        )

    # Signal 3: Directed dependency topology + alert target labels + failing probes
    topo_ev = tags.get("topology", [])
    for alert in alerts:
        tp = str(alert.get("target_partition") or "").strip()
        tsvc = str(alert.get("target_service") or "").strip()
        if tp and tp != partition:
            slot = _slot(tp, tsvc or tp, "cross_partition_target")
            _add_signal(
                slot,
                "topology_probe",
                0.35,
                f"alert `{alert.get('alertname')}` explicitly targets {tsvc or tp}",
                topo_ev,
            )

    # Directed traversal (from -> to) from local seeds
    nodes = fleet_topology.get("nodes") if isinstance(fleet_topology, dict) else []
    edges = fleet_topology.get("edges") if isinstance(fleet_topology, dict) else []
    if isinstance(nodes, list) and isinstance(edges, list) and nodes:
        seeds: set[str] = set()
        for node in nodes:
            if not isinstance(node, dict):
                continue
            np = str(node.get("partition") or "")
            nname = str(node.get("name") or node.get("asset") or "")
            if np != partition:
                continue
            if not affected_service or affected_service == partition or (nname and (affected_service.endswith(nname) or nname in affected_service)):
                seeds.add(str(node.get("id") or nname))

        outgoing: dict[str, list[tuple[str, str]]] = defaultdict(list)
        for edge in edges:
            if not isinstance(edge, dict):
                continue
            src = str(edge.get("from") or "")
            dst = str(edge.get("to") or "")
            rel = str(edge.get("relation") or "depends_on")
            if src and dst:
                outgoing[src].append((dst, rel))

        by_id = {
            str(n.get("id") or n.get("name")): n for n in nodes if isinstance(n, dict)
        }
        seen_nodes = set(seeds)
        frontier = set(seeds)
        for depth in (1, 2):
            next_frontier: set[str] = set()
            for nid in frontier:
                for dst, rel in outgoing.get(nid, []):
                    if dst in seen_nodes:
                        continue
                    seen_nodes.add(dst)
                    next_frontier.add(dst)
                    node = by_id.get(dst)
                    if not node:
                        continue
                    np = str(node.get("partition") or "").strip()
                    if not np:
                        continue
                    svc = str(node.get("asset") or node.get("name") or dst)
                    health_obj = node.get("health") if isinstance(node.get("health"), dict) else {}
                    health_lvl = str(health_obj.get("level") or node.get("status") or "").lower()
                    is_unhealthy = health_lvl in _UNHEALTHY_TOKENS
                    w = (0.28 if depth == 1 else 0.16) + (0.12 if is_unhealthy else 0.0)
                    cand_rel = "downstream_dependency" if np != partition else "local"
                    slot = _slot(np, svc, cand_rel)
                    _add_signal(
                        slot,
                        "topology_probe",
                        w,
                        f"downstream `{rel}` dependency (depth {depth})"
                        + (f" [{health_lvl}]" if health_lvl else ""),
                        topo_ev,
                    )
            frontier = next_frontier

    probe_ev = tags.get("probe", [])
    for pr in failing_probes:
        tp = str(pr.get("target_partition") or partition)
        ts = str(pr.get("target_service") or pr.get("name") or tp)
        slot = _slot(tp, ts, "cross_partition_target" if tp != partition else "local")
        _add_signal(
            slot,
            "topology_probe",
            0.30,
            f"synthetic probe `{pr['name']}` failing: {pr['error']}",
            probe_ev,
        )

    # Signal 4: Fleet alert temporal precedence
    alert_ev = tags.get("alert", [])
    for fa in fleet_alerts:
        if str(fa.get("status") or "firing") not in {"firing", "pending"}:
            continue
        fp = str(fa.get("partition") or "").strip()
        fs = str(fa.get("service") or fp).strip()
        f_start = _parse_dt(fa.get("starts_at"))
        if not fp or fp == partition:
            continue
        if f_start and f_start < onset:
            delta_s = (onset - f_start).total_seconds()
            if delta_s <= 3600:
                slot = _slot(fp, fs, "downstream_dependency")
                _add_signal(
                    slot,
                    "alert_precedence",
                    0.26,
                    f"alert `{fa.get('alertname')}` fired {int(delta_s)}s before `{partition}` onset",
                    alert_ev,
                )
        elif fp in {c["partition"] for c in acc.values()}:
            slot = _slot(fp, fs, "downstream_dependency")
            _add_signal(
                slot,
                "alert_precedence",
                0.14,
                f"concurrent firing alert `{fa.get('alertname')}` on `{fp}`",
                alert_ev,
            )

    # Signal 5: Log template spikes / newly emerged errors
    log_ev = tags.get("log", [])
    for tmpl in (log_analysis.get("templates") or [])[:5]:
        cls = tmpl.get("classification")
        svc = str(tmpl.get("service") or affected_service or partition)
        cand_p = svc.split(".", 1)[0] if "." in svc and svc.split(".", 1)[0] in {partition} else partition
        slot = _slot(cand_p, svc, "local")
        w = 0.25 if cls == "new_in_incident" else (0.18 if cls == "spiking" else 0.10)
        _add_signal(
            slot,
            "log_spike",
            w,
            f"{cls.replace('_', ' ')} ({tmpl.get('count')}x): {tmpl.get('template')}",
            log_ev,
        )

    # Signal 6: Metric change-point shifts & down targets
    metric_ev = tags.get("metric", [])
    for anom in (metric_analysis.get("anomalies") or [])[:6]:
        ap = str(anom.get("partition") or partition).strip()
        asvc = str(anom.get("service") or ap).strip()
        rel = "cross_partition_target" if ap != partition else "local"
        slot = _slot(ap, asvc, rel)
        w = 0.28 if anom.get("signal") == "availability" else 0.20
        _add_signal(
            slot,
            "metric_shift",
            w,
            str(anom.get("reason") or "metric anomaly"),
            metric_ev,
        )

    # Fallback local candidate when nothing else triggered
    if not acc:
        slot = _slot(partition, affected_service or partition, "local")
        _add_signal(
            slot,
            "alert_precedence",
            0.20,
            f"alerting service `{affected_service or partition}` (no corroborating telemetry yet)",
            alert_ev,
        )

    # Compute final ranked candidates & calibrated confidence
    ranked: list[RootCauseCandidate] = []
    for slot in acc.values():
        sigs: list[SignalContribution] = list(slot["signals"].values())
        sigs.sort(key=lambda s: s.weight, reverse=True)
        raw_score = min(1.0, sum(s.weight for s in sigs))
        # Calibrate confidence by independent corroboration
        n_sigs = len(sigs)
        has_strong = any(s.signal in {"trace_leaf", "rollout_change"} and s.weight >= 0.30 for s in sigs)
        if n_sigs >= 3 or (n_sigs >= 2 and has_strong and raw_score >= 0.60):
            conf = min(0.95, max(raw_score, 0.72 + 0.06 * (n_sigs - 2)))
        elif n_sigs == 2:
            conf = min(0.80, max(0.50, raw_score * 0.92))
        elif has_strong:
            conf = min(0.70, max(0.45, raw_score))
        else:
            conf = min(0.48, raw_score)
        rationale = "; ".join(f"[{s.signal}] {s.summary}" for s in sigs[:3])
        ranked.append(
            RootCauseCandidate(
                partition=slot["partition"],
                service=slot["service"],
                score=round(raw_score, 3),
                confidence=round(conf, 3),
                rationale=rationale,
                relation=slot["relation"],
                signals=sigs,
            )
        )

    ranked.sort(key=lambda c: (c.score, c.confidence), reverse=True)
    ranked = ranked[:max_candidates]

    top = ranked[0] if ranked else None
    slo_impacts = _parse_slo_impacts(slos)

    # Build Causal Chain
    causal_chain: list[CausalStep] = []
    if changes:
        ch = changes[0]
        causal_chain.append(
            CausalStep(
                stage="change",
                timestamp=ch.applied_at or None,
                partition=partition,
                service=f"{partition}.{ch.intent}" if ch.intent else partition,
                summary=ch.summary,
                evidence_ids=rollout_ev[:2],
            )
        )
    if top:
        top_ev = [eid for sig in top.signals for eid in sig.evidence_ids]
        causal_chain.append(
            CausalStep(
                stage="root_cause",
                timestamp=_iso_utc(onset),
                partition=top.partition,
                service=top.service,
                summary=top.rationale,
                evidence_ids=list(dict.fromkeys(top_ev))[:4],
            )
        )
    for ta in trace_analyses[:1]:
        paths = ta.get("error_propagation_paths") or []
        if paths:
            causal_chain.append(
                CausalStep(
                    stage="propagation",
                    timestamp=None,
                    partition=partition,
                    service=affected_service or partition,
                    summary=f"Trace call chain: {paths[0]}",
                    evidence_ids=trace_ev[:2],
                )
            )
    if alerts:
        first_a = alerts[0]
        causal_chain.append(
            CausalStep(
                stage="symptom",
                timestamp=_iso_utc(_parse_dt(first_a.get("starts_at")) or onset),
                partition=partition,
                service=affected_service or partition,
                summary=f"Alert `{first_a.get('alertname')}` ({first_a.get('severity')}) firing on {affected_service or partition}",
                evidence_ids=alert_ev[:2],
            )
        )
    burning_slos = [s for s in slo_impacts if s.status in {"fast_burn", "slow_burn", "exhausted"}]
    if burning_slos:
        s0 = burning_slos[0]
        causal_chain.append(
            CausalStep(
                stage="impact",
                timestamp=_iso_utc(end),
                partition=partition,
                service=s0.service or affected_service,
                summary=f"SLO `{s0.name}` in {s0.status}"
                + (f" ({s0.budget_remaining:.1f}% budget remaining)" if s0.budget_remaining is not None else ""),
                evidence_ids=tags.get("slo", [])[:2],
            )
        )

    # Assemble chronological Correlated Timeline
    timeline: list[TimelineItem] = []
    for ch in changes[:4]:
        if ch.applied_at:
            timeline.append(
                TimelineItem(
                    ts=ch.applied_at,
                    kind="rollout",
                    partition=partition,
                    service=f"{partition}.{ch.intent}" if ch.intent else partition,
                    title=f"Rollout {ch.revision or ''} ({ch.intent or partition})".strip(),
                    detail=ch.summary,
                    severity="warning" if ch.rollback or any(t in ch.health_status.lower() for t in _UNHEALTHY_TOKENS) else "info",
                    evidence_id=rollout_ev[0] if rollout_ev else "",
                )
            )
    for a in [*alerts[:5], *fleet_alerts[:5]]:
        ts = _iso_utc(_parse_dt(a.get("starts_at")))
        if ts:
            timeline.append(
                TimelineItem(
                    ts=ts,
                    kind="alert",
                    partition=str(a.get("partition") or partition),
                    service=str(a.get("service") or ""),
                    title=f"Alert {a.get('alertname')} firing",
                    detail=str((a.get("annotations") or {}).get("summary") or ""),
                    severity=str(a.get("severity") or "warning"),
                    evidence_id=alert_ev[0] if alert_ev else "",
                )
            )
    for tmpl in (log_analysis.get("templates") or [])[:4]:
        if tmpl.get("first_seen"):
            timeline.append(
                TimelineItem(
                    ts=str(tmpl["first_seen"]),
                    kind="log_spike",
                    partition=partition,
                    service=str(tmpl.get("service") or ""),
                    title=f"{tmpl.get('classification', 'error').replace('_', ' ')} log ({tmpl.get('count')}x)",
                    detail=str(tmpl.get("sample") or tmpl.get("template") or ""),
                    severity="error",
                    evidence_id=log_ev[0] if log_ev else "",
                )
            )
    for ta in trace_analyses[:2]:
        for leaf in (ta.get("leaf_error_spans") or [])[:2]:
            if leaf.get("start_time"):
                timeline.append(
                    TimelineItem(
                        ts=str(leaf["start_time"]),
                        kind="trace_error",
                        partition=str(leaf.get("partition") or partition),
                        service=str(leaf.get("service") or ""),
                        title=f"Leaf span error: {leaf.get('name')}",
                        detail=str(leaf.get("status_message") or ""),
                        severity="error",
                        evidence_id=trace_ev[0] if trace_ev else "",
                    )
                )
    for pr in failing_probes[:3]:
        if pr.get("checked_at"):
            timeline.append(
                TimelineItem(
                    ts=str(pr["checked_at"]),
                    kind="probe_failure",
                    partition=str(pr.get("partition") or partition),
                    service=str(pr.get("target_service") or ""),
                    title=f"Probe {pr['name']} failed",
                    detail=str(pr.get("error") or ""),
                    severity="critical",
                    evidence_id=probe_ev[0] if probe_ev else "",
                )
            )
    # Deduplicate timeline items by (ts, kind, title) and sort
    dedup_tl: dict[tuple[str, str, str], TimelineItem] = {}
    for item in timeline:
        dedup_tl.setdefault((item.ts, item.kind, item.title), item)
    sorted_timeline = sorted(dedup_tl.values(), key=lambda i: i.ts)[:25]

    # Golden Signals coverage
    metric_ev_records = [e for e in evidence if e.kind == "metric"]
    def _sig_cov(sig: str, rec_query: str) -> GoldenSignalCoverage:
        matched = [
            e for e in metric_ev_records
            if (e.metadata.get("signal") == sig) or sig in e.query.lower()
        ]
        if sig == "latency":
            matched = [e for e in metric_ev_records if e.metadata.get("signal") == "latency" or "histogram_quantile" in e.query]
            trace_ok = [e for e in evidence if e.kind == "trace" and not e.empty]
            if matched:
                has_data = any(not e.empty for e in matched)
                return GoldenSignalCoverage(
                    signal="latency",
                    covered=True,
                    status="covered_with_data" if has_data else "covered_zero",
                    evidence=[e.query for e in matched[:3]],
                    recommended_query=rec_query,
                )
            if trace_ok:
                return GoldenSignalCoverage(
                    signal="latency",
                    covered=True,
                    status="covered_with_data",
                    evidence=[e.query for e in trace_ok[:2]],
                    recommended_query=rec_query,
                )
            return GoldenSignalCoverage(
                signal="latency",
                covered=False,
                status="gap",
                gap="No latency histogram metric or trace duration spans found.",
                recommended_query=rec_query,
            )
        if sig == "errors":
            err_logs = log_analysis.get("error_records", 0)
            err_traces = sum(ta.get("error_count", 0) for ta in trace_analyses)
            if matched or err_logs or err_traces:
                ev_list = [e.query for e in matched[:2]]
                if err_logs:
                    ev_list.append(f"{err_logs} error log(s)")
                if err_traces:
                    ev_list.append(f"{err_traces} error span(s)")
                has_data = any(not e.empty for e in matched) or bool(err_logs or err_traces)
                return GoldenSignalCoverage(
                    signal="errors",
                    covered=True,
                    status="covered_with_data" if has_data else "covered_zero",
                    evidence=ev_list[:4],
                    recommended_query=rec_query,
                )
            return GoldenSignalCoverage(
                signal="errors",
                covered=False,
                status="gap",
                gap="No error-rate metrics, error logs, or failing spans found.",
                recommended_query=rec_query,
            )
        if matched:
            has_data = any(not e.empty for e in matched)
            return GoldenSignalCoverage(
                signal=sig,  # type: ignore[arg-type]
                covered=True,
                status="covered_with_data" if has_data else "covered_zero",
                evidence=[e.query for e in matched[:3]],
                recommended_query=rec_query,
            )
        return GoldenSignalCoverage(
            signal=sig,  # type: ignore[arg-type]
            covered=False,
            status="gap",
            gap=f"No {sig} metrics found for partition `{partition}`.",
            recommended_query=rec_query,
        )

    golden = [
        _sig_cov("latency", f'histogram_quantile(0.95, sum by (le) (rate(http_server_request_duration_bucket{{guardian_partition="{partition}"}}[5m])))'),
        _sig_cov("traffic", f'sum(rate(http_server_request_duration_count{{guardian_partition="{partition}"}}[5m]))'),
        _sig_cov("errors", f'sum(rate(http_server_request_duration_count{{guardian_partition="{partition}",http_response_status_code=~"5.."}}[5m]))'),
        _sig_cov("saturation", f'max by (k8s_pod_name) (k8s_top_pod_cpu_usage_millicores{{guardian_partition="{partition}"}})'),
    ]

    # Partition-accurate improvement suggestions (only when evidence succeeded)
    improvements: list[ObservabilityGap] = []
    any_failed = any(
        e.result_summary.lower().startswith(("unavailable", "query failed"))
        or e.result_summary.strip().lower() == "no data"
        for e in evidence
    )
    if not any_failed:
        for gs in golden:
            if not gs.covered:
                improvements.append(
                    ObservabilityGap(
                        title=f"Expose {gs.signal} telemetry for partition `{partition}`",
                        category="metrics",
                        rationale=gs.gap,
                        proposed_change=f"Ensure `{partition}` exports `{gs.signal}` metrics matching `{gs.recommended_query}`.",
                        target=partition or "platform",
                        confidence=0.6,
                    )
                )
        if not trace_analyses and not any(e.kind == "trace" and not e.empty for e in evidence):
            improvements.append(
                ObservabilityGap(
                    title=f"Enable OTLP tracing for `{partition}`",
                    category="traces",
                    rationale=f"No trace spans were found for `{partition}` during this incident window.",
                    proposed_change="Instrument services with OTLP trace export and propagate traceparent headers to downstream calls.",
                    target=partition or "platform",
                    confidence=0.6,
                )
            )
        if log_analysis.get("total_records", 0) > 0 and log_analysis.get("error_records", 0) == 0:
            improvements.append(
                ObservabilityGap(
                    title=f"Emit structured ERROR logs with trace_id in `{partition}`",
                    category="logs",
                    rationale=f"Logs exist for `{partition}`, but zero error-level records matched during the incident.",
                    proposed_change="Log request failures, dependency timeouts, and state errors at ERROR level with guardian_partition and trace_id.",
                    target=partition or "platform",
                    confidence=0.55,
                )
            )

    deep_links = _build_deep_links(partition, onset, end, trace_analyses, changes, slo_impacts)

    # Contextual follow-up actions for interactive chat
    follow_ups: list[FollowUpAction] = []
    if trace_analyses and trace_analyses[0].get("trace_id"):
        tid = trace_analyses[0]["trace_id"]
        follow_ups.append(
            FollowUpAction(
                label=f"Inspect trace {str(tid)[:10]}",
                prompt=f"Inspect trace_id={tid} in detail and explain every failing span and attribute.",
                persona="otto",
            )
        )
    if top and top.partition != partition:
        follow_ups.append(
            FollowUpAction(
                label=f"Investigate {top.partition}",
                prompt=f"Triage partition={top.partition} service={top.service} to verify why it is failing.",
                persona="otto",
            )
        )
    if changes:
        follow_ups.append(
            FollowUpAction(
                label=f"Inspect rollout {changes[0].revision or changes[0].intent}",
                prompt=f"Inspect Guardian intent {changes[0].intent} in partition={partition} and check what changed in rollout {changes[0].revision}.",
                persona="otto",
            )
        )
    top_tmpl = (log_analysis.get("templates") or [None])[0]
    if top_tmpl:
        follow_ups.append(
            FollowUpAction(
                label="Locate error in code (Steve)",
                prompt=f"Search MonoFS for the error in partition={partition}: {top_tmpl.get('sample', '')[:120]}",
                persona="steve",
            )
        )

    # Concise text brief for Phase-2 specialists
    brief_lines = [
        f"Phase-1 Correlation Brief for partition=`{partition}` (onset={_iso_utc(onset)}):",
        f"- Top candidate: {top.partition}/{top.service} (score={top.score:.2f}, conf={top.confidence:.2f}, rel={top.relation}) — {top.rationale}" if top else "- No strong candidate yet.",
    ]
    if changes:
        brief_lines.append(f"- Recent rollouts: {'; '.join(c.summary for c in changes[:2])}")
    if trace_analyses:
        paths = [p for ta in trace_analyses for p in (ta.get("error_propagation_paths") or [])]
        if paths:
            brief_lines.append(f"- Trace error paths: {'; '.join(paths[:2])}")
    if log_analysis.get("templates"):
        t0 = log_analysis["templates"][0]
        brief_lines.append(f"- Top log template ({t0['classification']}, {t0['count']}x): {t0['sample']}")
    if metric_analysis.get("summaries"):
        brief_lines.append(f"- Metric deltas: {'; '.join(metric_analysis['summaries'][:3])}")
    if failing_probes:
        brief_lines.append(f"- Failing probes: {'; '.join(p['name'] + ': ' + p['error'] for p in failing_probes[:2])}")
    if burning_slos:
        brief_lines.append(f"- Burning SLOs: {'; '.join(s.name + ' (' + s.status + ')' for s in burning_slos[:2])}")
    brief_lines.append("Do NOT re-run broad partition scans; drill into open gaps, upstream candidates, SQL groupings, or MonoFS code lookup.")

    return CorrelationBundle(
        partition=partition,
        affected_service=affected_service,
        onset=onset,
        candidates=ranked,
        causal_chain=causal_chain,
        correlated_timeline=sorted_timeline,
        change_correlations=changes,
        slo_impacts=slo_impacts,
        evidence=evidence,
        golden_signals=golden,
        improvements=improvements[:4],
        deep_links=deep_links,
        follow_ups=follow_ups[:4],
        trace_analyses=trace_analyses,
        log_analysis=log_analysis,
        metric_analysis=metric_analysis,
        guardian_analysis=guardian_analysis,
        errors=errors,
        top_confidence=top.confidence if top else 0.0,
        brief_text="\n".join(brief_lines),
    )


# ---------------------------------------------------------------------------
# 6. Shared Async Collector (works with Nightwatch clients OR Interactive adapter)
# ---------------------------------------------------------------------------

async def _maybe_call(obj: Any, method: str, *args: Any, **kwargs: Any) -> tuple[Any, str | None]:
    fn = getattr(obj, method, None)
    if not callable(fn):
        return None, None
    try:
        return await fn(*args, **kwargs), None
    except Exception as exc:
        return None, str(exc)


async def run_investigation(
    *,
    partition: str,
    alerts: list[dict],
    guardian: Any,
    doctor: Any,
    onset: datetime | None = None,
    now: datetime | None = None,
    evidence_prefix: str = "ev",
    max_candidates: int = 5,
    max_parallel: int = 4,
) -> CorrelationBundle:
    """Collect multi-signal telemetry + Guardian state and correlate root cause."""
    end = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if onset is None:
        onset = end - timedelta(minutes=30)
        for a in alerts:
            dt = _parse_dt(a.get("starts_at") or a.get("startsAt"))
            if dt and dt - timedelta(minutes=5) < onset:
                onset = max(dt - timedelta(minutes=5), end - timedelta(hours=6))
    else:
        onset = onset.astimezone(timezone.utc)
    baseline_start = onset - timedelta(minutes=30)

    normalized_alerts = normalize_alerts(alerts, default_partition=partition)
    affected_service = partition
    for a in normalized_alerts:
        if a.get("service"):
            affected_service = str(a["service"])
            break

    sem = asyncio.Semaphore(max(1, max_parallel))
    evidence: list[EvidenceRecord] = []
    tags: dict[str, list[str]] = defaultdict(list)
    errors: list[str] = []

    def add_ev(
        tag: str,
        kind: str,
        source: str,
        query: str,
        summary: str,
        raw: Any,
        *,
        empty: bool = False,
        metadata: dict[str, Any] | None = None,
    ) -> str:
        eid = f"{evidence_prefix}-{len(evidence)}"
        evidence.append(
            EvidenceRecord(
                id=eid,
                kind=kind,  # type: ignore[arg-type]
                source=source,  # type: ignore[arg-type]
                query=query,
                result_summary=summary,
                raw_hash=_hash(raw),
                empty=empty,
                metadata=metadata or {},
            )
        )
        tags[tag].append(eid)
        return eid

    async def guarded(coro):
        async with sem:
            return await coro

    # --- Batch 1: Core Guardian + Doctor discovery & context ---
    (
        (detail_res, detail_err),
        (rollouts_res, rollouts_err),
        (history_res, history_err),
        (part_topo_res, part_topo_err),
        (fleet_topo_res, fleet_topo_err),
        (fleet_alerts_res, fleet_alerts_err),
        (slos_res, slos_err),
        (probes_res, probes_err),
        (disc_res, disc_err),
        (metric_names_res, metric_names_err),
    ) = await asyncio.gather(
        guarded(_maybe_call(guardian, "partition_detail", partition)),
        guarded(_maybe_call(guardian, "rollouts", partition, since=baseline_start, limit=10)),
        guarded(_maybe_call(guardian, "history", partition, limit=20)),
        guarded(_maybe_call(guardian, "topology", partition)),
        guarded(_maybe_call(doctor, "guardian_topology", None)),
        guarded(_maybe_call(doctor, "alerts", None)),
        guarded(_maybe_call(doctor, "slos", partition)),
        guarded(_maybe_call(doctor, "probes", None)),
        guarded(_maybe_call(doctor, "services_discover", "1h")),
        guarded(_maybe_call(doctor, "metric", f'count by (__name__) ({{guardian_partition="{partition}"}})', at=end)),
    )

    if part_topo_err:
        errors.append(f"guardian topology: {part_topo_err}")
        if isinstance(fleet_topo_res, dict) and fleet_topo_res:
            part_topo_res = fleet_topo_res
    topo_nodes = (part_topo_res or {}).get("nodes") or [] if isinstance(part_topo_res, dict) else []
    topo_edges = (part_topo_res or {}).get("edges") or [] if isinstance(part_topo_res, dict) else []
    add_ev(
        "topology",
        "topology",
        "guardian",
        f"guardian topology partition={partition}",
        f"unavailable: {part_topo_err}" if (part_topo_err and not topo_nodes) else f"{len(topo_nodes)} nodes, {len(topo_edges)} edges",
        part_topo_res or {"error": part_topo_err},
        empty=not bool(topo_nodes),
    )

    if history_err:
        errors.append(f"guardian history: {history_err}")
        fallback_ev, fb_err = await guarded(_maybe_call(doctor, "guardian_events", partition, limit=20))
        if fb_err:
            errors.append(f"doctor guardian events: {fb_err}")
        elif fallback_ev is not None:
            history_res = fallback_ev

    # Drill into unhealthy intents if Guardian detail shows issues
    intent_activities: dict[str, dict] = {}
    if isinstance(detail_res, dict):
        for intent in (detail_res.get("intents") or [])[:5]:
            if not isinstance(intent, dict):
                continue
            iname = str(intent.get("name") or "").strip()
            ist = f"{intent.get('status', '')} {intent.get('health', '')}".lower()
            if iname and any(tok in ist for tok in _UNHEALTHY_TOKENS):
                act_res, _ = await guarded(_maybe_call(guardian, "intent_activity", partition, iname))
                if isinstance(act_res, dict):
                    intent_activities[iname] = act_res

    guardian_analysis = analyze_guardian_state(
        partition, detail_res, rollouts_res, history_res, intent_activities, onset
    )
    if detail_res is not None or detail_err:
        add_ev(
            "guardian",
            "topology",
            "guardian",
            f"guardian partition detail partition={partition}",
            f"unavailable: {detail_err}" if detail_err else (
                f"health={guardian_analysis['health_status']}; "
                f"unhealthy_intents={len(guardian_analysis['unhealthy_intents'])}; "
                f"failing_assets={len(guardian_analysis['failing_assets'])}"
                + (f"; {guardian_analysis['failure_messages'][0]}" if guardian_analysis["failure_messages"] else "")
            ),
            detail_res or {"error": detail_err},
            empty=detail_res is None,
        )
    if rollouts_res is not None or guardian_analysis["changes"]:
        ch_list = guardian_analysis["changes"]
        add_ev(
            "rollout",
            "topology",
            "guardian",
            f"guardian rollouts partition={partition}",
            "; ".join(c.summary for c in ch_list[:3]) if ch_list else "0 recent rollouts near onset",
            rollouts_res or {},
            empty=not bool(ch_list),
            metadata={"rollouts": [c.model_dump() for c in ch_list]},
        )
    elif history_res is not None or history_err:
        ev_cnt = len((history_res or {}).get("events") or []) if isinstance(history_res, dict) else 0
        dep_cnt = len((history_res or {}).get("deployments") or []) if isinstance(history_res, dict) else 0
        add_ev(
            "guardian",
            "topology",
            "guardian",
            f"guardian history partition={partition} limit=20",
            f"unavailable: {history_err}" if (history_err and history_res is None) else f"{ev_cnt} events, {dep_cnt} deployments",
            history_res or {"error": history_err},
            empty=(ev_cnt == 0 and dep_cnt == 0),
        )

    if fleet_topo_err:
        errors.append(f"fleet topology: {fleet_topo_err}")
    elif isinstance(fleet_topo_res, dict):
        add_ev(
            "topology",
            "topology",
            "doctor",
            "doctor guardian topology (fleet)",
            f"{len(fleet_topo_res.get('nodes') or [])} nodes, {len(fleet_topo_res.get('edges') or [])} edges",
            fleet_topo_res,
            empty=not bool(fleet_topo_res.get("nodes")),
        )

    fleet_alerts: list[dict] = []
    if isinstance(fleet_alerts_res, list):
        fleet_alerts = normalize_alerts(fleet_alerts_res)
        firing = [a for a in fleet_alerts if a.get("status") in {"firing", "pending"}]
        add_ev(
            "alert",
            "topology",
            "doctor",
            "doctor fleet alerts",
            f"{len(firing)} firing alert(s) across fleet"
            + (f" ({', '.join(a['partition'] + ':' + a['alertname'] for a in firing[:4])})" if firing else ""),
            fleet_alerts_res,
            empty=not bool(firing),
        )

    slos_list = slos_res if isinstance(slos_res, list) else []
    if slos_list:
        impacts = _parse_slo_impacts(slos_list)
        add_ev(
            "slo",
            "metric",
            "doctor",
            f"doctor slos partition={partition}",
            "; ".join(f"{s.name}: {s.status}" for s in impacts[:4]),
            slos_list,
            metadata={"slos": [s.model_dump() for s in impacts]},
        )

    failing_probes = _parse_failing_probes(probes_res if isinstance(probes_res, dict) else None, partition)
    if probes_res is not None:
        total_p = len((probes_res or {}).get("probes") or []) if isinstance(probes_res, dict) else 0
        add_ev(
            "probe",
            "metric",
            "doctor",
            "doctor guardian probes",
            f"{len(failing_probes)} failing of {total_p} probes"
            + (f": {failing_probes[0]['name']} ({failing_probes[0]['error']})" if failing_probes else ""),
            probes_res,
            empty=(total_p == 0),
        )

    # --- Batch 2: Dynamic Metrics + Baseline/Incident Logs ---
    discovered_names: list[str] = []
    if isinstance(metric_names_res, dict):
        for s in ((metric_names_res.get("data") or {}).get("result") or []):
            if isinstance(s, dict):
                n = (s.get("metric") or {}).get("__name__")
                if n:
                    discovered_names.append(str(n))
    if isinstance(disc_res, dict):
        for svc in disc_res.get("services") or []:
            if isinstance(svc, dict) and str(svc.get("partition") or "") == partition:
                for mname in svc.get("metric_names") or []:
                    discovered_names.append(str(mname))

    metric_specs = select_partition_metrics(discovered_names, partition)
    metric_range_fn = getattr(doctor, "metric_range", None)

    async def _run_metric(spec: dict[str, str]) -> dict[str, Any]:
        q = spec["promql"]
        if callable(metric_range_fn):
            payload, err = await guarded(_maybe_call(doctor, "metric_range", q, baseline_start, end, step="60s"))
        else:
            payload, err = await guarded(_maybe_call(doctor, "metric", q, at=end))
        return {**spec, "payload": payload, "error": err}

    async def _run_fleet_metric(q: str) -> tuple[str, Any, str | None]:
        payload, err = await guarded(_maybe_call(doctor, "metric", q, at=end))
        return q, payload, err

    # Logs: prefer LogQL severity selector; fallback to /v1/logs/search
    async def _fetch_logs() -> tuple[list[dict], list[dict], str, str | None]:
        logql_fn = getattr(doctor, "logql_query_range", None)
        if callable(logql_fn):
            logql_q = f'{{guardian_partition="{partition}", level=~"(?i)error|fatal|panic|warn"}}'
            inc_raw, inc_err = await guarded(_maybe_call(doctor, "logql_query_range", logql_q, onset, end, limit=100))
            inc_recs = _log_records_from_payload(inc_raw)
            if inc_err is None and inc_recs:
                base_raw, _ = await guarded(_maybe_call(doctor, "logql_query_range", logql_q, baseline_start, onset, limit=100))
                return inc_recs, _log_records_from_payload(base_raw), logql_q, None
        # Fallback to native /v1/logs/search
        inc_raw, inc_err = await guarded(_maybe_call(doctor, "logs", partition, query="error", start=onset, end=end, limit=50))
        all_raw, _ = await guarded(_maybe_call(doctor, "logs", partition, query="", start=onset, end=end, limit=30))
        inc_recs = _log_records_from_payload(inc_raw) + _log_records_from_payload(all_raw)
        if inc_err:
            return [], [], f"logs partition={partition} q=error", inc_err
        base_raw, _ = await guarded(_maybe_call(doctor, "logs", partition, query="error", start=baseline_start, end=onset, limit=50))
        return inc_recs, _log_records_from_payload(base_raw), f"logs partition={partition} q=error", None

    metric_tasks = [_run_metric(spec) for spec in metric_specs]
    fleet_queries = (
        f'up{{guardian_partition!="{partition}"}} == 0',
        f'guardian_probe_up{{guardian_partition!="{partition}"}} == 0',
    )
    fleet_tasks = [_run_fleet_metric(q) for q in fleet_queries]

    metric_results, fleet_results, (inc_logs, base_logs, log_query_label, log_err) = await asyncio.gather(
        asyncio.gather(*metric_tasks),
        asyncio.gather(*fleet_tasks),
        _fetch_logs(),
    )

    for res in metric_results:
        q = res["promql"]
        sig = res["signal"]
        err = res["error"]
        payload = res["payload"]
        if err:
            errors.append(f"metric query failed: {err}")
            add_ev("metric", "metric", "doctor", q, f"query failed: {err}", {"error": err}, empty=True, metadata={"signal": sig})
        else:
            series_list = ((payload or {}).get("data") or {}).get("result") or [] if isinstance(payload, dict) else []
            add_ev(
                "metric",
                "metric",
                "doctor",
                q,
                f"{len(series_list)} series" if series_list else "no samples",
                payload,
                empty=not bool(series_list),
                metadata={"signal": sig},
            )

    for q, payload, err in fleet_results:
        if err:
            errors.append(f"fleet metric failed: {err}")
        elif isinstance(payload, dict):
            series_list = ((payload.get("data") or {}).get("result") or [])
            if series_list:
                add_ev("metric", "metric", "doctor", q, f"{len(series_list)} down target(s)", payload, empty=False, metadata={"signal": "availability"})

    metric_analysis = analyze_metric_deltas(metric_results + [
        {"signal": "availability", "promql": q, "payload": p}
        for q, p, e in fleet_results if e is None and isinstance(p, dict)
    ], onset)

    log_analysis = analyze_logs(inc_logs, base_logs, default_partition=partition)
    if log_err:
        errors.append(f"logs: {log_err}")
        add_ev("log", "log", "doctor", log_query_label, f"unavailable: {log_err}", {"error": log_err}, empty=True)
    else:
        tmpls = log_analysis["templates"]
        log_sum = (
            f"{log_analysis['error_records']} error/warn records across {len(tmpls)} template(s); "
            + (f"top ({tmpls[0]['classification']} {tmpls[0]['count']}x): {tmpls[0]['sample']}" if tmpls else "no errors")
        )
        add_ev(
            "log",
            "log",
            "doctor",
            log_query_label,
            log_sum,
            {"templates": tmpls},
            empty=(log_analysis["total_records"] == 0),
            metadata={"templates": tmpls[:5], "trace_ids": log_analysis["trace_ids"]},
        )

    # --- Batch 3: TraceQL Error Search + Log/Exemplar Trace Pivot + Tree Detail ---
    candidate_trace_ids: list[str] = list(log_analysis.get("trace_ids") or [])
    traceql_fn = getattr(doctor, "traceql_search", None)
    trace_detail_fn = getattr(doctor, "trace_detail", None)

    if callable(traceql_fn):
        tql = f'{{ status = error && resource.guardian.partition = "{partition}" }}'
        tql_res, _ = await guarded(_maybe_call(doctor, "traceql_search", tql, onset, end, limit=10))
        if isinstance(tql_res, dict):
            for tr in tql_res.get("traces") or []:
                if isinstance(tr, dict) and (tr.get("traceID") or tr.get("trace_id")):
                    tid = str(tr.get("traceID") or tr.get("trace_id"))
                    if tid not in candidate_trace_ids:
                        candidate_trace_ids.append(tid)

    recent_tr_res, recent_tr_err = await guarded(_maybe_call(doctor, "recent_traces", partition, start=onset, end=end, limit=10))
    if recent_tr_err:
        errors.append(f"traces: {recent_tr_err}")
    elif isinstance(recent_tr_res, dict):
        for tr in recent_tr_res.get("traces") or []:
            if isinstance(tr, dict):
                tid = str(tr.get("trace_id") or tr.get("traceID") or "")
                if tid and (int(tr.get("error_count") or 0) > 0 or not candidate_trace_ids):
                    if tid not in candidate_trace_ids:
                        candidate_trace_ids.append(tid)

    trace_analyses: list[dict[str, Any]] = []
    if callable(trace_detail_fn) and candidate_trace_ids:
        detail_results = await asyncio.gather(
            *(guarded(_maybe_call(doctor, "trace_detail", tid)) for tid in candidate_trace_ids[:3])
        )
        for tid, (t_payload, t_err) in zip(candidate_trace_ids[:3], detail_results):
            if t_err or not isinstance(t_payload, dict):
                continue
            ta = analyze_trace_tree(t_payload)
            if ta["error_count"] > 0 or ta["slow_spans"]:
                trace_analyses.append(ta)
                paths = ta["error_propagation_paths"]
                add_ev(
                    "trace",
                    "trace",
                    "doctor",
                    f"trace detail trace_id={tid}",
                    f"{ta['span_count']} spans, {ta['error_count']} error(s)"
                    + (f"; path: {paths[0]}" if paths else ""),
                    ta,
                    empty=False,
                    metadata=ta,
                )

    if not trace_analyses:
        tr_list = (recent_tr_res or {}).get("traces") or [] if isinstance(recent_tr_res, dict) else []
        add_ev(
            "trace",
            "trace",
            "doctor",
            f"traces partition={partition} limit=10",
            f"unavailable: {recent_tr_err}" if (recent_tr_err and recent_tr_res is None) else (
                f"{len(tr_list)} traces" if tr_list else "no traces"
            ),
            recent_tr_res or {"error": recent_tr_err},
            empty=not bool(tr_list),
        )

    return correlate_candidates(
        partition=partition,
        affected_service=affected_service,
        onset=onset,
        end=end,
        alerts=normalized_alerts,
        fleet_alerts=fleet_alerts,
        fleet_topology=fleet_topo_res if isinstance(fleet_topo_res, dict) else {},
        trace_analyses=trace_analyses,
        log_analysis=log_analysis,
        metric_analysis=metric_analysis,
        guardian_analysis=guardian_analysis,
        failing_probes=failing_probes,
        slos=slos_list,
        evidence=evidence,
        evidence_ids_by_tag=dict(tags),
        errors=errors,
        max_candidates=max_candidates,
    )
