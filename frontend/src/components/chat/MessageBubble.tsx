import { Copy, Check, Zap, Clock } from "lucide-react";
import { useEffect, useState } from "react";
import ReactMarkdown, { type Components } from "react-markdown";
import remarkGfm from "remark-gfm";
import AgentAvatar, { type AvatarPersona } from "./AgentAvatar";
import CodeBlock from "./CodeBlock";
import VerdictCard, { type Verdict } from "./VerdictCard";
import type { Message, TurnStats } from "../../types";

interface MessageBubbleProps {
  message: Message;
  isStreaming?: boolean;
  streamContent?: string;
  streamStartedAt?: number | null;
  streamTokenCount?: number;
  /** Override the persona that authored this message. */
  persona?: AvatarPersona;
}

function formatDurationMs(ms?: number): string {
  if (ms === undefined || ms === null || Number.isNaN(ms)) return "";
  if (ms < 1000) return `${Math.round(ms)}ms`;
  return `${(ms / 1000).toFixed(2)}s`;
}

function buildStatsTooltip(stats: TurnStats): string {
  const parts: string[] = [];
  if (stats.prompt_tokens !== undefined) {
    parts.push(`Prompt: ${stats.prompt_tokens.toLocaleString()} tok`);
  }
  if (stats.completion_tokens !== undefined) {
    parts.push(
      `Predicted: ${stats.completion_tokens.toLocaleString()} tok${stats.estimated ? " (est.)" : ""}`
    );
  }
  if (stats.total_tokens !== undefined) {
    parts.push(`Total: ${stats.total_tokens.toLocaleString()} tok`);
  }
  if (stats.prompt_per_second !== undefined) {
    parts.push(`Prompt speed: ${stats.prompt_per_second.toFixed(1)} tok/s`);
  }
  if (stats.llm_ms !== undefined && stats.elapsed_ms !== undefined) {
    parts.push(`LLM: ${formatDurationMs(stats.llm_ms)} / Wall: ${formatDurationMs(stats.elapsed_ms)}`);
  }
  if (stats.model) {
    parts.push(`Model: ${stats.model}`);
  }
  return parts.join(" · ");
}

const PERSONA_NAMES: Record<AvatarPersona, string> = {
  assistant: "Assistant",
  otto: "Outage Otto",
  steve: "Software Steve",
};

const PERSONA_BADGES: Record<AvatarPersona, string> = {
  assistant: "border-emerald-500/40 bg-emerald-500/15 text-emerald-300",
  otto: "border-blue-500/40 bg-blue-500/15 text-blue-300",
  steve: "border-purple-500/40 bg-purple-500/15 text-purple-300",
};

const VIDEO_RE = /\.(mp4|webm|mov|mkv|avi|m4v)(\?|$)/i;
const STEVE_SECTION_MARKERS = ["\n\n---\n\n## Software Steve\n", "\n---\n\n## Software Steve\n", "## Software Steve\n"];

function extractSteveSection(text: string): { before: string; steveMarkdown: string } | null {
  for (const marker of STEVE_SECTION_MARKERS) {
    const idx = text.indexOf(marker);
    if (idx >= 0) {
      const headingOffset = marker.indexOf("## Software Steve");
      return {
        before: text.slice(0, idx).trim(),
        steveMarkdown: text.slice(idx + headingOffset).trim(),
      };
    }
  }
  return null;
}
const AUDIO_RE = /\.(mp3|wav|flac|ogg|m4a|aac)(\?|$)/i;

/**
 * Older triage messages stored the raw verdict JSON followed by markdown.
 * Split it so the JSON becomes a structured card instead of a wall of text.
 * Balances braces while ignoring braces inside JSON strings.
 */
