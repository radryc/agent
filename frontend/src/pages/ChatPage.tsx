import { useEffect, useRef, useCallback, useState } from "react";
import { useLocation, useParams, useSearchParams } from "react-router-dom";
import { useChatStore } from "../stores/chatStore";
import type { Mode } from "../types";
import Terminal, { type TerminalHandle } from "../components/terminal/Terminal";
import ChatMessages from "../components/chat/ChatMessages";
import ChatInput from "../components/chat/ChatInput";
import CrewTimeline from "../components/chat/CrewTimeline";
import ApprovalCard from "../components/chat/ApprovalCard";
import SsoStatusButton from "../components/layout/SsoStatusButton";
import ContextRail from "../components/chat/ContextRail";
import NightwatchBanner from "../components/nightwatch/NightwatchBanner";

function decodeTriagePayload(value: string): { prompt?: string; title?: string } | null {
  try {
    const base64 = value.replace(/-/g, "+").replace(/_/g, "/");
    const padded = base64 + "=".repeat((4 - (base64.length % 4)) % 4);
    const bytes = Uint8Array.from(atob(padded), (char) => char.charCodeAt(0));
    const parsed = JSON.parse(new TextDecoder().decode(bytes));
    return parsed && typeof parsed === "object" ? parsed : null;
  } catch {
    return null;
  }
}

const AGENT_PROMPTS: Record<string, string> = {
  local: "$ ",
  opencode: "\x1b[35mopencode\x1b[0m $ ",
};

