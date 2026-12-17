import { Link } from "react-router-dom";
import {
  FolderOpen, MessageSquare, Settings, Terminal, UserRound, Layers, ShieldAlert,
} from "lucide-react";
import { useChatStore } from "../../stores/chatStore";

const PERSONA_LABELS = {
  auto: "Auto — Assistant · Otto · Steve",
  assistant: "Assistant",
  otto: "Outage Otto",
  steve: "Software Steve",
} as const;

export default function ContextRail() {
  const {
    activeSessionId,
    sessions,
    messages,
    pendingVerdict,
    activePersona,
    mode,
    cwd,
    terminalConnected,
    terminalError,
    terminalPolicy,
    agentConnected,
    terminalHistory,
    activeCrewSteps,
    pendingApprovals,
  } = useChatStore();
  const session = sessions.find((item) => item.id === activeSessionId);
  const latestVerdict =
    pendingVerdict ??
    [...messages]
      .reverse()
      .find((m) => m.metadata?.verdict)?.metadata?.verdict ??
    null;

  return (
    <aside className="hidden w-64 shrink-0 flex-col border-l border-dark-600 bg-dark-800/70 xl:flex">
      <div className="border-b border-dark-600 px-4 py-4">
        <div className="text-[12px] font-bold uppercase tracking-[0.12em] text-gray-500">
          Session context
        </div>
        <h2 className="mt-2 flex items-center gap-2 text-sm font-semibold text-gray-200">
          <MessageSquare size={14} className="text-accent-blue" />
          <span className="truncate">{session?.title || "New chat"}</span>
        </h2>
        <p className="mt-1 font-mono text-[12px] text-gray-500">
          {activeSessionId?.slice(0, 8) || "not started"}
        </p>
      </div>

      <div className="space-y-4 px-4 py-4">
        <div>
          <div className="mb-1 text-[12px] font-bold uppercase tracking-[0.12em] text-gray-500">
            Persona
          </div>
          <div className="flex items-center gap-2 text-sm text-gray-300">
            <UserRound size={14} className="text-accent-purple" />
            {PERSONA_LABELS[activePersona]}
          </div>
        </div>

        <div>
          <div className="mb-1 text-[12px] font-bold uppercase tracking-[0.12em] text-gray-500">
            Crew pipeline
          </div>
          {activeCrewSteps.length === 0 ? (
            <p className="text-xs text-gray-500">No active crew. The flow starts on the next diagnostic turn.</p>
          ) : (
            <ul className="space-y-1">
              {Array.from(new Map(activeCrewSteps.map((step) => [step.agent_id, step])).values()).map(
                (step) => (
                  <li
                    key={step.agent_id}
                    className="flex items-center gap-2 rounded border border-dark-600 bg-dark-900/60 px-2 py-1 text-[12px]"
                  >
                    <Layers size={12} className="shrink-0 text-accent-cyan" />
                    <span className="truncate text-gray-300">{step.agent_name}</span>
                    <span
                      className={`ml-auto shrink-0 ${
                        step.status === "completed"
                          ? "text-emerald-400"
                          : step.status === "failed"
                            ? "text-red-400"
                            : "text-amber-300"
                      }`}
                    >
                      {step.status}
                    </span>
                  </li>
                )
              )}
            </ul>
          )}
          {pendingApprovals.length > 0 && (
            <div className="mt-2 flex items-center gap-2 rounded border border-amber-500/40 bg-amber-500/10 px-2 py-1 text-[12px] text-amber-200">
              <ShieldAlert size={12} />
              {pendingApprovals.length} approval request
              {pendingApprovals.length === 1 ? "" : "s"} waiting
            </div>
          )}
        </div>

        {latestVerdict && (
          <div>
            <div className="mb-1 text-[12px] font-bold uppercase tracking-[0.12em] text-gray-500">
              Active diagnosis
            </div>
            <div className="space-y-1.5 rounded border border-dark-600 bg-dark-900/60 px-2.5 py-2 text-[12px]">
              <div className="truncate font-mono text-gray-200">
                {latestVerdict.root_cause_partition
                  ? `${latestVerdict.root_cause_partition}/`
                  : ""}
                {latestVerdict.root_cause_service || "undetermined"}
              </div>
              <div className="flex items-center justify-between text-[12px] text-gray-400">
                <span>Action: {latestVerdict.recommended_action || "none"}</span>
                <span>{Math.round((latestVerdict.confidence ?? 0) * 100)}%</span>
              </div>
              {!!latestVerdict.golden_signals?.length && (
                <div className="flex flex-wrap gap-1 pt-0.5">
                  {latestVerdict.golden_signals.map((gs) => (
                    <span
                      key={gs.signal}
                      className={`rounded px-1.5 py-0.5 text-[12px] uppercase ${
                        gs.covered
                          ? "bg-emerald-500/15 text-emerald-300"
                          : "bg-amber-500/15 text-amber-300"
                      }`}
                    >
                      {gs.signal.slice(0, 3)}
                    </span>
                  ))}
                </div>
              )}
            </div>
          </div>
        )}

        <div>
          <div className="mb-1 text-[12px] font-bold uppercase tracking-[0.12em] text-gray-500">
            Mode
          </div>
          <div className="flex items-center gap-2 text-sm text-gray-300">
            <Terminal size={14} className={mode === "terminal" ? "text-emerald-400" : "text-accent-purple"} />
            {mode === "terminal" ? "Terminal" : "Agent"}
            {mode === "terminal" && (
              <span
                className={`ml-auto text-[12px] ${
                  terminalConnected
                    ? "text-emerald-400"
                    : terminalError || (terminalPolicy && !terminalPolicy.allowed)
                      ? "text-red-400"
                      : "text-amber-400"
                }`}
              >
                {terminalConnected
                  ? "connected"
                  : terminalError || (terminalPolicy && !terminalPolicy.allowed)
                    ? "blocked"
                    : !agentConnected
                      ? "disconnected"
                      : "connecting"}
              </span>
            )}
          </div>
        </div>

        <div>
          <div className="mb-1 text-[12px] font-bold uppercase tracking-[0.12em] text-gray-500">
            Working directory
          </div>
          <div className="flex items-center gap-2 truncate font-mono text-xs text-gray-400">
            <FolderOpen size={14} className="shrink-0 text-accent-cyan" />
            <span className="truncate">{cwd || "~"}</span>
          </div>
        </div>

        <div>
          <div className="mb-1 text-[12px] font-bold uppercase tracking-[0.12em] text-gray-500">
            Recent commands
          </div>
          {terminalHistory.length === 0 ? (
            <p className="text-xs text-gray-500">No commands in this session yet.</p>
          ) : (
            <ul className="space-y-1">
              {terminalHistory.slice(-5).reverse().map((command, index) => (
                <li key={`${command}-${index}`} className="truncate rounded border border-dark-600 bg-dark-900/60 px-2 py-1 font-mono text-[12px] text-gray-400">
                  {command}
                </li>
              ))}
            </ul>
          )}
        </div>
      </div>

      <div className="mt-auto border-t border-dark-600 p-3">
        <Link to="/settings" className="s-btn s-btn-ghost w-full">
          <Settings size={14} />
          Settings
        </Link>
      </div>
    </aside>
  );
}
