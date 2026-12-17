import { create } from "zustand";
import type {
  Message,
  Session,
  WSIncoming,
  AgentType,
  PersonaType,
  PersonaId,
  Mode,
  CrewStepEvent,
  ApprovalRequestEvent,
  Verdict,
  TurnStats,
  SteveProposal,
  TerminalPolicyStatus,
} from "../types";
import { ChatWebSocket } from "../api/websocket";
import { api } from "../api/client";

function mergeTerminalPolicy(
  prev: TerminalPolicyStatus | null,
  msg: WSIncoming
): TerminalPolicyStatus | null {
  if (!msg.workspace_mode && !msg.network_mode && msg.sandboxed === undefined) {
    return prev;
  }
  return {
    ...(prev ?? { enabled: true, allowed: true, workspace_mode: "ro", network_mode: "none" }),
    enabled: true,
    allowed: true,
    workspace_mode: msg.workspace_mode ?? prev?.workspace_mode ?? "ro",
    network_mode: msg.network_mode ?? prev?.network_mode ?? "none",
    sandboxed: msg.sandboxed ?? prev?.sandboxed,
  };
}

interface ChatState {
  sessions: Session[];
  activeSessionId: string | null;
  messages: Message[];
  isStreaming: boolean;
  streamContent: string;
  streamStartedAt: number | null;
  streamTokenCount: number;
  /** Structured verdict emitted during the current diagnostic turn. */
  pendingVerdict: Verdict | null;
  pendingStats: TurnStats | null;
  pendingSteve: SteveProposal | null;
  lastTurnStats: TurnStats | null;
  /** Last stream failure, surfaced in the chat instead of silently dropping the turn. */
  streamError: string | null;
  ws: ChatWebSocket | null;
  /** True once the agent websocket is open; used by the embed view auto-prompt. */
  agentConnected: boolean;
  activeAgent: AgentType;
  activePersona: PersonaType;
  /** Persona that answered the current/streamed turn (from the WS persona event). */
  streamPersona: PersonaId | null;
  streamEngine: string | null;
  publicUrls: { doctor?: string; guardian?: string };
  mode: Mode;
  cwd: string;
  execOutput: string;
  terminalConnected: boolean;
  terminalError: string | null;
  terminalHistory: string[];
  terminalPolicy: TerminalPolicyStatus | null;
  activeCrewSteps: CrewStepEvent[];
  pendingApprovals: ApprovalRequestEvent[];

  // Actions
  init: () => void;
  cleanup: () => void;
  loadSessions: () => Promise<void>;
  createSession: () => Promise<string>;
  switchSession: (id: string) => Promise<void>;
  deleteSession: (id: string) => Promise<void>;
  renameSession: (id: string, title: string) => Promise<void>;
  sendMessage: (text: string) => boolean;
  sendFollowUp: (prompt: string, persona?: PersonaType) => boolean;
  startTerminal: () => boolean;
  sendTerminalInput: (data: string) => boolean;
  sendTerminalResize: (cols: number, rows: number) => void;
  sendTerminalSignal: (signal?: string) => void;
  addTerminalHistory: (command: string) => void;
  setActiveAgent: (agent: AgentType) => void;
  setActivePersona: (persona: PersonaType) => void;
  setMode: (mode: Mode) => void;
  approveMutation: (id: string, approved: boolean) => boolean;
  clearCrewTrace: () => void;
}

