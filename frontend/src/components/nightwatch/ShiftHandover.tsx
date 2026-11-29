import { useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import { ArrowRight, MessageSquare, Moon, ShieldAlert } from "lucide-react";
import { api } from "../../api/client";
import type { NightwatchBrief, NightwatchOverview } from "../../types/nightwatch";

const LAST_SEEN_KEY = "nightwatch.last_seen";

export default function ShiftHandover() {
  const navigate = useNavigate();
  const [brief, setBrief] = useState<NightwatchBrief | null>(null);
  const [overview, setOverview] = useState<NightwatchOverview | null>(null);
  const [chatBusy, setChatBusy] = useState(false);

  useEffect(() => {
    let cancelled = false;
    const since = localStorage.getItem(LAST_SEEN_KEY) || undefined;
    Promise.all([api.nightwatchBrief(since), api.nightwatchOverview()])
      .then(([data, nextOverview]) => {
        if (cancelled) return;
        setBrief(data);
        setOverview(nextOverview);
        if (data.available) {
          localStorage.setItem(LAST_SEEN_KEY, new Date().toISOString());
        }
      })
      .catch(() => {
        if (!cancelled) {
          setBrief(null);
          setOverview(null);
        }
      });
    return () => {
      cancelled = true;
    };
  }, []);

  if (!brief || !brief.available) return null;

  const { counts } = brief;
  const topIncident = brief.incidents?.[0];

  const openInChat = async () => {
    if (!topIncident) return;
    setChatBusy(true);
    try {
      const res = await api.createIncidentChat(topIncident.id);
      navigate(`/chat/${res.session_id}`, { state: { autoPrompt: res.prompt } });
    } catch {
      navigate("/nightwatch");
    } finally {
      setChatBusy(false);
    }
  };

  if (counts.incidents === 0 && counts.escalated === 0) {
    return (
      <button
        type="button"
        onClick={() => navigate("/nightwatch")}
        className="s-card w-full max-w-xl text-left transition-colors hover:border-dark-500"
      >
        <div className="flex items-center gap-3 px-4 py-3">
          <span className="s-status s-status-healthy" aria-hidden="true" />
          <Moon size={16} className="text-gray-400" />
          <span className="text-sm text-gray-300">
            Nightwatch watched {overview?.assignments ?? brief.partitions.length} partition
            {(overview?.assignments ?? brief.partitions.length) === 1 ? "" : "s"} in shadow
            mode. No new incidents.
          </span>
          <ArrowRight size={14} className="ml-auto text-gray-500" />
        </div>
      </button>
    );
  }

  return (
    <div className="s-card w-full max-w-xl text-left">
      <div className="s-card__header">
        <div>
          <p className="s-eyebrow">Shift handover</p>
          <h2 className="s-card__title">While you were away</h2>
        </div>
        <span className="s-badge">shadow</span>
      </div>
      <div className="s-card__body space-y-3">
        <div className="flex flex-wrap gap-2 text-xs">
          <span className="s-badge">resolved {counts.resolved}</span>
          <span className="s-badge">handed off {counts.handed_off}</span>
          <span className="s-badge">escalated {counts.escalated}</span>
          <span className="s-badge">recommendations {counts.recommendations}</span>
        </div>

        {topIncident?.root_cause_service && (
          <div className="rounded-lg border border-dark-600 bg-dark-800/60 px-3 py-2 text-xs">
            <p className="text-[10px] uppercase tracking-wide text-gray-500">Top finding</p>
            <p className="mt-0.5 font-mono text-gray-200">
              {topIncident.root_cause_partition ? `${topIncident.root_cause_partition}/` : ""}
              {topIncident.root_cause_service}
              {typeof topIncident.confidence === "number"
                ? ` (${Math.round(topIncident.confidence * 100)}%)`
                : ""}
            </p>
            {topIncident.summary && (
              <p className="mt-1 line-clamp-2 text-gray-400">{topIncident.summary}</p>
            )}
          </div>
        )}

        <div className="space-y-1.5">
          {brief.notable_events.slice(0, 4).map((event) => (
            <div key={event.id} className="flex items-start gap-2 text-xs text-gray-400">
              <ShieldAlert size={12} className="mt-0.5 shrink-0 text-amber-400" />
              <span className="min-w-0 flex-1 truncate">{event.summary}</span>
              <span className="shrink-0 text-gray-600">
                {event.incident_partition || ""}
              </span>
            </div>
          ))}
        </div>

        <div className="flex flex-wrap items-center gap-2 pt-1">
          <button
            type="button"
            className="s-btn s-btn-primary"
            onClick={() => navigate("/nightwatch")}
          >
            Open Nightwatch
            <ArrowRight size={14} />
          </button>
          {topIncident && (
            <button
              type="button"
              className="s-btn s-btn-secondary"
              disabled={chatBusy}
              onClick={() => void openInChat()}
            >
              <MessageSquare size={14} />
              {chatBusy ? "Opening…" : "Investigate with Otto"}
            </button>
          )}
          <span className="text-xs text-gray-500">
            Shadow mode only — no actions were executed.
          </span>
        </div>
      </div>
    </div>
  );
}
