import { useState } from "react";
import { ChevronDown, ChevronRight, Circle, Loader2, CheckCircle2, XCircle } from "lucide-react";
import { useChatStore } from "../../stores/chatStore";
import type { CrewStepEvent } from "../../types";

const AGENT_ACCENT: Record<string, string> = {
  rca_correlator: "text-emerald-300",
  telemetry_hound: "text-accent-cyan",
  topology_auditor: "text-accent-blue",
  software_steve: "text-accent-purple",
  outage_otto: "text-amber-300",
};

const STEVE_TASK_LABELS: Record<string, string> = {
  "steve.locate": "Locate",
  "steve.read": "Read",
  "steve.edit": "Edit",
  "steve.verify": "Verify",
  "steve.interlock": "Gate",
  "steve.diff": "Diff",
  "steve.complete": "Done",
};

function phaseLabel(agentId: CrewStepEvent["agent_id"], taskName?: string): string {
  if (agentId === "rca_correlator") return "1. Correlate";
  if (agentId === "telemetry_hound" || agentId === "topology_auditor") return "2. Drill-down";
  if (agentId === "outage_otto") return "3. Synthesize";
  if (agentId === "software_steve" && taskName && STEVE_TASK_LABELS[taskName]) {
    return STEVE_TASK_LABELS[taskName];
  }
  return "Patch";
}

function StatusIcon({ status }: { status: CrewStepEvent["status"] }) {
  if (status === "completed") return <CheckCircle2 size={12} className="text-emerald-400" />;
  if (status === "failed") return <XCircle size={12} className="text-red-400" />;
  if (status === "tool_call" || status === "tool_result")
    return <Loader2 size={12} className="animate-spin text-accent-cyan" />;
  return <Circle size={8} className="fill-current text-gray-500" />;
}

export default function CrewTimeline() {
  const { activeCrewSteps, clearCrewTrace } = useChatStore();
  const [open, setOpen] = useState(true);

  if (activeCrewSteps.length === 0) return null;

  const agents = Array.from(new Set(activeCrewSteps.map((step) => step.agent_id)));
  const phases = Array.from(new Set(activeCrewSteps.map((s) => phaseLabel(s.agent_id, s.task_name))));

  return (
    <div className="shrink-0 border-b border-dark-600 bg-dark-800/60">
      <div className="flex w-full items-center gap-2 px-4 py-2 text-xs text-gray-400">
        <button
          type="button"
          onClick={() => setOpen((value) => !value)}
          className="flex min-w-0 flex-1 items-center gap-2 text-left hover:text-gray-200"
        >
          {open ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
          <span className="font-semibold uppercase tracking-[0.12em] text-gray-500">
            Crew execution
          </span>
          <span className="rounded-full bg-dark-600 px-2 py-0.5 font-mono text-[12px] text-gray-300">
            {agents.length} agent{agents.length === 1 ? "" : "s"}
          </span>
          <span className="hidden truncate text-[12px] text-gray-500 sm:inline">
            {phases.join(" → ")}
          </span>
          <span className="ml-auto text-[12px] text-gray-500">{activeCrewSteps.length} steps</span>
        </button>
        <button
          type="button"
          onClick={clearCrewTrace}
          className="rounded px-1.5 py-0.5 text-[12px] text-gray-500 hover:bg-dark-600 hover:text-gray-300"
        >
          clear
        </button>
      </div>

      {open && (
        <div className="max-h-48 overflow-y-auto px-4 pb-3">
          <div className="space-y-1">
            {activeCrewSteps.map((step, index) => (
              <details
                key={`${step.ts}-${index}`}
                className="rounded border border-dark-600/70 bg-dark-900/50 px-2 py-1 font-mono text-[12px]"
              >
                <summary className="flex cursor-pointer list-none items-center gap-2">
                  <StatusIcon status={step.status} />
                  <span className="rounded bg-dark-700 px-1 py-0.5 text-[12px] text-gray-400">
                    {phaseLabel(step.agent_id, step.task_name)}
                  </span>
                  <span className={`shrink-0 font-semibold ${AGENT_ACCENT[step.agent_id] || "text-gray-300"}`}>
                    [{step.agent_name}]
                  </span>
                  <span className="shrink-0 text-gray-500">{step.task_name}</span>
                  {step.tool && (
                    <span className="shrink-0 text-accent-cyan">
                      {step.tool}
                      {step.tool_args && Object.keys(step.tool_args).length > 0
                        ? `(${Object.keys(step.tool_args).join(", ")})`
                        : "()"}
                    </span>
                  )}
                  {step.summary && (
                    <span className="min-w-0 flex-1 truncate text-gray-500">
                      {step.summary}
                    </span>
                  )}
                </summary>
                {step.summary && (
                  <p className="mt-1 whitespace-pre-wrap border-t border-dark-700 pt-1 text-[12px] text-gray-400">
                    {step.summary}
                  </p>
                )}
              </details>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}