function splitLeadingVerdict(
  text: string,
): { verdict: Verdict; rest: string } | null {
  const start = text.search(/\S/);
  if (start < 0 || text[start] !== "{") return null;

  let depth = 0;
  let inString = false;
  let escaped = false;
  let end = -1;
  for (let i = start; i < text.length; i += 1) {
    const char = text[i];
    if (inString) {
      if (escaped) {
        escaped = false;
      } else if (char === "\\") {
        escaped = true;
      } else if (char === '"') {
        inString = false;
      }
      continue;
    }
    if (char === '"') {
      inString = true;
    } else if (char === "{") {
      depth += 1;
    } else if (char === "}") {
      depth -= 1;
      if (depth === 0) {
        end = i;
        break;
      }
    }
  }
  if (end < 0) return null;

  try {
    const parsed = JSON.parse(text.slice(start, end + 1)) as Verdict;
    if (
      !parsed ||
      typeof parsed.summary !== "string" ||
      (!parsed.root_cause_partition &&
        !parsed.rationale &&
        !parsed.recommended_action)
    ) {
      return null;
    }
    return { verdict: parsed, rest: text.slice(end + 1).trim() };
  } catch {
    return null;
  }
}

const markdownComponents: Components = {
  a: ({ href, children }) => {
    const url = href ?? "";
    if (VIDEO_RE.test(url)) {
      return (
        <video
          src={url}
          controls
          className="my-2 max-w-full rounded-lg border border-dark-600"
        />
      );
    }
    if (AUDIO_RE.test(url)) {
      return <audio src={url} controls className="my-2 w-full" />;
    }
    return (
      <a
        href={url}
        target="_blank"
        rel="noreferrer"
        className="text-accent-blue underline break-all hover:text-blue-300"
      >
        {children}
      </a>
    );
  },
  pre: ({ children }) => <CodeBlock>{children}</CodeBlock>,
  img: ({ src, alt }) => (
    <img
      src={typeof src === "string" ? src : ""}
      alt={alt || "generated image"}
      className="my-2 max-w-full cursor-pointer rounded-lg border border-dark-600 transition-opacity hover:opacity-90"
      onClick={() => {
        if (typeof src === "string") window.open(src, "_blank");
      }}
    />
  ),
};

