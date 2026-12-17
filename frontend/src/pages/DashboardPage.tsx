import { useEffect, useState, useCallback, useRef } from "react";
import { Link } from "react-router-dom";
import {
  BarChart,
  Bar,
  XAxis,
  YAxis,
  Tooltip,
  ResponsiveContainer,
  PieChart,
  Pie,
  Cell,
  Legend,
} from "recharts";
import {
  Server,
  Boxes,
  Activity,
  CheckCircle,
  AlertTriangle,
  XCircle,
  RefreshCw,
  GitBranch,
  Sparkles,
  ShieldCheck,
  Wrench,
  BrainCircuit,
  Moon,
  Cpu,
  Workflow,
} from "lucide-react";
import { api } from "../api/client";
import { statusLabel, statusToken } from "../lib/status";

type OverviewSummary = {
  partitions: number;
  intents: number;
  assets: number;
  healthyAssets: number;
  attentionAssets: number;
  failingAssets: number;
  healthyIntents: number;
  driftedIntents: number;
  failedIntents: number;
  servicesHealthy: number;
  servicesAttention: number;
};

type PartitionSummary = {
  name: string;
  status: string;
  displayStatus: string;
  health: string;
  intentCount: number;
  assetCount: number;
  healthyAssets: number;
  attentionAssets: number;
  failingAssets: number;
  healthyIntents: number;
  driftedIntents: number;
  failedIntents: number;
  lastReconciledAt: string;
};

type Overview = {
  generatedAt: string;
  summary: OverviewSummary;
  partitions: PartitionSummary[];
};

type AgentStatus = Awaited<ReturnType<typeof api.agentStatus>>;
type NightwatchStatus = Awaited<ReturnType<typeof api.nightwatchOverview>>;

function healthColor(health: string): string {
  return `var(${statusToken(health)})`;
}

function StatusBadge({ health }: { health: string }) {
  const color = healthColor(health);
  return (
    <span
      className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-xs font-medium"
      style={{
        backgroundColor: `color-mix(in srgb, ${color} 14%, transparent)`,
        color,
      }}
    >
      <span
        className="w-1.5 h-1.5 rounded-full"
        style={{ backgroundColor: color }}
      />
      {statusLabel(health)}
    </span>
  );
}

function StatCard({
  icon: Icon,
  label,
  value,
  sub,
  color = "text-accent-blue",
}: {
  icon: React.ElementType;
  label: string;
  value: number | string;
  sub?: string;
  color?: string;
}) {
  return (
    <div className="bg-dark-800 border border-dark-600 rounded-xl p-5 flex flex-col gap-3">
      <div className="flex items-center gap-2">
        <Icon size={16} className={color} />
        <span className="text-xs text-gray-500 uppercase tracking-wide font-medium">
          {label}
        </span>
      </div>
      <p className="text-3xl font-bold text-gray-100">{value}</p>
      {sub && <p className="text-xs text-gray-500">{sub}</p>}
    </div>
  );
}

const PIE_COLORS = [
  "var(--strata-healthy)",
  "var(--strata-warning)",
  "var(--strata-critical)",
];

