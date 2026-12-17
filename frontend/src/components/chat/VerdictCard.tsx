import { useState } from "react";
import {
  Activity,
  ArrowRight,
  ArrowUpRight,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  CircleAlert,
  ExternalLink,
  FlaskConical,
  GitCommitHorizontal,
  Link2,
  ShieldAlert,
  Sparkles,
  Zap,
} from "lucide-react";
import { useChatStore } from "../../stores/chatStore";
import type { Verdict } from "../../types";

export type { Verdict };

const ACTION_STYLES: Record<string, string> = {
  none: "border-dark-500 bg-dark-700 text-gray-300",
  notify: "border-sky-500/40 bg-sky-500/15 text-sky-300",
  ack: "border-sky-500/40 bg-sky-500/15 text-sky-300",
  silence: "border-amber-500/40 bg-amber-500/15 text-amber-300",
  escalate: "border-red-500/40 bg-red-500/15 text-red-300",
  handoff: "border-orange-500/40 bg-orange-500/15 text-orange-300",
  reconcile: "border-violet-500/40 bg-violet-500/15 text-violet-300",
  restart: "border-violet-500/40 bg-violet-500/15 text-violet-300",
  scale: "border-violet-500/40 bg-violet-500/15 text-violet-300",
  rollback: "border-violet-500/40 bg-violet-500/15 text-violet-300",
  patch_code: "border-purple-500/40 bg-purple-500/15 text-purple-300",
};

const STAGE_STYLES: Record<string, string> = {
  change: "border-amber-500/40 bg-amber-500/10 text-amber-300",
  root_cause: "border-rose-500/40 bg-rose-500/10 text-rose-300",
  propagation: "border-orange-500/40 bg-orange-500/10 text-orange-300",
  symptom: "border-sky-500/40 bg-sky-500/10 text-sky-300",
  impact: "border-purple-500/40 bg-purple-500/10 text-purple-300",
};

const SIGNAL_LABELS: Record<string, string> = {
  trace_leaf: "Trace Leaf",
  rollout_change: "Rollout",
  topology_probe: "Topology/Probe",
  alert_precedence: "Precedence",
  log_spike: "Log Spike",
  metric_shift: "Metric Shift",
};

function pct(value?: number): string {
  if (typeof value !== "number" || Number.isNaN(value)) return "—";
  return `${Math.round(value * 100)}%`;
}

