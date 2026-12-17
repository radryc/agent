export interface SignalContribution {
  signal:
    | "trace_leaf"
    | "rollout_change"
    | "topology_probe"
    | "alert_precedence"
    | "log_spike"
    | "metric_shift";
  weight: number;
  summary: string;
  evidence_ids?: string[];
}

export interface VerdictCandidate {
  partition?: string;
  service?: string;
  score?: number;
  confidence?: number;
  rationale?: string;
  relation?: string;
  signals?: SignalContribution[];
}

export interface VerdictImprovement {
  title?: string;
  category?: string;
  rationale?: string;
  proposed_change?: string;
  target?: string;
  confidence?: number;
}

export interface CausalStep {
  stage: "change" | "root_cause" | "propagation" | "symptom" | "impact";
  timestamp?: string | null;
  partition?: string;
  service?: string;
  summary: string;
  evidence_ids?: string[];
}

export interface TimelineItem {
  ts: string;
  kind:
    | "rollout"
    | "alert"
    | "metric_shift"
    | "log_spike"
    | "trace_error"
    | "probe_failure"
    | "guardian_event";
  partition?: string;
  service?: string;
  title: string;
  detail?: string;
  severity?: string;
  evidence_id?: string;
}

export interface ChangeCorrelation {
  intent: string;
  revision?: string;
  applied_at?: string;
  minutes_before_onset?: number | null;
  assets?: string[];
  health_status?: string;
  rollback?: boolean;
  rollback_reason?: string;
  summary?: string;
}

export interface SLOImpact {
  slo_id: string;
  name?: string;
  service?: string;
  status?: string;
  objective?: number;
  current_sli?: number | null;
  budget_remaining?: number | null;
  fast_burn?: number | null;
  slow_burn?: number | null;
}

export interface EvidenceRecord {
  id?: string;
  kind: string;
  source: string;
  query: string;
  result_summary: string;
  raw_hash?: string;
  empty?: boolean;
  metadata?: Record<string, unknown>;
}

export interface GoldenSignalCoverage {
  signal: "latency" | "traffic" | "errors" | "saturation";
  covered: boolean;
  status?: "covered_with_data" | "covered_zero" | "gap" | "unknown";
  evidence?: string[];
  gap?: string;
  recommended_query?: string;
}

export interface DeepLink {
  label: string;
  product: "doctor" | "guardian";
  path: string;
}

export interface FollowUpAction {
  label: string;
  prompt: string;
  persona?: PersonaId;
}

export interface Verdict {
  summary?: string;
  root_cause_partition?: string;
  root_cause_service?: string;
  confidence?: number;
  cross_partition?: boolean;
  escalate?: boolean;
  escalation_target?: string;
  escalation_reason?: string;
  recommended_action?: string;
  recommendation_target?: string;
  rationale?: string;
  falsification?: string;
  evidence_ids?: string[];
  candidates?: VerdictCandidate[];
  improvements?: VerdictImprovement[];
  golden_signals?: GoldenSignalCoverage[];
  causal_chain?: CausalStep[];
  correlated_timeline?: TimelineItem[];
  change_correlations?: ChangeCorrelation[];
  slo_impacts?: SLOImpact[];
  evidence?: EvidenceRecord[];
  deep_links?: DeepLink[];
  follow_ups?: FollowUpAction[];
  otto_response?: string;
}

export interface SteveProposal {
  files_changed?: string[];
  unified_diff?: string;
  validation_result?: string;
  verification_command?: string;
  harness_version?: string;
  gate_triggers?: string[];
  quote_repairs?: number;
}

export interface TurnStats {
  prompt_tokens?: number;
  completion_tokens?: number;
  total_tokens?: number;
  tokens_per_second?: number;
  prompt_per_second?: number;
  elapsed_ms?: number;
  llm_ms?: number;
  llm_calls?: number;
  tool_calls?: number;
  rounds?: number;
  model?: string;
  estimated?: boolean;
}