export default function MessageBubble({
  message,
  isStreaming = false,
  streamContent,
  streamStartedAt = null,
  streamTokenCount = 0,
  persona,
}: MessageBubbleProps) {
  const [copied, setCopied] = useState(false);
  const [nowPerf, setNowPerf] = useState<number>(() => performance.now());

  useEffect(() => {
    if (!isStreaming) return;
    setNowPerf(performance.now());
    const id = window.setInterval(() => setNowPerf(performance.now()), 150);
    return () => window.clearInterval(id);
  }, [isStreaming]);

  const isUser = message.role === "user";
  const content = isStreaming ? streamContent || "" : message.content;
  const activePersona: AvatarPersona = persona ?? message.persona ?? "otto";
  const stats = !isUser && !isStreaming ? message.metadata?.stats : undefined;
  const liveElapsedMs =
    isStreaming && streamStartedAt !== null ? Math.max(1, nowPerf - streamStartedAt) : 0;
  const liveTps =
    liveElapsedMs > 150 && streamTokenCount > 0
      ? (streamTokenCount / (liveElapsedMs / 1000)).toFixed(1)
      : null;
  const verdictSplit =
    !isUser && !isStreaming ? splitLeadingVerdict(content) : null;
  const structuredVerdict =
    !isUser && !isStreaming
      ? message.metadata?.verdict ?? verdictSplit?.verdict ?? null
      : null;
  const steveSplit =
    !isUser && !isStreaming && structuredVerdict
      ? extractSteveSection(verdictSplit ? verdictSplit.rest : content)
      : null;
  const narrativeMarkdown = verdictSplit
    ? steveSplit
      ? steveSplit.before
      : verdictSplit.rest
    : structuredVerdict
      ? structuredVerdict.otto_response || ""
      : content;
  const steveProposalMarkdown = steveSplit?.steveMarkdown || null;

  const handleCopy = async () => {
    await navigator.clipboard.writeText(content);
    setCopied(true);
    setTimeout(() => setCopied(false), 2000);
  };

  if (isUser) {
    return (
      <div className="flex animate-fade-in flex-row-reverse items-start gap-3">
        <div className="hidden h-8 w-8 shrink-0 items-center justify-center rounded-full border border-blue-400/40 bg-blue-500/20 text-[12px] font-semibold text-blue-200 sm:flex">
          You
        </div>
        <div className="group relative max-w-[85%] rounded-2xl rounded-tr-sm border border-blue-400/40 bg-blue-600/25 px-4 py-3 text-gray-50 shadow-[0_8px_30px_rgba(37,99,235,0.12)] sm:max-w-[75%]">
          <div className="mb-1 text-[12px] font-semibold uppercase tracking-[0.14em] text-blue-300">
            You
          </div>
          <div className="whitespace-pre-wrap break-words text-sm leading-relaxed">
            {content}
          </div>
          {content && (
            <button
              onClick={handleCopy}
              className="absolute -bottom-2 right-2 rounded-md bg-dark-600 p-1 opacity-0 transition-opacity hover:bg-dark-500 group-hover:opacity-100"
              title="Copy"
            >
              {copied ? (
                <Check size={12} className="text-green-400" />
              ) : (
                <Copy size={12} />
              )}
            </button>
          )}
        </div>
      </div>
    );
  }

  return (
    <div className="flex animate-fade-in flex-row items-start gap-3">
      <div className="mt-1 shrink-0">
        <AgentAvatar size="sm" isTyping={isStreaming} persona={activePersona} />
      </div>

      <div className="group relative max-w-[88%] overflow-hidden rounded-2xl rounded-tl-sm border border-dark-500 bg-dark-800/95 shadow-[0_8px_30px_rgba(0,0,0,0.25)] sm:max-w-[80%]">
        <div className="flex items-center gap-2 border-b border-dark-600/80 bg-dark-700/60 px-4 py-2">
          <span className="text-xs font-semibold text-gray-200">
            {PERSONA_NAMES[activePersona]}
          </span>
          <span
            className={`rounded-full border px-1.5 py-0.5 text-[12px] font-semibold uppercase tracking-[0.12em] ${PERSONA_BADGES[activePersona]}`}
          >
            Agent
          </span>
          {!isStreaming && message.metadata?.steve?.harness_version && (
            <span className="rounded bg-purple-500/10 px-1.5 py-0.5 font-mono text-[12px] text-purple-300/90">
              {message.metadata.steve.harness_version}
            </span>
          )}
          {isStreaming && (
            <span className="ml-auto flex items-center gap-2 font-mono text-[12px] text-accent-cyan">
              {streamTokenCount > 0 && (
                <span className="text-gray-400">
                  ~{streamTokenCount} tok{liveTps ? ` · ${liveTps} tok/s` : ""}
                </span>
              )}
              {liveElapsedMs > 0 && (
                <span className="text-gray-500">{(liveElapsedMs / 1000).toFixed(1)}s</span>
              )}
              <span className="flex items-center gap-1.5">
                <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-accent-cyan" />
                Streaming
              </span>
            </span>
          )}
        </div>

        <div className="px-4 py-3">
          {structuredVerdict ? (
            <div className="space-y-3">
              <VerdictCard verdict={structuredVerdict} />
              {narrativeMarkdown &&
                narrativeMarkdown.trim() !== (structuredVerdict.summary || "").trim() && (
                <details className="rounded-lg border border-dark-600/70 bg-dark-900/40 px-3 py-2">
                  <summary className="cursor-pointer text-[12px] font-medium text-gray-400 hover:text-gray-200">
                    Detailed SRE notes
                  </summary>
                  <div className="md-content mt-2 text-sm leading-relaxed text-gray-200">
                    <ReactMarkdown
                      remarkPlugins={[remarkGfm]}
                      components={markdownComponents}
                    >
                      {narrativeMarkdown}
                    </ReactMarkdown>
                  </div>
                </details>
              )}
              {steveProposalMarkdown && (
                <div className="rounded-xl border border-purple-500/35 bg-purple-950/20 px-4 py-3">
                  <div className="mb-2 flex items-center gap-2">
                    <span className="rounded-full border border-purple-500/40 bg-purple-500/15 px-2 py-0.5 text-[12px] font-semibold uppercase tracking-[0.12em] text-purple-300">
                      Software Steve Proposal
                    </span>
                    {message.metadata?.steve?.harness_version && (
                      <span className="font-mono text-[12px] text-gray-500">
                        harness: {message.metadata.steve.harness_version}
                      </span>
                    )}
                  </div>
                  <div className="md-content text-sm leading-relaxed text-gray-200">
                    <ReactMarkdown
                      remarkPlugins={[remarkGfm]}
                      components={markdownComponents}
                    >
                      {steveProposalMarkdown}
                    </ReactMarkdown>
                  </div>
                </div>
              )}
            </div>
          ) : (
            <div className="md-content text-sm leading-relaxed text-gray-200">
              <ReactMarkdown
                remarkPlugins={[remarkGfm]}
                components={markdownComponents}
              >
                {content}
              </ReactMarkdown>
              {isStreaming && (
                <span className="ml-0.5 inline-block h-4 w-2 animate-blink bg-accent-cyan align-middle" />
              )}
            </div>
          )}
        </div>

        {!isStreaming && content && (
          <button
            onClick={handleCopy}
            className="absolute right-2 top-2 rounded-md bg-dark-600/80 p-1.5 opacity-0 transition-opacity hover:bg-dark-500 group-hover:opacity-100"
            title="Copy"
          >
            {copied ? (
              <Check size={12} className="text-green-400" />
            ) : (
              <Copy size={12} />
            )}
          </button>
        )}

        {!isStreaming && (stats || message.created_at) && (
          <div
            className="flex flex-wrap items-center gap-x-3 gap-y-1 border-t border-dark-600/60 bg-dark-900/35 px-4 py-1.5 font-mono text-[12px] text-gray-500"
            title={stats ? buildStatsTooltip(stats) : undefined}
          >
            {stats && (
              <>
                {stats.tokens_per_second !== undefined && stats.tokens_per_second > 0 && (
                  <span className="inline-flex items-center gap-1 text-emerald-400/90">
                    <Zap size={10} />
                    {stats.tokens_per_second.toFixed(1)} tok/s
                  </span>
                )}
                {stats.completion_tokens !== undefined && stats.completion_tokens > 0 && (
                  <span className="text-gray-400">
                    {stats.estimated ? "~" : ""}
                    {stats.completion_tokens.toLocaleString()} tokens
                    {stats.prompt_tokens
                      ? ` (${stats.prompt_tokens.toLocaleString()} prompt)`
                      : ""}
                  </span>
                )}
                {stats.elapsed_ms !== undefined && (
                  <span className="inline-flex items-center gap-1 text-gray-400">
                    <Clock size={10} />
                    {formatDurationMs(stats.elapsed_ms)}
                  </span>
                )}
                {(stats.rounds && stats.rounds > 1) || (stats.tool_calls && stats.tool_calls > 0) ? (
                  <span className="text-gray-500">
                    {stats.rounds ? `${stats.rounds}r` : ""}
                    {stats.rounds && stats.tool_calls ? " · " : ""}
                    {stats.tool_calls ? `${stats.tool_calls} tool${stats.tool_calls === 1 ? "" : "s"}` : ""}
                  </span>
                ) : null}
                {stats.model && (
                  <span className="truncate max-w-[160px] text-gray-600">
                    {stats.model}
                  </span>
                )}
              </>
            )}
            {message.created_at && (
              <span className="ml-auto text-gray-600">
                {new Date(message.created_at).toLocaleTimeString()}
              </span>
            )}
          </div>
        )}
      </div>
    </div>
  );
}