export const useChatStore = create<ChatState>((set, get) => ({
  sessions: [],
  activeSessionId: null,
  messages: [],
  isStreaming: false,
  streamContent: "",
  streamStartedAt: null,
  streamTokenCount: 0,
  pendingVerdict: null,
  pendingStats: null,
  pendingSteve: null,
  lastTurnStats: null,
  streamError: null,
  ws: null,
  agentConnected: false,
  activeAgent: "local",
  activePersona: "assistant",
  streamPersona: null,
  streamEngine: null,
  publicUrls: {},
  mode: "agent",
  cwd: "~",
  execOutput: "",
  terminalConnected: false,
  terminalError: null,
  terminalHistory: [],
  terminalPolicy: null,
  activeCrewSteps: [],
  pendingApprovals: [],

  init: () => {
    const handler = (msg: WSIncoming) => {
      const state = get();

      if (msg.type === "session" && msg.session_id) {
        if (!state.activeSessionId) {
          set({ activeSessionId: msg.session_id });
        }
        get().loadSessions();
        api
          .agentStatus()
          .then((res) => {
            set((s) => ({
              publicUrls: res.public_urls ?? s.publicUrls,
              terminalPolicy: res.terminal ?? s.terminalPolicy,
            }));
          })
          .catch(() => {});
      }

      if (msg.type === "open_url" && msg.url) {
        const label = msg.title || msg.url;
        set((s) => ({
          streamContent:
            (s.streamContent ? `${s.streamContent}\n\n` : "") +
            `> **Open Link:** [${label}](${msg.url})\n\n`,
        }));
      }

      if (msg.type === "persona") {
        set({
          streamPersona: (msg.data as PersonaId) || null,
          streamEngine: msg.engine_label || msg.engine || null,
        });
      }

      if (msg.type === "crew_step" && msg.agent_id && msg.task_name && msg.status) {
        const step: CrewStepEvent = {
          type: "crew_step",
          agent_id: msg.agent_id,
          agent_name: msg.agent_name || msg.agent_id,
          task_name: msg.task_name,
          status: msg.status,
          tool: msg.tool,
          tool_args: msg.tool_args,
          summary: msg.summary,
          ts: msg.ts || new Date().toISOString(),
        };
        set((s) => ({
          activeCrewSteps: [...s.activeCrewSteps, step].slice(-80),
        }));
      }

      if (msg.type === "approval_required" && msg.id && msg.tool) {
        const approval: ApprovalRequestEvent = {
          type: "approval_required",
          id: msg.id,
          tool: msg.tool as ApprovalRequestEvent["tool"],
          args: msg.args || {},
          rationale: msg.rationale || "",
          diff: msg.diff,
        };
        set((s) => ({
          pendingApprovals: [
            ...s.pendingApprovals.filter((item) => item.id !== approval.id),
            approval,
          ],
        }));
      }

      if (msg.type === "verdict" && msg.verdict) {
        set({ pendingVerdict: msg.verdict });
      }

      if (msg.type === "turn_stats" && msg.stats) {
        set({
          pendingStats: msg.stats,
          lastTurnStats: msg.stats,
          pendingSteve: msg.steve ?? get().pendingSteve,
        });
      }

      if (msg.type === "token" && msg.data) {
        const addedTokens = Math.max(1, Math.ceil(msg.data.length / 4));
        set((s) => ({
          streamContent: s.streamContent + msg.data,
          streamTokenCount: s.streamTokenCount + addedTokens,
        }));
      }

      if (msg.type === "done") {
        const current = get();
        const content = current.streamContent;
        const verdict = current.pendingVerdict;
        const steve = current.pendingSteve;
        let stats = current.pendingStats;
        if (!stats && content && current.streamStartedAt !== null) {
          const elapsedMs = Math.max(1, Math.round(performance.now() - current.streamStartedAt));
          const compTokens = current.streamTokenCount || Math.max(1, Math.ceil(content.length / 4));
          stats = {
            completion_tokens: compTokens,
            total_tokens: compTokens,
            tokens_per_second: Math.round((compTokens / (elapsedMs / 1000)) * 10) / 10,
            elapsed_ms: elapsedMs,
            estimated: true,
          };
        }
        if (content) {
          const hasMeta = Boolean(verdict || steve || stats);
          const assistantMsg: Message = {
            id: crypto.randomUUID(),
            session_id: msg.session_id || state.activeSessionId || "",
            role: "assistant",
            content,
            persona: current.streamPersona,
            metadata: hasMeta
              ? {
                  ...(verdict ? { verdict } : {}),
                  ...(steve ? { steve } : {}),
                  ...(stats ? { stats } : {}),
                }
              : undefined,
            created_at: new Date().toISOString(),
          };
          set((s) => ({
            messages: [...s.messages, assistantMsg],
            isStreaming: false,
            streamContent: "",
            streamStartedAt: null,
            streamTokenCount: 0,
            pendingVerdict: null,
            pendingStats: null,
            pendingSteve: null,
            lastTurnStats: stats ?? s.lastTurnStats,
            streamError: null,
          }));
        } else {
          set({
            isStreaming: false,
            streamContent: "",
            streamStartedAt: null,
            streamTokenCount: 0,
            pendingVerdict: null,
            pendingStats: null,
            pendingSteve: null,
            streamError: null,
          });
        }
      }

      if (msg.type === "error") {
        const detail = msg.data || "The agent request failed.";
        console.error("[agent] stream error:", detail);
        const partial = get().streamContent;
        set((s) => ({
          messages: partial
            ? [
                ...s.messages,
                {
                  id: crypto.randomUUID(),
                  session_id: msg.session_id || s.activeSessionId || "",
                  role: "assistant" as const,
                  content: partial,
                  persona: s.streamPersona,
                  created_at: new Date().toISOString(),
                },
              ]
            : s.messages,
          isStreaming: false,
          streamContent: "",
          streamError: detail,
          execOutput: "",
          streamPersona: null,
        }));
      }

      if (msg.type === "exec_output" && msg.data) {
        set((s) => ({ execOutput: s.execOutput + msg.data }));
      }

      if (msg.type === "exec_done") {
        set({ isStreaming: false, execOutput: "" });
      }

      if (msg.type === "exec_cwd" && msg.cwd) {
        set({ cwd: msg.cwd });
      }

      if (msg.type === "terminal_ready") {
        set((s) => ({
          terminalConnected: true,
          terminalError: null,
          terminalPolicy: mergeTerminalPolicy(s.terminalPolicy, msg),
        }));
      }

      if (msg.type === "terminal_output" && msg.data) {
        set((s) => ({ execOutput: s.execOutput + msg.data }));
      }

      if (msg.type === "terminal_exit") {
        set({ terminalConnected: false, isStreaming: false });
      }

      if (msg.type === "terminal_cwd" && msg.cwd) {
        set({ cwd: msg.cwd });
      }

      if (msg.type === "terminal_sync") {
        set((s) => ({
          terminalHistory: msg.history || [],
          cwd: msg.cwd || s.cwd,
          terminalConnected: true,
          terminalError: null,
          terminalPolicy: mergeTerminalPolicy(s.terminalPolicy, msg),
        }));
      }

      if (msg.type === "terminal_error") {
        const detail = msg.data || "Terminal is unavailable.";
        set((s) => ({
          terminalConnected: false,
          terminalError: detail,
          isStreaming: false,
          streamError: detail,
          execOutput: s.execOutput + `\r\n\x1b[31m${detail}\x1b[0m\r\n`,
        }));
      }
    };

    const ws = new ChatWebSocket(handler, {
      onClose: () => {
        set({ agentConnected: false });
        const state = get();
        if (state.isStreaming) {
          const partial = state.streamContent;
          set((s) => ({
            messages: partial
              ? [
                  ...s.messages,
                  {
                    id: crypto.randomUUID(),
                    session_id: s.activeSessionId || "",
                    role: "assistant" as const,
                    content: partial,
                    persona: s.streamPersona,
                    created_at: new Date().toISOString(),
                  },
                ]
              : s.messages,
            isStreaming: false,
            streamContent: "",
            streamError: "Connection to the agent was interrupted. Reconnecting…",
            terminalConnected: false,
          }));
          return;
        }
        set({ isStreaming: false, streamContent: "", terminalConnected: false });
      },
      onError: () => {
        set((s) => ({
          isStreaming: false,
          streamContent: "",
          streamError: s.isStreaming
            ? "Could not reach the agent backend."
            : s.streamError,
          terminalConnected: false,
          agentConnected: false,
        }));
      },
      onOpen: () => {
        set({ agentConnected: true });
        if (get().mode === "terminal") {
          get().startTerminal();
        }
      },
    });
    ws.connect();
    set({ ws });

    get().loadSessions();
    api
      .agentStatus()
      .then((res) => {
        set((s) => ({
          publicUrls: res.public_urls ?? s.publicUrls,
          terminalPolicy: res.terminal ?? s.terminalPolicy,
        }));
      })
      .catch(() => {});
  },

  cleanup: () => {
    get().ws?.disconnect();
    set({ ws: null, agentConnected: false });
  },

  loadSessions: async () => {
    try {
      const sessions = await api.listSessions();
      set({ sessions });
    } catch {
      // ignore
    }
  },

  createSession: async () => {
    const session = await api.createSession();
    await get().loadSessions();
    set({ activeSessionId: session.id, messages: [], streamError: null });
    return session.id;
  },

  switchSession: async (id: string) => {
    try {
      const session = await api.getSession(id);
      const messages: Message[] = (session.messages || []).map((m) => ({
        id: m.id,
        session_id: id,
        role: m.role as "user" | "assistant",
        content: m.content,
        persona: (m.persona as PersonaId) ?? null,
        metadata: (m.metadata as Message["metadata"]) ?? null,
        created_at: m.created_at,
      }));
      const lastWithStats = [...messages]
        .reverse()
        .find((m) => m.role === "assistant" && m.metadata?.stats)?.metadata?.stats ?? null;
      set({
        activeSessionId: id,
        messages,
        isStreaming: false,
        streamContent: "",
        streamStartedAt: null,
        streamTokenCount: 0,
        pendingVerdict: null,
        pendingStats: null,
        pendingSteve: null,
        lastTurnStats: lastWithStats,
        streamError: null,
        streamPersona: null,
        streamEngine: null,
      });
      if (get().mode === "terminal") {
        get().startTerminal();
      }
    } catch {
      // ignore
    }
  },

  deleteSession: async (id: string) => {
    await api.deleteSession(id);
    const state = get();
    if (state.activeSessionId === id) {
      set({ activeSessionId: null, messages: [], streamError: null });
    }
    await get().loadSessions();
  },

  renameSession: async (id: string, title: string) => {
    await api.updateSession(id, title.trim() || "New Chat");
    await get().loadSessions();
  },

  sendMessage: (text: string) => {
    const state = get();
    if (state.isStreaming || !text.trim()) return false;

    const payloadText = text.trim();

    if (state.mode === "terminal") {
      const sent =
        state.ws?.send({
          type: "exec",
          data: payloadText,
          session_id: state.activeSessionId || undefined,
        }) ?? false;

      if (!sent) return false;

      set({ isStreaming: true, execOutput: "" });
      return true;
    }

    const sent =
      state.ws?.send({
        type: "message",
        data: payloadText,
        session_id: state.activeSessionId || undefined,
        persona: state.activePersona,
      }) ?? false;

    if (!sent) {
      return false;
    }

    const userMsg: Message = {
      id: crypto.randomUUID(),
      session_id: state.activeSessionId || "",
      role: "user",
      content: payloadText,
      created_at: new Date().toISOString(),
    };

    set((s) => ({
      messages: [...s.messages, userMsg],
      isStreaming: true,
      streamContent: "",
      streamStartedAt: performance.now(),
      streamTokenCount: 0,
      pendingVerdict: null,
      pendingStats: null,
      pendingSteve: null,
      streamError: null,
      streamPersona: null,
      activeCrewSteps: [],
    }));

    return true;
  },

  sendFollowUp: (prompt: string, persona?: PersonaType) => {
    if (persona) {
      set({ activePersona: persona });
    }
    return get().sendMessage(prompt);
  },

  startTerminal: () => {
    const state = get();
    if (!state.ws?.connected) {
      return false;
    }
    if (state.terminalPolicy && !state.terminalPolicy.allowed) {
      set({
        terminalConnected: false,
        terminalError: state.terminalPolicy.reason || "Terminal access restricted",
      });
      return false;
    }
    const sent = state.ws.send({
      type: "terminal_start",
      session_id: state.activeSessionId || undefined,
    });
    if (sent) {
      set({ execOutput: "", terminalError: null });
    }
    return sent;
  },

  sendTerminalInput: (data: string) => {
    const state = get();
    if (!state.terminalConnected) {
      if (state.terminalError || (state.terminalPolicy && !state.terminalPolicy.allowed)) {
        return false;
      }
      const started = get().startTerminal();
      if (!started) return false;
    }

    return (
      state.ws?.send({
        type: "terminal_input",
        data,
      }) ?? false
    );
  },

  sendTerminalResize: (cols: number, rows: number) => {
    get().ws?.send({
      type: "terminal_resize",
      cols,
      rows,
    });
  },

  sendTerminalSignal: (signal = "SIGINT") => {
    get().ws?.send({
      type: "terminal_signal",
      signal,
    });
  },

  addTerminalHistory: (command: string) => {
    const trimmed = command.trim();
    if (!trimmed) return;

    set((s) => ({ terminalHistory: [...s.terminalHistory, trimmed] }));
    get().ws?.send({
      type: "terminal_history",
      command: trimmed,
    });
  },

  setActiveAgent: (agent: AgentType) => {
    set({ activeAgent: agent });
  },

  setActivePersona: (persona: PersonaType) => {
    set({ activePersona: persona });
  },

  setMode: (mode: Mode) => {
    set({ mode });
    if (mode === "terminal") {
      get().startTerminal();
    }
  },

  approveMutation: (id: string, approved: boolean) => {
    const state = get();
    const approval = state.pendingApprovals.find((item) => item.id === id);
    if (!approval) return false;
    const sent =
      state.ws?.send({
        type: "approval",
        id,
        approved,
        session_id: state.activeSessionId || undefined,
      }) ?? false;
    if (!sent) return false;
    set((s) => ({
      pendingApprovals: s.pendingApprovals.filter((item) => item.id !== id),
      isStreaming: true,
      streamContent: "",
      streamError: null,
    }));
    return true;
  },

  clearCrewTrace: () => {
    set({ activeCrewSteps: [] });
  },
}));
