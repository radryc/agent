import { useCallback, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { AlertTriangle, ArrowUpRight, RefreshCw } from "lucide-react";
import { api } from "../api/client";
import type { NightwatchIncident } from "../types/nightwatch";

function formatDateTime(value: string | null | undefined): string {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleString();
}

function severityClass(severity: string): string {
  switch (severity) {
    case "critical":
      return "s-status s-status-critical";
    case "warning":
      return "s-status s-status-warning";
    default:
      return "s-status s-status-unknown";
  }
}

function statusClass(status: string): string {
  switch (status) {
    case "resolved":
      return "s-status s-status-healthy";
    case "investigating":
      return "s-status s-status-warning";
    case "open":
      return "s-status s-status-pending";
    default:
      return "s-status s-status-unknown";
  }
}

export default function IncidentsPage() {
  const [incidents, setIncidents] = useState<NightwatchIncident[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  const load = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      const result = await api.nightwatchIncidents({ limit: 100 });
      if (result.available === false) {
        setIncidents([]);
        setError(
          result.last_error ||
            "Nightwatch is not configured or unavailable. Set NIGHTWATCH_URL and deploy the nightwatch partition."
        );
        return;
      }
      setIncidents(result.incidents || []);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load incidents");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const open = incidents.filter((incident) => incident.status !== "resolved");
  const investigating = incidents.filter((incident) => incident.status === "investigating");
  const resolved = incidents.filter((incident) => incident.status === "resolved");

  return (
    <div className="h-full overflow-y-auto bg-dark-900 p-4 sm:p-6">
      <div className="mx-auto max-w-7xl space-y-4">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <p className="s-eyebrow flex items-center gap-2">
              <AlertTriangle size={14} /> Incidents
            </p>
            <h1 className="s-title">Incident queue</h1>
            <p className="s-subtitle">
              Sentinel alerts, Nightwatch findings, and resolved incidents in one queue.
            </p>
          </div>
          <div className="flex items-center gap-2">
            <span className="s-badge">{incidents.length} total</span>
            <button type="button" className="s-btn s-btn-secondary" onClick={() => void load()}>
              <RefreshCw size={14} /> Refresh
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
              <p className="s-eyebrow">Open</p>
              <p className="mt-1 text-2xl font-semibold text-gray-100">{open.length}</p>
              <p className="text-xs text-gray-500">not resolved</p>
            </div>
          </div>
          <div className="s-card">
            <div className="s-card__body">
              <p className="s-eyebrow">Investigating</p>
              <p className="mt-1 text-2xl font-semibold text-gray-100">{investigating.length}</p>
              <p className="text-xs text-gray-500">Nightwatch findings</p>
            </div>
          </div>
          <div className="s-card">
            <div className="s-card__body">
              <p className="s-eyebrow">Resolved</p>
              <p className="mt-1 text-2xl font-semibold text-gray-100">{resolved.length}</p>
              <p className="text-xs text-gray-500">in this view</p>
            </div>
          </div>
        </div>

        <div className="s-card">
          <div className="s-card__header flex flex-wrap items-center justify-between gap-2">
            <h2 className="s-card__title">Incidents</h2>
            <Link to="/nightwatch" className="s-btn s-btn-secondary">
              Open Nightwatch <ArrowUpRight size={14} />
            </Link>
          </div>
          {loading ? (
            <p className="s-empty">Loading incidents…</p>
          ) : incidents.length === 0 ? (
            <p className="s-empty">No incidents yet. Nightwatch will surface them when alerts fire.</p>
          ) : (
            <div className="s-table-wrap">
              <table className="s-table">
                <thead>
                  <tr>
                    <th>Incident</th>
                    <th>Partition</th>
                    <th>Severity</th>
                    <th>Status</th>
                    <th>Alerts</th>
                    <th>Opened</th>
                    <th></th>
                  </tr>
                </thead>
                <tbody>
                  {incidents.map((incident) => (
                    <tr key={incident.id}>
                      <td>
                        <div className="min-w-0">
                          <strong>{incident.title}</strong>
                          <div className="text-xs text-gray-500">
                            {incident.root_cause_service || incident.correlation_key}
                          </div>
                        </div>
                      </td>
                      <td>{incident.partition}</td>
                      <td>
                        <span className={severityClass(incident.severity)}>{incident.severity}</span>
                      </td>
                      <td>
                        <span className={statusClass(incident.status)}>{incident.status}</span>
                      </td>
                      <td>{incident.alert_count ?? 0}</td>
                      <td className="whitespace-nowrap text-xs">{formatDateTime(incident.started_at)}</td>
                      <td>
                        <Link to="/nightwatch" className="text-xs text-accent-blue hover:underline">
                          Inspect
                        </Link>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