export default function DashboardPage() {
  const [overview, setOverview] = useState<Overview | null>(null);
  const [agentStatus, setAgentStatus] = useState<AgentStatus | null>(null);
  const [nightwatch, setNightwatch] = useState<NightwatchStatus | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [refreshedAt, setRefreshedAt] = useState<Date>(new Date());
  const pieWrapRef = useRef<HTMLDivElement>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    const [overviewResult, agentResult, nightwatchResult] = await Promise.allSettled([
      api.guardianOverview(),
      api.agentStatus(),
      api.nightwatchOverview(),
    ]);
    if (overviewResult.status === "fulfilled") {
      setOverview(overviewResult.value);
    } else {
      const reason = overviewResult.reason;
      setError(reason instanceof Error ? reason.message : "Failed to load overview");
    }
    if (agentResult.status === "fulfilled") setAgentStatus(agentResult.value);
    if (nightwatchResult.status === "fulfilled") setNightwatch(nightwatchResult.value);
    setRefreshedAt(new Date());
    setLoading(false);
  }, []);

  useEffect(() => {
    load();
    const interval = setInterval(load, 30_000);
    return () => clearInterval(interval);
  }, [load]);

  const s = overview?.summary;

  const healthPct =
    s && s.assets > 0
      ? Math.round((s.healthyAssets / s.assets) * 100)
      : null;

  const pieData = s
    ? [
        { name: "Healthy", value: s.healthyAssets },
        { name: "Attention", value: s.attentionAssets },
        { name: "Failing", value: s.failingAssets },
      ].filter((d) => d.value > 0)
    : [];

  useEffect(() => {
    const root = pieWrapRef.current;
    if (!root) return;
    const mark = () => {
      root.querySelectorAll('[role="img"]').forEach((el) => {
        el.setAttribute("role", "presentation");
        el.removeAttribute("tabindex");
      });
    };
    mark();
    const observer = new MutationObserver(mark);
    observer.observe(root, { childList: true, subtree: true, attributes: true, attributeFilter: ["role"] });
    return () => observer.disconnect();
  }, [pieData]);

  const barData =
    overview?.partitions.map((p) => ({
      name: p.name.length > 14 ? p.name.slice(0, 12) + "…" : p.name,
      fullName: p.name,
      Healthy: p.healthyAssets,
      Attention: p.attentionAssets,
      Failing: p.failingAssets,
      total: p.healthyAssets + p.attentionAssets + p.failingAssets,
    })) ?? [];

  return (
    <div className="h-full flex flex-col overflow-hidden bg-dark-900">
      <header className="shrink-0 border-b border-dark-600 bg-[radial-gradient(circle_at_15%_20%,rgba(6,182,212,0.12),transparent_40%),radial-gradient(circle_at_85%_15%,rgba(59,130,246,0.16),transparent_35%)]">
        <div className="px-6 py-4 flex items-center justify-between gap-4">
          <div>
            <p className="text-[12px] uppercase tracking-[0.22em] text-accent-cyan/80 font-semibold">
              AI Agent Dashboard
            </p>
            <h1 className="text-2xl font-bold text-gray-100 mt-1">Mission Control</h1>
            <p className="text-xs text-gray-500 mt-1">
              {refreshedAt && !loading
                ? `Live telemetry synced at ${refreshedAt.toLocaleTimeString()}`
                : "Synchronizing telemetry..."}
            </p>
          </div>

          <div className="flex items-center gap-2">
            <Link
              to="/chat"
              className="px-3 py-1.5 rounded-lg border border-dark-500 bg-dark-700 hover:bg-dark-600 text-sm text-gray-200 transition-colors"
            >
              Open Chat
            </Link>
            <button
              onClick={load}
              disabled={loading}
              className="flex items-center gap-2 px-3 py-1.5 rounded-lg bg-accent-blue/85 hover:bg-accent-blue border border-blue-300/20 text-sm text-white transition-colors disabled:opacity-50"
            >
              <RefreshCw size={14} className={loading ? "animate-spin" : ""} />
              Refresh
            </button>
          </div>
        </div>
      </header>

      <div className="flex-1 overflow-y-auto p-6 space-y-6">
        {error && (
          <div className="rounded-lg bg-red-500/10 border border-red-500/30 px-4 py-3 text-sm text-red-400">
            {error} — Guardian may be unreachable.
          </div>
        )}

        <div className="grid grid-cols-1 xl:grid-cols-3 gap-4">
          <div className="xl:col-span-2 glass rounded-xl p-5 border border-cyan-500/20">
            <div className="flex items-center justify-between mb-4">
              <h2 className="text-sm font-semibold text-gray-200 flex items-center gap-2">
                <BrainCircuit size={14} className="text-accent-cyan" />
                Agent Runtime Snapshot
              </h2>
              <StatusBadge health={healthPct !== null && healthPct >= 80 ? "healthy" : "attention"} />
            </div>

            <div className="grid grid-cols-2 lg:grid-cols-4 gap-4">
              <StatCard
                icon={Server}
                label="Partitions"
                value={s?.partitions ?? "—"}
                color="text-accent-blue"
              />
              <StatCard
                icon={Boxes}
                label="Total Assets"
                value={s?.assets ?? "—"}
                sub={healthPct !== null ? `${healthPct}% healthy` : undefined}
                color="text-accent-purple"
              />
              <StatCard
                icon={GitBranch}
                label="Intents"
                value={s?.intents ?? "—"}
                sub={
                  s
                    ? `${s.healthyIntents} ok · ${s.driftedIntents} drifted · ${s.failedIntents} failed`
                    : undefined
                }
                color="text-accent-cyan"
              />
              <StatCard
                icon={Activity}
                label="Services"
                value={s ? `${s.servicesHealthy + s.servicesAttention}` : "—"}
                sub={
                  s
                    ? `${s.servicesHealthy} healthy · ${s.servicesAttention} degraded`
                    : undefined
                }
                color="text-green-500"
              />
            </div>

            <div className="grid grid-cols-1 md:grid-cols-3 gap-3 mt-4">
              <div className="rounded-lg border border-dark-500 bg-dark-800/70 px-3 py-2 text-xs text-gray-300 flex items-center gap-2">
                <ShieldCheck size={13} className="text-green-400" />
                Guardrail status: Active
              </div>
              <div className="rounded-lg border border-dark-500 bg-dark-800/70 px-3 py-2 text-xs text-gray-300 flex items-center gap-2">
                <Wrench size={13} className="text-accent-purple" />
                Specialist flow: {agentStatus?.agent_flow_enabled ? "4 agents" : "legacy loop"}
              </div>
              <div className="rounded-lg border border-dark-500 bg-dark-800/70 px-3 py-2 text-xs text-gray-300 flex items-center gap-2">
                <Sparkles size={13} className="text-accent-cyan" />
                Streaming mode: enabled
              </div>
            </div>
          </div>

          <section className="glass rounded-xl p-5 border border-violet-500/20 flex flex-col">
            <h2 className="text-sm font-semibold text-gray-200 flex items-center gap-2 mb-3">
              <Workflow size={14} className="text-violet-300" />
              CrewAI Pipeline &amp; Nightwatch
            </h2>
            <div className="space-y-2 text-xs">
              <div className="flex items-center justify-between rounded border border-dark-500 bg-dark-800/70 px-3 py-2">
                <span className="flex items-center gap-2 text-gray-300">
                  <Cpu size={13} className="text-accent-cyan" />
                  Specialist flow
                </span>
                <span className={agentStatus?.agent_flow_enabled ? "text-emerald-400" : "text-gray-500"}>
                  {agentStatus?.agent_flow_enabled ? "enabled" : "legacy loop"}
                </span>
              </div>
              <div className="flex items-center justify-between rounded border border-dark-500 bg-dark-800/70 px-3 py-2">
                <span className="flex items-center gap-2 text-gray-300">
                  <Moon size={13} className="text-violet-300" />
                  Nightwatch
                </span>
                <span className={nightwatch?.enabled ? "text-emerald-400" : "text-gray-500"}>
                  {nightwatch?.mode || "shadow"} · {nightwatch?.open_incidents ?? 0} open
                </span>
              </div>
              <div className="flex items-center justify-between rounded border border-dark-500 bg-dark-800/70 px-3 py-2">
                <span className="flex items-center gap-2 text-gray-300">
                  <GitBranch size={13} className="text-accent-blue" />
                  Watched partitions
                </span>
                <span className="text-gray-300">
                  {nightwatch?.assignments ?? s?.partitions ?? "—"}
                </span>
              </div>
              <div className="flex items-center justify-between rounded border border-dark-500 bg-dark-800/70 px-3 py-2">
                <span className="flex items-center gap-2 text-gray-300">
                  <Boxes size={13} className="text-accent-purple" />
                  MonoFS workspace
                </span>
                <span className={agentStatus?.workspace.mounted ? "text-emerald-400" : "text-amber-400"}>
                  {agentStatus?.workspace.mounted ? "mounted" : "not mounted"}
                </span>
              </div>
            </div>
            <div className="mt-3 flex flex-wrap gap-1.5">
              {agentStatus?.personas.map((persona) => (
                <span
                  key={persona.id}
                  className="rounded-full border border-dark-500 bg-dark-800/70 px-2 py-0.5 text-[12px] text-gray-400"
                  title={persona.engine.detail}
                >
                  {persona.name}: {persona.engine.label}
                </span>
              ))}
            </div>
            <Link
              to="/nightwatch"
              className="mt-3 text-[12px] font-medium text-violet-300 hover:text-violet-200"
            >
              Open Nightwatch timeline →
            </Link>
          </section>
        </div>

        <div className="grid grid-cols-1 lg:grid-cols-3 gap-4">
          <div className="glass rounded-xl p-5 border border-green-500/20">
            <h2 className="text-sm font-semibold text-gray-200 mb-4 flex items-center gap-2">
              <CheckCircle size={14} className="text-green-500" />
              Asset Health
            </h2>
            {pieData.length > 0 ? (
              <>
              <p className="sr-only">
                Asset health: {pieData.map((d) => `${d.name} ${d.value}`).join(", ")}.
              </p>
              <div ref={pieWrapRef}>
              <ResponsiveContainer width="100%" height={180}>
                <PieChart>
                  <Pie
                    data={pieData}
                    cx="50%"
                    cy="50%"
                    innerRadius={44}
                    outerRadius={66}
                    paddingAngle={3}
                    dataKey="value"
                    isAnimationActive={false}
                  >
                    {pieData.map((_, i) => (
                      <Cell key={i} fill={PIE_COLORS[i]} />
                    ))}
                  </Pie>
                  <Tooltip
                    contentStyle={{
                      backgroundColor: "#12121a",
                      border: "1px solid #252533",
                      borderRadius: 8,
                      fontSize: 12,
                    }}
                  />
                  <Legend
                    iconType="circle"
                    iconSize={8}
                    formatter={(v) => (
                      <span className="text-xs text-gray-400">{v}</span>
                    )}
                  />
                </PieChart>
              </ResponsiveContainer>
              </div>
              </>
            ) : (
              <div className="h-[180px] flex items-center justify-center text-gray-600 text-sm">
                No data
              </div>
            )}
          </div>

          <div className="lg:col-span-2 glass rounded-xl p-5 border border-cyan-500/20">
            <h2 className="text-sm font-semibold text-gray-200 mb-4 flex items-center gap-2">
              <Server size={14} className="text-accent-blue" />
              Assets per Partition
            </h2>
            {barData.length > 0 ? (
              <ResponsiveContainer width="100%" height={220}>
                <BarChart
                  data={barData}
                  layout="vertical"
                  margin={{ top: 4, right: 16, left: 8, bottom: 0 }}
                  barSize={18}
                  barGap={0}
                >
                  <XAxis
                    type="number"
                    tick={{ fill: "#94a3b8", fontSize: 12 }}
                    axisLine={false}
                    tickLine={false}
                    allowDecimals={false}
                  />
                  <YAxis
                    type="category"
                    dataKey="name"
                    width={86}
                    tick={{ fill: "#94a3b8", fontSize: 12 }}
                    axisLine={false}
                    tickLine={false}
                  />
                  <Tooltip
                    cursor={{ fill: "#ffffff08" }}
                    contentStyle={{
                      backgroundColor: "#12121a",
                      border: "1px solid #252533",
                      borderRadius: 8,
                      fontSize: 12,
                    }}
                    formatter={(v: number, name: string) => [v, name]}
                    labelFormatter={(label, payload) =>
                      payload?.[0]?.payload?.fullName ?? label
                    }
                  />
                  <Legend
                    iconType="circle"
                    iconSize={8}
                    formatter={(v) => (
                      <span className="text-xs text-gray-400">{v}</span>
                    )}
                  />
                  <Bar dataKey="Healthy" stackId="a" fill="var(--strata-healthy)" radius={[3, 0, 0, 3]} />
                  <Bar dataKey="Attention" stackId="a" fill="var(--strata-warning)" />
                  <Bar dataKey="Failing" stackId="a" fill="var(--strata-critical)" radius={[0, 3, 3, 0]} />
                </BarChart>
              </ResponsiveContainer>
            ) : (
              <div className="h-[220px] flex items-center justify-center text-gray-600 text-sm">
                No data
              </div>
            )}
          </div>
        </div>

        <div className="glass border border-dark-600 rounded-xl overflow-hidden">
          <div className="px-5 py-3 border-b border-dark-600 flex items-center gap-2">
            <Server size={14} className="text-accent-blue" />
            <h2 className="text-sm font-semibold text-gray-200">Infrastructure Feed</h2>
          </div>
          {loading && !overview ? (
            <div className="py-12 text-center text-gray-600 text-sm">
              Loading…
            </div>
          ) : (overview?.partitions.length ?? 0) === 0 ? (
            <div className="py-12 text-center text-gray-600 text-sm">
              No partitions found
            </div>
          ) : (
            <table className="w-full text-sm">
              <thead>
                <tr className="text-left text-gray-500 text-xs uppercase tracking-wide">
                  <th className="px-5 py-2.5">Partition</th>
                  <th className="px-4 py-2.5">Health</th>
                  <th className="px-4 py-2.5 text-right">Assets</th>
                  <th className="px-4 py-2.5 text-right">Intents</th>
                  <th className="px-4 py-2.5 hidden md:table-cell">
                    <span className="flex items-center gap-1">
                      <CheckCircle size={11} className="text-green-500" />
                      OK
                    </span>
                  </th>
                  <th className="px-4 py-2.5 hidden md:table-cell">
                    <span className="flex items-center gap-1">
                      <AlertTriangle size={11} className="text-amber-500" />
                      Attn
                    </span>
                  </th>
                  <th className="px-4 py-2.5 hidden md:table-cell">
                    <span className="flex items-center gap-1">
                      <XCircle size={11} className="text-red-500" />
                      Fail
                    </span>
                  </th>
                  <th className="px-4 py-2.5 hidden lg:table-cell text-right">
                    Last reconciled
                  </th>
                </tr>
              </thead>
              <tbody className="divide-y divide-dark-600">
                {overview?.partitions.map((p) => (
                  <tr
                    key={p.name}
                    className="hover:bg-dark-700 transition-colors"
                  >
                    <td className="px-5 py-3 font-medium text-gray-200">
                      {p.name}
                    </td>
                    <td className="px-4 py-3">
                      <StatusBadge health={p.health || p.displayStatus} />
                    </td>
                    <td className="px-4 py-3 text-right tabular-nums text-gray-300">
                      {p.assetCount}
                    </td>
                    <td className="px-4 py-3 text-right tabular-nums text-gray-300">
                      {p.intentCount}
                    </td>
                    <td className="px-4 py-3 hidden md:table-cell tabular-nums text-green-500">
                      {p.healthyAssets}
                    </td>
                    <td className="px-4 py-3 hidden md:table-cell tabular-nums text-amber-500">
                      {p.attentionAssets}
                    </td>
                    <td className="px-4 py-3 hidden md:table-cell tabular-nums text-red-500">
                      {p.failingAssets}
                    </td>
                    <td className="px-4 py-3 hidden lg:table-cell text-right text-gray-600 text-xs">
                      {p.lastReconciledAt
                        ? new Date(p.lastReconciledAt).toLocaleString()
                        : "—"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      </div>
    </div>
  );
}