export interface MessageMetadata {
  verdict?: Verdict;
  steve?: SteveProposal;
  stats?: TurnStats;
}

export interface Message {
  id: string;
  session_id: string;
  role: "user" | "assistant" | "system";
  content: string;
  persona?: PersonaId | null;
  metadata?: MessageMetadata | null;
  created_at: string;
}

export interface Session {
  id: string;
  title: string;
  active_persona?: PersonaId | null;
  created_at: string;
  updated_at: string;
  messages?: Message[];
}

export interface AgentInfo {
  name: string;
  system_prompt: string;
  model: string;
}

export interface HealthStatus {
  status: string;
  llm: string;
  version: string;
}

export type PersonaId = "assistant" | "otto" | "steve";
export type PersonaType = "auto" | PersonaId;

export type CrewAgentId =
  | "rca_correlator"
  | "telemetry_hound"
  | "topology_auditor"
  | "software_steve"
  | "outage_otto"
  | (string & {});

export interface CrewStepEvent {
  type: "crew_step";
  agent_id: CrewAgentId;
  agent_name: string;
  task_name: string;
  status: "started" | "tool_call" | "tool_result" | "completed" | "failed";
  tool?: string;
  tool_args?: Record<string, unknown>;
  summary?: string;
  ts: string;
}

export interface ApprovalRequestEvent {
  type: "approval_required";
  id: string;
  tool: string;
  args: Record<string, unknown>;
  rationale: string;
  diff?: string;
}

export interface TerminalPolicyStatus {
  enabled: boolean;
  allowed: boolean;
  workspace_mode: "none" | "ro" | "rw";
  network_mode: "none" | "packages" | "egress";
  idle_timeout_seconds?: number;
  max_sessions?: number;
  subject?: string;
  source?: string;
  reason?: string;
  sandbox_configured?: boolean;
  sandboxed?: boolean;
  require_sandbox?: boolean;
}

export interface WSIncoming {
  type:
    | "token"
    | "done"
    | "error"
    | "session"
    | "persona"
    | "pong"
    | "verdict"
    | "turn_stats"
    | "crew_step"
    | "approval_required"
    | "open_url"
    | "exec_output"
    | "exec_done"
    | "exec_cwd"
    | "terminal_ready"
    | "terminal_output"
    | "terminal_exit"
    | "terminal_cwd"
    | "terminal_sync"
    | "terminal_error";
  data?: string;
  url?: string;
  title?: string;
  session_id?: string;
  verdict?: Verdict;
  stats?: TurnStats;
  steve?: SteveProposal;
  exit_code?: number;
  cwd?: string;
  cols?: number;
  rows?: number;
  history?: string[];
  workspace_mode?: "none" | "ro" | "rw";
  network_mode?: "none" | "packages" | "egress";
  sandboxed?: boolean;
  // persona event fields
  name?: string;
  role?: string;
  avatar?: string;
  accent?: string;
  engine?: string;
  engine_label?: string;
  reason?: string;
  // crew_step fields
  agent_id?: CrewAgentId;
  agent_name?: string;
  task_name?: string;
  status?: CrewStepEvent["status"];
  tool?: string;
  tool_args?: Record<string, unknown>;
  summary?: string;
  ts?: string;
  // approval_required fields
  id?: string;
  args?: Record<string, unknown>;
  rationale?: string;
  diff?: string;
}

export type AgentType = "local" | "opencode";

export type Mode = "agent" | "terminal";

export interface WSOutgoing {
  type:
    | "message"
    | "ping"
    | "exec"
    | "terminal_start"
    | "terminal_input"
    | "terminal_resize"
    | "terminal_signal"
    | "terminal_history"
    | "approval";
  data?: string;
  session_id?: string;
  agent?: AgentType;
  persona?: PersonaType;
  cols?: number;
  rows?: number;
  signal?: string;
  command?: string;
  // approval response
  id?: string;
  approved?: boolean;
}