export default function ChatPage() {
  const { sessionId } = useParams();
  const terminalRef = useRef<TerminalHandle>(null);
  const {
    activeSessionId,
    activeAgent,
    activePersona,
    setActivePersona,
    streamPersona,
    streamEngine,
    lastTurnStats,
    sessions,
    switchSession,
    createSession,
    sendMessage,
    renameSession,
    isStreaming,
    mode,
    cwd,
    execOutput,
    setMode,
    startTerminal,
    sendTerminalInput,
    sendTerminalResize,
    sendTerminalSignal,
    addTerminalHistory,
    terminalConnected,
    terminalError,
    terminalPolicy,
    agentConnected,
  } = useChatStore();

  const activeSession = sessions.find((s) => s.id === activeSessionId);
  const [editingTitle, setEditingTitle] = useState(false);
  const [titleDraft, setTitleDraft] = useState("");
  const [view, setView] = useState<"chat" | "split" | "terminal">("chat");
  const [searchParams, setSearchParams] = useSearchParams();
  const location = useLocation();
  const triageHandled = useRef(false);
  const autoPromptHandled = useRef(false);

  const prompt = AGENT_PROMPTS[activeAgent] || "$ ";

  const personaLabel =
    activePersona === "auto"
      ? streamPersona
        ? streamPersona === "steve"
          ? "Steve"
          : "Otto"
        : "Auto"
      : activePersona === "steve"
        ? "Steve"
        : "Otto";

  useEffect(() => {
    if (sessionId && sessionId !== activeSessionId) {
      switchSession(sessionId);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sessionId]);

  useEffect(() => {
    const raw = searchParams.get("triage");
    if (!raw || triageHandled.current || !agentConnected) return;
    triageHandled.current = true;
    const payload = decodeTriagePayload(raw);
    if (!payload?.prompt) {
      setSearchParams({}, { replace: true });
      return;
    }
    void (async () => {
      const id = await createSession();
      if (payload.title) await renameSession(id, payload.title);
      sendMessage(payload.prompt as string);
      const next = new URLSearchParams(searchParams);
      next.delete("triage");
      setSearchParams(next, { replace: true });
    })();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [agentConnected, searchParams]);

  useEffect(() => {
    const state = location.state as { autoPrompt?: string } | null;
    if (
      !state?.autoPrompt ||
      autoPromptHandled.current ||
      !agentConnected ||
      !activeSessionId ||
      (sessionId && activeSessionId !== sessionId)
    ) {
      return;
    }
    autoPromptHandled.current = true;
    sendMessage(state.autoPrompt);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [agentConnected, activeSessionId, sessionId, location.state]);

  // In agent mode the conversation is rendered as chat bubbles. The terminal
  // is mounted in split and terminal views, where it streams shell output directly.
  const prevLenRef = useRef(0);
  useEffect(() => {
    prevLenRef.current = 0;
  }, [view]);

  useEffect(() => {
    const term = terminalRef.current;
    if (!term || view === "chat") {
      prevLenRef.current = 0;
      return;
    }
    if (execOutput.length < prevLenRef.current) {
      prevLenRef.current = 0;
    }
    const delta = execOutput.slice(prevLenRef.current);
    if (delta) {
      term.writeRaw(delta);
      prevLenRef.current = execOutput.length;
    }
  }, [execOutput, view]);

  // Ensure terminal starts when agentConnected arrives in split or terminal view.
  useEffect(() => {
    if (
      (view === "terminal" || view === "split") &&
      agentConnected &&
      !terminalConnected &&
      !terminalError
    ) {
      startTerminal();
    }
  }, [view, agentConnected, terminalConnected, terminalError, startTerminal]);

  // Focus xterm whenever the PTY connects while a terminal pane is visible.
  useEffect(() => {
    if (terminalConnected && (view === "terminal" || view === "split")) {
      const id = window.requestAnimationFrame(() => terminalRef.current?.focus());
      return () => window.cancelAnimationFrame(id);
    }
  }, [terminalConnected, view]);

  // Ctrl+E toggles between the rich workspace and the terminal view.
  useEffect(() => {
    if (mode !== "agent") return;
    const onKey = (event: KeyboardEvent) => {
      if (event.ctrlKey && event.key.toLowerCase() === "e") {
        event.preventDefault();
        setView("terminal");
        setMode("terminal");
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [mode, setMode]);

  const handleSend = useCallback(
    (text: string) => {
      sendMessage(text);
    },
    [sendMessage]
  );

  const handleCancel = useCallback(() => {
    sendTerminalSignal("SIGINT");
  }, [sendTerminalSignal]);

  const handleSetMode = useCallback(
    (newMode: Mode) => {
      setMode(newMode);
      setView(newMode === "terminal" ? "terminal" : "chat");
    },
    [setMode]
  );

  const changeView = useCallback(
    (next: "chat" | "split" | "terminal") => {
      setView(next);
      setMode(next === "terminal" ? "terminal" : "agent");
    },
    [setMode]
  );

  const handleTerminalStart = useCallback(() => {
    startTerminal();
  }, [startTerminal]);

  const handleTerminalInput = useCallback(
    (data: string) => {
      sendTerminalInput(data);
    },
    [sendTerminalInput]
  );

  const handleTerminalResize = useCallback(
    (cols: number, rows: number) => {
      sendTerminalResize(cols, rows);
    },
    [sendTerminalResize]
  );

  const handleTerminalSignal = useCallback(
    (name?: string) => {
      sendTerminalSignal(name || "SIGINT");
    },
    [sendTerminalSignal]
  );

  const handleTerminalHistory = useCallback(
    (command: string) => {
      addTerminalHistory(command);
    },
    [addTerminalHistory]
  );

  return (
    <div className="flex flex-col h-full bg-dark-900">
      {/* Status bar */}
      <div className="shrink-0 flex items-center gap-3 px-4 py-2 border-b border-dark-600 bg-dark-800/80 text-xs">
        <span className="text-gray-500">Session</span>
        {editingTitle && activeSessionId ? (
          <input
            className="bg-dark-700 border border-accent-blue rounded px-1.5 py-0.5 text-xs text-gray-100 outline-none font-mono w-40"
            value={titleDraft}
            onChange={(e) => setTitleDraft(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter") {
                renameSession(activeSessionId, titleDraft);
                setEditingTitle(false);
              } else if (e.key === "Escape") {
                setEditingTitle(false);
              }
            }}
            onBlur={() => {
              if (titleDraft.trim()) {
                renameSession(activeSessionId, titleDraft);
              }
              setEditingTitle(false);
            }}
            autoFocus
          />
        ) : (
          <button
            type="button"
            className="font-mono text-[12px] text-gray-300 transition-colors hover:text-accent-blue"
            title="Double-click to rename"
            onDoubleClick={() => {
              if (activeSessionId) {
                setEditingTitle(true);
                setTitleDraft(activeSession?.title || "New Chat");
              }
            }}
          >
            {activeSession?.title || activeSessionId?.slice(0, 8) || "..."}
          </button>
        )}
        <span className="text-gray-700">|</span>
        <span className="text-gray-500">Persona</span>
        <div className="flex items-center gap-0.5 rounded border border-dark-600 bg-dark-900/60 p-0.5">
          {(["auto", "assistant", "otto", "steve"] as const).map((p) => {
            const selected = activePersona === p;
            const activeStyle =
              p === "assistant"
                ? "bg-emerald-500/20 text-emerald-300"
                : p === "steve"
                  ? "bg-purple-500/20 text-purple-300"
                  : "bg-dark-600 text-accent-blue";
            return (
              <button
                key={p}
                type="button"
                onClick={() => setActivePersona(p)}
                title={
                  p === "assistant"
                    ? "Pin Assistant for general research, web, local tools, skills & subagents"
                    : p === "steve"
                      ? "Pin Software Steve as main chat & coding harness"
                      : p === "otto"
                        ? "Pin Outage Otto for SRE diagnostics"
                        : `Auto-route (${personaLabel})`
                }
                className={`rounded px-1.5 py-0.5 text-[12px] font-medium capitalize transition-colors ${
                  selected ? activeStyle : "text-gray-500 hover:text-gray-300"
                }`}
              >
                {p === "auto" && streamPersona ? `auto (${personaLabel})` : p}
              </button>
            );
          })}
        </div>
        {streamEngine && (
          <span className="hidden md:inline text-gray-600 text-[12px]">{streamEngine}</span>
        )}
        <span className="text-gray-700">|</span>
        <span className="text-gray-500">View</span>
        <div className="flex items-center gap-1 rounded border border-dark-600 bg-dark-900/60 p-0.5">
          {(["chat", "split", "terminal"] as const).map((option) => {
            const blocked =
              option !== "chat" && terminalPolicy !== null && !terminalPolicy.allowed;
            return (
              <button
                key={option}
                type="button"
                onClick={() => changeView(option)}
                title={blocked ? terminalPolicy?.reason || "Terminal access restricted" : undefined}
                className={`rounded px-1.5 py-0.5 text-[12px] font-medium capitalize transition-colors ${
                  view === option
                    ? "bg-dark-600 text-accent-blue"
                    : blocked
                      ? "text-gray-600 hover:text-gray-400"
                      : "text-gray-500 hover:text-gray-300"
                }`}
              >
                {option}
              </button>
            );
          })}
        </div>
        <span className="text-gray-600 text-[12px]">Ctrl+E</span>
        {(mode === "terminal" || view === "split") && (
          <>
            <span className="text-gray-700">|</span>
            {(() => {
              const blockedReason =
                terminalError ||
                (terminalPolicy && !terminalPolicy.allowed
                  ? terminalPolicy.reason || "Terminal access restricted"
                  : null);
              if (terminalConnected) {
                return <span className="font-medium text-accent-green">Shell Connected</span>;
              }
              if (blockedReason) {
                return (
                  <span className="font-medium text-red-400" title={blockedReason}>
                    Shell Blocked
                  </span>
                );
              }
              if (!agentConnected) {
                return <span className="font-medium text-amber-400">Disconnected</span>;
              }
              return <span className="font-medium text-amber-400">Shell Connecting</span>;
            })()}
            {terminalPolicy && (
              <span
                title={
                  terminalPolicy.allowed
                    ? `Source: ${terminalPolicy.source || "policy"}`
                    : terminalPolicy.reason || "Terminal access restricted"
                }
                className={`rounded border px-1.5 py-0.5 text-[11px] font-medium ${
                  !terminalPolicy.allowed
                    ? "border-red-500/40 bg-red-500/10 text-red-300"
                    : terminalPolicy.workspace_mode === "rw"
                      ? "border-amber-500/40 bg-amber-500/10 text-amber-300"
                      : "border-emerald-500/40 bg-emerald-500/10 text-emerald-300"
                }`}
              >
                {!terminalPolicy.allowed
                  ? "Blocked"
                  : `${terminalPolicy.sandboxed === false ? "Local" : "Sandbox"} · ${terminalPolicy.workspace_mode.toUpperCase()} · ${
                      terminalPolicy.network_mode === "none"
                        ? "Offline"
                        : terminalPolicy.network_mode === "packages"
                          ? "Packages"
                          : "Proxy"
                    }`}
              </span>
            )}
          </>
        )}
        {isStreaming && mode !== "terminal" && (
          <>
            <span className="text-gray-700">|</span>
            <span className="flex items-center gap-1.5 text-accent-cyan">
              <span className="w-1.5 h-1.5 rounded-full bg-accent-cyan animate-pulse" />
              Streaming
            </span>
          </>
        )}
        {!isStreaming && lastTurnStats && mode !== "terminal" && (
          <>
            <span className="hidden lg:inline text-gray-700">|</span>
            <span
              className="hidden lg:inline-flex items-center gap-2 font-mono text-[12px] text-gray-400"
              title="Last turn generation telemetry"
            >
              {lastTurnStats.tokens_per_second ? (
                <span className="text-emerald-400/90">
                  {lastTurnStats.tokens_per_second.toFixed(1)} tok/s
                </span>
              ) : null}
              {lastTurnStats.completion_tokens ? (
                <span>
                  {lastTurnStats.estimated ? "~" : ""}
                  {lastTurnStats.completion_tokens} tok
                </span>
              ) : null}
              {lastTurnStats.elapsed_ms !== undefined ? (
                <span className="text-gray-500">
                  {lastTurnStats.elapsed_ms < 1000
                    ? `${lastTurnStats.elapsed_ms}ms`
                    : `${(lastTurnStats.elapsed_ms / 1000).toFixed(2)}s`}
                </span>
              ) : null}
            </span>
          </>
        )}
        <div className="ml-auto pl-2">
          <SsoStatusButton />
        </div>
      </div>

      <NightwatchBanner />
      <CrewTimeline />
      <ApprovalCard />

      {view === "chat" && (
        <div className="flex min-h-0 flex-1">
          <div className="flex min-w-0 flex-1 flex-col">
            <ChatMessages />
            <ChatInput />
          </div>
          <ContextRail />
        </div>
      )}

      {view === "split" && (
        <div className="flex min-h-0 flex-1">
          <div className="flex min-w-0 flex-1 flex-col border-r border-dark-600">
            <ChatMessages />
            <ChatInput />
          </div>
          <div className="min-w-0 flex-1">
            <Terminal
              ref={terminalRef}
              onSend={handleSend}
              onTerminalStart={handleTerminalStart}
              onTerminalInput={handleTerminalInput}
              onTerminalResize={handleTerminalResize}
              onTerminalSignal={handleTerminalSignal}
              onTerminalHistory={handleTerminalHistory}
              onCancel={handleCancel}
              streaming={isStreaming}
              prompt={prompt}
              mode="terminal"
              cwd={cwd}
              onSetMode={handleSetMode}
            />
          </div>
          <ContextRail />
        </div>
      )}

      {view === "terminal" && (
        <div className="min-h-0 flex-1">
          <Terminal
            ref={terminalRef}
            onSend={handleSend}
            onTerminalStart={handleTerminalStart}
            onTerminalInput={handleTerminalInput}
            onTerminalResize={handleTerminalResize}
            onTerminalSignal={handleTerminalSignal}
            onTerminalHistory={handleTerminalHistory}
            onCancel={handleCancel}
            streaming={isStreaming}
            prompt={prompt}
            mode={mode}
            cwd={cwd}
            onSetMode={handleSetMode}
          />
        </div>
      )}
    </div>
  );
}
