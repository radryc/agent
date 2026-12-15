import { useEffect, useRef } from "react";
import { useChatStore } from "../../stores/chatStore";
import MessageBubble from "./MessageBubble";
import AgentAvatar from "./AgentAvatar";
import { Sparkles, TriangleAlert } from "lucide-react";

export default function ChatMessages() {
  const {
    messages,
    isStreaming,
    streamContent,
    streamStartedAt,
    streamTokenCount,
    streamPersona,
    streamError,
    activePersona,
  } = useChatStore();
  const bottomRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages, streamContent]);

  const isStevePinned = activePersona === "steve";
  const isOttoPinned = activePersona === "otto";
  const emptyAvatar = isStevePinned ? "steve" : isOttoPinned ? "otto" : "assistant";
  const streamingName =
    streamPersona === "steve"
      ? "Software Steve"
      : streamPersona === "otto"
        ? "Outage Otto"
        : "Assistant";
  const starterPrompts = isStevePinned
    ? [
        "List files in the workspace and summarize the architecture",
        "Search the repo for a bug and stage a surgical fix",
        "Write a clean Python or Go utility with unit tests",
        "Create a Doctor dashboard JSON for partition monofs",
      ]
    : isOttoPinned
      ? [
          "Is everything up?",
          "What's the API latency trend?",
          "Check failing pods or alerts",
          "Summarize Nightwatch activity",
        ]
      : [
          "Search the web for the latest Python 3.13 highlights",
          "Set up lead, developer, and reviewer subagents for this session",
          "Summarize https://example.com and extract key links",
          "List files in my working directory",
        ];

  // Empty state
  if (messages.length === 0 && !isStreaming) {
    return (
      <div className="flex-1 flex flex-col items-center justify-center gap-6 p-8">
        <AgentAvatar size="lg" persona={emptyAvatar} />
        <div className="text-center">
          <h2 className="text-xl font-semibold text-gray-200 mb-2">
            {isStevePinned
              ? "Software Steve — Chat & Coding Harness"
              : isOttoPinned
                ? "Outage Otto — SRE Assistant"
                : "Assistant — Everyday AI & Multi-Agent Workspace"}
          </h2>
          <p className="text-sm text-gray-500 max-w-md">
            {isStevePinned
              ? "Chat directly for fast coding & architecture answers, or ask Steve to search, edit, verify, and stage diffs in the MonoFS workspace."
              : isOttoPinned
                ? "Investigate incidents, inspect Doctor telemetry, and review Guardian topology with proposal-first safety."
                : "Search and browse the web, work with local files & memory, or orchestrate custom subagents. Mention @otto for SRE or @steve for MonoFS coding."}
          </p>
        </div>
        <div className="flex flex-wrap gap-2 justify-center max-w-lg">
          {starterPrompts.map((prompt) => (
            <button
              key={prompt}
              onClick={() => useChatStore.getState().sendMessage(prompt)}
              className="flex items-center gap-1.5 rounded-full border border-dark-500 px-3 py-1.5 text-xs text-gray-400 hover:bg-dark-700 hover:text-gray-200 transition-colors"
            >
              <Sparkles size={12} />
              {prompt}
            </button>
          ))}
        </div>
      </div>
    );
  }

  return (
    <div className="flex-1 overflow-y-auto px-4 py-6 space-y-6">
      {messages.map((msg) => (
        <MessageBubble key={msg.id} message={msg} />
      ))}

      {/* Streaming message */}
      {isStreaming && (
        <MessageBubble
          message={{
            id: "streaming",
            session_id: "",
            role: "assistant",
            content: "",
            created_at: "",
          }}
          isStreaming
          streamContent={streamContent}
          streamStartedAt={streamStartedAt}
          streamTokenCount={streamTokenCount}
          persona={streamPersona ?? undefined}
        />
      )}

      {/* Typing indicator when streaming just started */}
      {isStreaming && !streamContent && (
        <div className="flex items-center gap-3 pl-11">
          <div className="flex gap-1 text-gray-500">
            <span className="typing-dot w-1.5 h-1.5 rounded-full bg-gray-500" />
            <span className="typing-dot w-1.5 h-1.5 rounded-full bg-gray-500" />
            <span className="typing-dot w-1.5 h-1.5 rounded-full bg-gray-500" />
          </div>
          {streamPersona && (
            <span className="text-xs text-gray-500">{streamingName} is on it…</span>
          )}
        </div>
      )}

      {streamError && (
        <div
          role="alert"
          className="ml-11 flex items-start gap-2 rounded-xl border border-red-500/30 bg-red-500/10 px-4 py-3 text-sm text-red-200"
        >
          <TriangleAlert size={16} className="mt-0.5 shrink-0 text-red-400" />
          <div className="min-w-0">
            <div className="font-medium text-red-300">The agent could not finish this response</div>
            <div className="mt-1 whitespace-pre-wrap break-words text-xs text-red-200/80">
              {streamError}
            </div>
          </div>
        </div>
      )}

      <div ref={bottomRef} />
    </div>
  );
}
