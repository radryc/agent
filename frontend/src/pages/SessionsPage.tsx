import { useEffect, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { MessageSquare, Plus, RefreshCw, Wrench } from "lucide-react";
import { api } from "../api/client";
import type { Session } from "../types";
import { useChatStore } from "../stores/chatStore";

function formatDateTime(value: string | null | undefined): string {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleString();
}

export default function SessionsPage() {
  const { sessions, createSession } = useChatStore();
  const navigate = useNavigate();
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  const load = async () => {
    setLoading(true);
    setError("");
    try {
      const list = await api.listSessions();
      useChatStore.setState({ sessions: list as Session[] });
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load sessions");
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    void load();
  }, []);

  const sorted = [...sessions].sort((a, b) => (b.updated_at || "").localeCompare(a.updated_at || ""));
  const otto = sessions.filter((session) => (session.active_persona ?? "auto") !== "steve").length;
  const steve = sessions.filter((session) => session.active_persona === "steve").length;

  const newChat = async () => {
    const id = await createSession();
    navigate(`/chat/${id}`);
  };

  return (
    <div className="h-full overflow-y-auto bg-dark-900 p-4 sm:p-6">
      <div className="mx-auto max-w-7xl space-y-4">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <p className="s-eyebrow flex items-center gap-2">
              <MessageSquare size={14} /> Sessions
            </p>
            <h1 className="s-title">Chat &amp; workspace</h1>
            <p className="s-subtitle">
              Persistent Otto and Steve conversations. Each session carries its own persona and workspace tools.
            </p>
          </div>
          <div className="flex items-center gap-2">
            <span className="s-badge">{sessions.length} sessions</span>
            <button type="button" className="s-btn s-btn-secondary" onClick={() => void load()}>
              <RefreshCw size={14} /> Refresh
            </button>
            <button type="button" className="s-btn s-btn-primary" onClick={() => void newChat()}>
              <Plus size={14} /> New chat
            </button>
          </div>
        </div>

        {error && (
          <div className="rounded-lg border border-rose-500/30 bg-rose-500/10 px-3 py-2 text-xs text-rose-300">
            {error}
          </div>
        )}

        <div className="grid gap-3 sm:grid-cols-3">
          <div className="s-card">
            <div className="s-card__body">
              <p className="s-eyebrow">Sessions</p>
              <p className="mt-1 text-2xl font-semibold text-gray-100">{sessions.length}</p>
              <p className="text-xs text-gray-500">persisted in SQLite</p>
            </div>
          </div>
          <div className="s-card">
            <div className="s-card__body">
              <p className="s-eyebrow">Otto / auto</p>
              <p className="mt-1 text-2xl font-semibold text-gray-100">{otto}</p>
              <p className="text-xs text-gray-500">SRE diagnostics</p>
            </div>
          </div>
          <div className="s-card">
            <div className="s-card__body">
              <p className="s-eyebrow">Steve</p>
              <p className="mt-1 text-2xl font-semibold text-gray-100">{steve}</p>
              <p className="text-xs text-gray-500">workspace changes</p>
            </div>
          </div>
        </div>

        <div className="grid gap-4 lg:grid-cols-[1fr_320px]">
          <div className="s-card">
            <div className="s-card__header">
              <h2 className="s-card__title">Sessions</h2>
              <span className="s-badge">{sorted.length}</span>
            </div>
            {loading ? (
              <p className="s-empty">Loading sessions…</p>
            ) : sorted.length === 0 ? (
              <p className="s-empty">No sessions yet. Start a new chat to create one.</p>
            ) : (
              <div className="s-table-wrap">
                <table className="s-table">
                  <thead>
                    <tr>
                      <th>Session</th>
                      <th>Persona</th>
                      <th>Created</th>
                      <th>Updated</th>
                      <th></th>
                    </tr>
                  </thead>
                  <tbody>
                    {sorted.map((session) => (
                      <tr key={session.id}>
                        <td>
                          <strong>{session.title}</strong>
                        </td>
                        <td>
                          <span className="s-badge">{session.active_persona ?? "auto"}</span>
                        </td>
                        <td className="whitespace-nowrap text-xs">{formatDateTime(session.created_at)}</td>
                        <td className="whitespace-nowrap text-xs">{formatDateTime(session.updated_at)}</td>
                        <td>
                          <Link to={`/chat/${session.id}`} className="text-xs text-accent-blue hover:underline">
                            Open
                          </Link>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>

          <div className="s-card">
            <div className="s-card__header">
              <h2 className="s-card__title">Workspace</h2>
              <span className="s-badge">headless</span>
            </div>
            <div className="s-card__body space-y-3 text-sm text-gray-400">
              <p className="flex items-start gap-2">
                <Wrench size={14} className="mt-0.5 shrink-0 text-gray-500" />
                Workspace tools are scoped to the current session and confined to the MonoFS overlay.
              </p>
              <p className="text-xs text-gray-500">
                Open a session to read, diff, commit, or push changes. Infrastructure mutations still require
                <code className="mx-1">confirm=true</code> through the chat gate.
              </p>
              <button type="button" className="s-btn s-btn-secondary w-full" onClick={() => void newChat()}>
                <Plus size={14} /> Start a workspace session
              </button>
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}