function shortTime(value?: string | null): string {
  if (!value) return "";
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return value;
  return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

function resolveDeepLink(
  product: "doctor" | "guardian",
  path: string,
  publicUrls: { doctor?: string; guardian?: string }
): string {
  const base = (product === "doctor" ? publicUrls.doctor : publicUrls.guardian)?.replace(/\/$/, "");
  if (base) return `${base}${path}`;
  return path;
}

function Section({
  title,
  children,
}: {
  title: string;
  children: React.ReactNode;
}) {
  return (
    <section className="border-t border-dark-600/70 px-4 py-3">
      <h4 className="mb-1.5 text-[12px] font-semibold uppercase tracking-[0.14em] text-gray-500">
        {title}
      </h4>
      {children}
    </section>
  );
}

type TabKey = "timeline" | "candidates" | "evidence" | "signals";

export default function VerdictCard({ verdict }: { verdict: Verdict }) {
  const { sendFollowUp, isStreaming, publicUrls } = useChatStore();
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [activeTab, setActiveTab] = useState<TabKey>("candidates");
  const [highlightedEvidence, setHighlightedEvidence] = useState<string | null>(null);

  const action = (verdict.recommended_action || "none").toLowerCase();
  const actionStyle =
    ACTION_STYLES[action] ?? "border-dark-500 bg-dark-700 text-gray-300";
  const confidence = verdict.confidence ?? 0;

  const burningSlos = (verdict.slo_impacts || []).filter((s) =>
    ["fast_burn", "slow_burn", "exhausted"].includes((s.status || "").toLowerCase())
  );

  const jumpToEvidence = (evidenceId: string) => {
    setDrawerOpen(true);
    setActiveTab("evidence");
    setHighlightedEvidence(evidenceId);
  };

  const hasDrawerData = Boolean(
    verdict.correlated_timeline?.length ||
      verdict.candidates?.length ||
      verdict.evidence?.length ||
      verdict.golden_signals?.length
  );

  return (
    <div className="overflow-hidden rounded-xl border border-dark-500 bg-dark-900/60">
      <div className="px-4 py-3">
        <div className="mb-2 flex flex-wrap items-center gap-2">
          <span
            className={`inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[12px] font-semibold uppercase tracking-[0.1em] ${actionStyle}`}
          >
            <CircleAlert size={11} />
            {action.replace("_", " ")}
          </span>
          {verdict.escalate && (
            <span className="inline-flex items-center gap-1 rounded-full border border-red-500/40 bg-red-500/10 px-2 py-0.5 text-[12px] font-semibold uppercase tracking-[0.1em] text-red-300">
              <ShieldAlert size={11} />
              escalate
            </span>
          )}
          {verdict.cross_partition && (
            <span className="rounded-full border border-orange-500/40 bg-orange-500/10 px-2 py-0.5 text-[12px] font-semibold uppercase tracking-[0.1em] text-orange-300">
              cross-partition
            </span>
          )}
          {burningSlos.map((slo) => (
            <span
              key={slo.slo_id || slo.name}
              className="inline-flex items-center gap-1 rounded-full border border-rose-500/40 bg-rose-500/10 px-2 py-0.5 text-[12px] font-semibold text-rose-300"
            >
              <Zap size={10} />
              {slo.name || slo.slo_id}: {slo.status?.replace("_", " ")}
              {typeof slo.budget_remaining === "number"
                ? ` · ${slo.budget_remaining.toFixed(0)}% budget`
                : ""}
            </span>
          ))}
        </div>
        <p className="text-sm leading-relaxed text-gray-100">
          {verdict.summary || verdict.otto_response || "No summary returned."}
        </p>
      </div>

      <div className="grid gap-0 border-t border-dark-600/70 sm:grid-cols-2">
        <div className="px-4 py-3">
          <div className="text-[12px] font-semibold uppercase tracking-[0.14em] text-gray-500">
            Root cause
          </div>
          <div className="mt-1 break-words font-mono text-xs text-gray-200">
            {verdict.root_cause_service || "undetermined"}
            {verdict.root_cause_partition && (
              <span className="text-gray-500">
                {" "}
                in {verdict.root_cause_partition}
              </span>
            )}
          </div>
        </div>
        <div className="px-4 py-3 sm:border-l sm:border-dark-600/70">
          <div className="mb-1 flex items-center justify-between">
            <span className="text-[12px] font-semibold uppercase tracking-[0.14em] text-gray-500">
              Confidence
            </span>
            <span className="text-xs font-semibold text-gray-200">
              {pct(confidence)}
            </span>
          </div>
          <div className="h-1.5 overflow-hidden rounded-full bg-dark-700">
            <div
              className="h-full rounded-full bg-accent-cyan"
              style={{ width: `${Math.max(2, Math.min(100, confidence * 100))}%` }}
            />
          </div>
        </div>
      </div>

      {!!verdict.causal_chain?.length && (
        <Section title="Causal chain">
          <div className="space-y-1.5">
            {verdict.causal_chain.map((step, idx) => (
              <div
                key={`${step.stage}-${idx}`}
                className="flex flex-wrap items-start gap-2 rounded-lg border border-dark-600/80 bg-dark-800/50 px-2.5 py-2 text-xs"
              >
                <span
                  className={`shrink-0 rounded border px-1.5 py-0.5 font-mono text-[12px] font-semibold uppercase tracking-wider ${
                    STAGE_STYLES[step.stage] || "border-dark-500 text-gray-400"
                  }`}
                >
                  {step.stage.replace("_", " ")}
                </span>
                <div className="min-w-0 flex-1">
                  <p className="text-gray-200">{step.summary}</p>
                  <div className="mt-1 flex flex-wrap items-center gap-1.5 text-[12px] text-gray-500">
                    {step.service && (
                      <span className="font-mono text-gray-400">
                        {step.partition ? `${step.partition}/` : ""}
                        {step.service}
                      </span>
                    )}
                    {step.timestamp && <span>· {shortTime(step.timestamp)}</span>}
                    {(step.evidence_ids || []).map((eid) => (
                      <button
                        key={eid}
                        type="button"
                        onClick={() => jumpToEvidence(eid)}
                        className="rounded bg-dark-700 px-1.5 py-0.5 font-mono text-[12px] text-accent-cyan hover:bg-dark-600"
                      >
                        {eid}
                      </button>
                    ))}
                  </div>
                </div>
              </div>
            ))}
          </div>
        </Section>
      )}

      {!!verdict.change_correlations?.length && (
        <Section title="Recent rollouts near onset">
          <div className="space-y-1.5">
            {verdict.change_correlations.slice(0, 3).map((ch, idx) => (
              <div
                key={`${ch.intent}-${ch.revision}-${idx}`}
                className="flex flex-wrap items-center gap-2 rounded-lg border border-dark-600/80 bg-dark-800/50 px-2.5 py-1.5 text-xs"
              >
                <GitCommitHorizontal size={13} className="shrink-0 text-amber-400" />
                <span className="font-mono text-gray-200">
                  {ch.intent}
                  {ch.revision ? ` @ ${ch.revision.slice(0, 12)}` : ""}
                </span>
                {typeof ch.minutes_before_onset === "number" && (
                  <span className="rounded bg-dark-700 px-1.5 py-0.5 font-mono text-[12px] text-amber-300">
                    {ch.minutes_before_onset >= 0
                      ? `${ch.minutes_before_onset}m before onset`
                      : `${Math.abs(ch.minutes_before_onset)}m after onset`}
                  </span>
                )}
                {ch.rollback && (
                  <span className="rounded bg-rose-500/15 px-1.5 py-0.5 text-[12px] text-rose-300">
                    rollback
                  </span>
                )}
                {ch.summary && (
                  <span className="min-w-0 flex-1 truncate text-gray-400" title={ch.summary}>
                    {ch.summary}
                  </span>
                )}
              </div>
            ))}
          </div>
        </Section>
      )}

      {verdict.rationale && (
        <Section title="Why">
          <p className="text-xs leading-relaxed text-gray-300">
            {verdict.rationale}
          </p>
        </Section>
      )}

      {(verdict.escalation_target || verdict.recommendation_target) && (
        <Section title="Route">
          <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-gray-300">
            {verdict.recommendation_target && (
              <span className="inline-flex items-center gap-1">
                <ArrowUpRight size={12} className="text-gray-500" />
                {verdict.recommendation_target}
              </span>
            )}
            {verdict.escalate && verdict.escalation_target && (
              <span className="inline-flex items-center gap-1 text-red-300">
                <ShieldAlert size={12} />
                {verdict.escalation_target}
              </span>
            )}
          </div>
          {verdict.escalation_reason && (
            <p className="mt-1 text-xs text-gray-400">
              {verdict.escalation_reason}
            </p>
          )}
        </Section>
      )}

      {verdict.falsification && (
        <Section title="What would prove this wrong">
          <p className="flex gap-1.5 text-xs leading-relaxed text-gray-300">
            <FlaskConical size={13} className="mt-0.5 shrink-0 text-gray-500" />
            <span>{verdict.falsification}</span>
          </p>
        </Section>
      )}

      {!!verdict.deep_links?.length && (
        <Section title="Open in platform">
          <div className="flex flex-wrap gap-2">
            {verdict.deep_links.map((link, idx) => (
              <a
                key={`${link.product}-${idx}`}
                href={resolveDeepLink(link.product, link.path, publicUrls)}
                target="_blank"
                rel="noreferrer"
                className="inline-flex items-center gap-1 rounded-md border border-dark-600 bg-dark-800 px-2 py-1 text-[12px] text-gray-300 hover:border-accent-cyan/50 hover:text-accent-cyan"
              >
                <Link2 size={11} />
                {link.label}
                <ExternalLink size={10} className="text-gray-500" />
              </a>
            ))}
          </div>
        </Section>
      )}

      {hasDrawerData && (
        <div className="border-t border-dark-600/70">
          <button
            type="button"
            onClick={() => setDrawerOpen((v) => !v)}
            className="flex w-full items-center gap-2 px-4 py-2 text-left text-[12px] font-medium text-gray-400 hover:bg-dark-800/60 hover:text-gray-200"
          >
            {drawerOpen ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
            <span>Investigation Inspector</span>
            <span className="ml-auto font-mono text-[12px] text-gray-500">
              {verdict.candidates?.length ?? 0} candidates ·{" "}
              {verdict.evidence?.length ?? 0} evidence ·{" "}
              {verdict.correlated_timeline?.length ?? 0} timeline
            </span>
          </button>

          {drawerOpen && (
            <div className="border-t border-dark-600/70 bg-dark-950/40 px-4 py-3">
              <div className="mb-3 flex flex-wrap gap-1 border-b border-dark-700 pb-2">
                {(
                  [
                    ["candidates", `Candidates (${verdict.candidates?.length ?? 0})`],
                    ["timeline", `Timeline (${verdict.correlated_timeline?.length ?? 0})`],
                    ["evidence", `Evidence (${verdict.evidence?.length ?? 0})`],
                    ["signals", `Golden Signals (${verdict.golden_signals?.length ?? 0})`],
                  ] as Array<[TabKey, string]>
                ).map(([key, label]) => (
                  <button
                    key={key}
                    type="button"
                    onClick={() => setActiveTab(key)}
                    className={`rounded px-2 py-1 text-[12px] font-medium transition-colors ${
                      activeTab === key
                        ? "bg-dark-700 text-accent-cyan"
                        : "text-gray-500 hover:text-gray-300"
                    }`}
                  >
                    {label}
                  </button>
                ))}
              </div>

              {activeTab === "candidates" && (
                <ul className="space-y-2">
                  {(verdict.candidates || []).slice(0, 5).map((candidate, index) => (
                    <li
                      key={`${candidate.service}-${index}`}
                      className="rounded-lg border border-dark-700 bg-dark-800/50 px-3 py-2 text-xs"
                    >
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="font-mono font-medium text-gray-200">
                          {candidate.partition ? `${candidate.partition}/` : ""}
                          {candidate.service || "unnamed"}
                        </span>
                        {candidate.relation && (
                          <span className="rounded bg-dark-700 px-1.5 py-0.5 text-[12px] text-gray-400">
                            {candidate.relation.replace("_", " ")}
                          </span>
                        )}
                        <span className="ml-auto font-mono text-[12px] text-gray-400">
                          score {candidate.score?.toFixed(2) ?? "—"} · {pct(candidate.confidence)}
                        </span>
                      </div>
                      {!!candidate.signals?.length && (
                        <div className="mt-1.5 flex flex-wrap gap-1">
                          {candidate.signals.map((sig) => (
                            <span
                              key={sig.signal}
                              title={sig.summary}
                              className="rounded border border-accent-cyan/30 bg-accent-cyan/10 px-1.5 py-0.5 text-[12px] text-accent-cyan"
                            >
                              {SIGNAL_LABELS[sig.signal] || sig.signal} +{sig.weight.toFixed(2)}
                            </span>
                          ))}
                        </div>
                      )}
                      {candidate.rationale && (
                        <p className="mt-1 text-gray-400">{candidate.rationale}</p>
                      )}
                    </li>
                  ))}
                  {!verdict.candidates?.length && (
                    <p className="text-xs text-gray-500">No ranked candidates.</p>
                  )}
                </ul>
              )}

              {activeTab === "timeline" && (
                <ol className="space-y-1.5">
                  {(verdict.correlated_timeline || []).map((item, idx) => (
                    <li
                      key={`${item.ts}-${idx}`}
                      className="flex items-start gap-2 rounded border border-dark-700 bg-dark-800/40 px-2.5 py-1.5 text-xs"
                    >
                      <span className="shrink-0 font-mono text-[12px] text-gray-500">
                        {shortTime(item.ts)}
                      </span>
                      <span className="shrink-0 rounded bg-dark-700 px-1.5 py-0.5 font-mono text-[12px] uppercase text-gray-300">
                        {item.kind.replace("_", " ")}
                      </span>
                      <div className="min-w-0 flex-1">
                        <span className="font-medium text-gray-200">{item.title}</span>
                        {item.detail && (
                          <p className="truncate text-[12px] text-gray-400" title={item.detail}>
                            {item.detail}
                          </p>
                        )}
                      </div>
                      {item.evidence_id && (
                        <button
                          type="button"
                          onClick={() => jumpToEvidence(item.evidence_id!)}
                          className="shrink-0 rounded bg-dark-700 px-1.5 py-0.5 font-mono text-[12px] text-accent-cyan"
                        >
                          {item.evidence_id}
                        </button>
                      )}
                    </li>
                  ))}
                  {!verdict.correlated_timeline?.length && (
                    <p className="text-xs text-gray-500">No timestamped timeline items.</p>
                  )}
                </ol>
              )}

              {activeTab === "evidence" && (
                <div className="space-y-1.5">
                  {(verdict.evidence || []).map((ev, idx) => {
                    const eid = ev.id || `ev-${idx}`;
                    const isHi = highlightedEvidence === eid;
                    return (
                      <details
                        key={eid}
                        open={isHi}
                        className={`rounded border px-2.5 py-1.5 text-xs ${
                          isHi
                            ? "border-accent-cyan bg-accent-cyan/5"
                            : "border-dark-700 bg-dark-800/40"
                        }`}
                      >
                        <summary className="flex cursor-pointer list-none items-center gap-2">
                          <span className="rounded bg-dark-700 px-1.5 py-0.5 font-mono text-[12px] uppercase text-gray-400">
                            {ev.kind}
                          </span>
                          <span className="font-mono text-[12px] text-accent-cyan">{eid}</span>
                          <span className="min-w-0 flex-1 truncate text-gray-300">{ev.query}</span>
                          <span className="text-[12px] text-gray-500">{ev.source}</span>
                        </summary>
                        <p className="mt-1.5 whitespace-pre-wrap border-t border-dark-700 pt-1.5 text-[12px] text-gray-300">
                          {ev.result_summary}
                        </p>
                      </details>
                    );
                  })}
                  {!verdict.evidence?.length && (
                    <p className="text-xs text-gray-500">No evidence records attached.</p>
                  )}
                </div>
              )}

              {activeTab === "signals" && (
                <div className="grid gap-2 sm:grid-cols-2">
                  {(verdict.golden_signals || []).map((gs) => (
                    <div
                      key={gs.signal}
                      className="rounded border border-dark-700 bg-dark-800/40 px-2.5 py-2 text-xs"
                    >
                      <div className="flex items-center gap-1.5">
                        {gs.covered ? (
                          <CheckCircle2 size={12} className="text-emerald-400" />
                        ) : (
                          <CircleAlert size={12} className="text-amber-400" />
                        )}
                        <span className="font-semibold capitalize text-gray-200">{gs.signal}</span>
                        <span className="ml-auto text-[12px] text-gray-500">
                          {gs.covered ? "covered" : "gap"}
                        </span>
                      </div>
                      <p className="mt-1 truncate text-[12px] text-gray-400">
                        {gs.covered
                          ? gs.evidence?.[0] || "Evidence collected"
                          : gs.gap || gs.recommended_query}
                      </p>
                    </div>
                  ))}
                </div>
              )}
            </div>
          )}
        </div>
      )}

      {!!verdict.improvements?.length && (
        <Section title="Observability follow-ups">
          <ul className="space-y-1.5">
            {verdict.improvements.slice(0, 4).map((item, index) => (
              <li key={`${item.title}-${index}`} className="text-xs">
                <span className="mr-1 inline-flex items-center gap-1 font-medium text-gray-200">
                  <Activity size={11} className="text-accent-cyan" />
                  {item.title || "Improvement"}
                </span>
                {item.category && (
                  <span className="text-gray-500">({item.category})</span>
                )}
                {(item.proposed_change || item.rationale) && (
                  <p className="mt-0.5 text-gray-400">
                    {item.proposed_change || item.rationale}
                  </p>
                )}
              </li>
            ))}
          </ul>
        </Section>
      )}

      {!!verdict.follow_ups?.length && (
        <Section title="Next actions">
          <div className="flex flex-wrap gap-1.5">
            {verdict.follow_ups.map((act, idx) => (
              <button
                key={`${act.label}-${idx}`}
                type="button"
                disabled={isStreaming}
                onClick={() => sendFollowUp(act.prompt, act.persona)}
                className="inline-flex items-center gap-1 rounded-lg border border-dark-500 bg-dark-800 px-2.5 py-1 text-[12px] text-gray-200 transition-colors hover:border-accent-cyan/60 hover:text-accent-cyan disabled:opacity-50"
              >
                <Sparkles size={11} className="text-accent-purple" />
                {act.label}
                <ArrowRight size={11} className="text-gray-500" />
              </button>
            ))}
          </div>
        </Section>
      )}
    </div>
  );
}
