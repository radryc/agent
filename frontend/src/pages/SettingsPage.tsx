import { useEffect, useState } from "react";
import {
  api,
  AgentSettings,
  AgentModelsResponse,
  AuthStatus,
  DeviceLoginStart,
  PersonaStatus,
  SteveHarnessStatusResponse,
} from "../api/client";
import type { TerminalPolicyStatus } from "../types";
import AgentAvatar from "../components/chat/AgentAvatar";
import {
  Activity,
  Bot,
  Code2,
  Cpu,
  ExternalLink,
  FolderCode,
  KeyRound,
  LogIn,
  LogOut,
  Plug,
  RefreshCw,
  RotateCcw,
  Save,
  ShieldCheck,
  Terminal,
  Zap,
} from "lucide-react";

type SettingsTab = "models" | "personas" | "access" | "integrations";
type LlmModeChoice = "local" | "hybrid" | "external";

const EXTERNAL_PRESETS: Array<{
  id: string;
  label: string;
  baseUrl: string;
  model: string;
}> = [
  {
    id: "deepseek",
    label: "DeepSeek",
    baseUrl: "https://api.deepseek.com",
    model: "deepseek-chat",
  },
  {
    id: "gemini",
    label: "Gemini",
    baseUrl: "https://generativelanguage.googleapis.com/v1beta/openai",
    model: "gemini-2.5-flash",
  },
  {
    id: "openai",
    label: "OpenAI",
    baseUrl: "https://api.openai.com/v1",
    model: "gpt-4.1-mini",
  },
  {
    id: "custom",
    label: "Custom",
    baseUrl: "",
    model: "",
  },
];

const INPUT_CLASS =
  "w-full rounded-lg bg-dark-700 border border-dark-600 px-3 py-2 text-sm text-gray-200 focus:outline-none focus:border-accent-blue";
const COMPACT_INPUT_CLASS =
  "w-full rounded-lg bg-dark-800 border border-dark-600 px-3 py-2 text-xs text-gray-200 focus:outline-none focus:border-accent-blue";

function formatTerminalSummary(policy: TerminalPolicyStatus | null): {
  label: string;
  tone: string;
  detail?: string;
} {
  if (!policy) {
    return { label: "Checking…", tone: "text-gray-400" };
  }
  if (!policy.enabled) {
    return { label: "Disabled", tone: "text-gray-400", detail: policy.reason };
  }
  if (!policy.allowed) {
    return { label: "Blocked", tone: "text-red-400", detail: policy.reason };
  }
  const hostKind = policy.sandboxed === false ? "Local" : "Sandbox";
  const netLabel =
    policy.network_mode === "none"
      ? "Offline"
      : policy.network_mode === "packages"
        ? "Packages"
        : "Proxy";
  return {
    label: `${hostKind} · ${policy.workspace_mode.toUpperCase()} · ${netLabel}`,
    tone: policy.workspace_mode === "rw" ? "text-amber-300" : "text-emerald-400",
    detail: policy.source ? `Policy: ${policy.source}` : undefined,
  };
}

export default function SettingsPage() {
  const [activeTab, setActiveTab] = useState<SettingsTab>("models");
  const [health, setHealth] = useState<{ status: string; llm: string; version: string } | null>(null);
  const [agentModel, setAgentModel] = useState("gemma-4-E4B-it-GGUF (Q4_K_M)");
  const [settings, setSettings] = useState<AgentSettings | null>(null);
  const [models, setModels] = useState<AgentModelsResponse | null>(null);
  const [personas, setPersonas] = useState<PersonaStatus[]>([]);
  const [terminalPolicy, setTerminalPolicy] = useState<TerminalPolicyStatus | null>(null);
  const [steveHarness, setSteveHarness] = useState<SteveHarnessStatusResponse | null>(null);
  const [resettingHarness, setResettingHarness] = useState(false);
  const [dirty, setDirty] = useState(false);
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState(false);
  const [saveError, setSaveError] = useState("");
  const [loadingModels, setLoadingModels] = useState(false);
  const [authStatus, setAuthStatus] = useState<AuthStatus | null>(null);
  const [deviceLogin, setDeviceLogin] = useState<DeviceLoginStart | null>(null);
  const [authError, setAuthError] = useState("");
  const [authBusy, setAuthBusy] = useState(false);

  function loadData() {
    api.health().then(setHealth).catch(() => {});
    api.agentInfo().then((a) => setAgentModel(a.model)).catch(() => {});
    api
      .getSettings()
      .then((data) => {
        setSettings(data);
        setDirty(false);
      })
      .catch(() => {});
    api
      .agentStatus()
      .then((s) => {
        setPersonas(s.personas);
        setTerminalPolicy(s.terminal ?? null);
      })
      .catch(() => {});
    api.steveHarnessStatus().then(setSteveHarness).catch(() => {});
    api.authStatus().then(setAuthStatus).catch(() => {});
    refreshModels();
  }

  useEffect(() => {
    loadData();
  }, []);

  function refreshModels() {
    setLoadingModels(true);
    api.listModels().then(setModels).catch(() => {}).finally(() => setLoadingModels(false));
  }

  function update<K extends keyof AgentSettings>(key: K, value: AgentSettings[K]) {
    setSettings((prev) => (prev ? { ...prev, [key]: value } : prev));
    setDirty(true);
    setSaveError("");
  }

  function setMode(nextMode: LlmModeChoice) {
    setSettings((prev) =>
      prev
        ? {
            ...prev,
            llm_mode: nextMode,
            llm_hybrid_enabled: nextMode === "hybrid",
          }
        : prev
    );
    setDirty(true);
    setSaveError("");
  }

  useEffect(() => {
    if (!deviceLogin) return;
    let cancelled = false;
    let timer: number | undefined;

    const poll = async () => {
      try {
        const result = await api.pollDeviceLogin();
        if (cancelled) return;
        if (result.status === "authorized") {
          setDeviceLogin(null);
          setAuthError("");
          api.authStatus().then(setAuthStatus).catch(() => {});
          return;
        }
        if (result.status === "expired" || result.status === "denied") {
          setDeviceLogin(null);
          setAuthError(
            result.status === "expired" ? "SSO login expired. Try again." : "SSO login was denied."
          );
          return;
        }
        timer = window.setTimeout(poll, (result.interval || deviceLogin.interval) * 1000);
      } catch {
        if (!cancelled) {
          setAuthError("SSO polling failed. Check the backend and OIDC settings.");
          setDeviceLogin(null);
        }
      }
    };

    timer = window.setTimeout(poll, deviceLogin.interval * 1000);
    return () => {
      cancelled = true;
      if (timer) window.clearTimeout(timer);
    };
  }, [deviceLogin]);

  function startSso() {
    window.location.href = `/api/auth/login?next=${encodeURIComponent("/settings")}`;
  }

  async function signOutSso() {
    setAuthBusy(true);
    setAuthError("");
    try {
      await api.logoutSso();
      sessionStorage.removeItem("lagent_skip_sso");
      window.location.href = "/";
    } catch {
      setAuthError("Could not sign out.");
      setAuthBusy(false);
    }
  }

  async function handleResetSteveHarness() {
    setResettingHarness(true);
    try {
      const res = await api.resetSteveHarness();
      setSteveHarness((prev) =>
        prev
          ? { ...prev, harness: res.harness, sim: res.sim }
          : {
              harness: res.harness,
              sim: res.sim,
              runtime_telemetry: {
                turns_total: 0,
                quote_repairs_succeeded: 0,
                gate_rejections_by_kind: {},
                verify_runs: 0,
                verify_failures_caught: 0,
                by_model: {},
              },
            }
      );
    } catch (e) {
      console.error(e);
    } finally {
      setResettingHarness(false);
    }
  }

  async function save() {
    if (!settings) return;
    setSaving(true);
    setSaveError("");
    try {
      const payload: Partial<AgentSettings> = { ...settings };
      delete payload.workspace;
      delete payload.llm_mode_effective;
      delete payload.llm_profile;
      const secretFields: Array<keyof AgentSettings> = [
        "llm_api_key",
        "llm_fallback_api_key",
        "gemini_api_key",
        "opencode_api_key",
        "steve_llm_api_key",
        "agent_oidc_client_secret",
        "agent_oidc_token",
      ];
      for (const field of secretFields) {
        const val = payload[field];
        if (typeof val !== "string" || !val.trim()) {
          delete payload[field];
        }
      }
      const updated = await api.saveSettings(payload);
      setSettings(updated);
      setDirty(false);
      setSaved(true);
      setTimeout(() => setSaved(false), 2000);
      refreshModels();
    } catch (e) {
      setSaveError(e instanceof Error ? e.message : "Failed to save settings.");
    } finally {
      setSaving(false);
    }
  }

  const effectiveMode = (
    settings?.llm_mode ||
    settings?.llm_mode_effective ||
    "local"
  ).toLowerCase() as LlmModeChoice;
  const stevePersona = personas.find((p) => p.id === "steve");
  const steveEngineChoice = settings?.steve_engine ?? "";
  const showSteveExternalApi = steveEngineChoice === "" || steveEngineChoice === "deepseek";
  const terminalSummary = formatTerminalSummary(terminalPolicy);
  const ssoSignedIn = Boolean(authStatus?.authenticated_as_user || authStatus?.source === "device");
  const ssoReadyToSignIn = Boolean(
    authStatus?.browser_login_available ||
      settings?.agent_oidc_authorization_url ||
      settings?.agent_oidc_device_authorization_url
  );
  const fallbackReady = Boolean(
    (settings?.llm_fallback_base_url || "").trim() &&
      (settings?.llm_fallback_api_key_set || (settings?.llm_fallback_api_key || "").trim())
  );

  const tabs: Array<{ id: SettingsTab; label: string; icon: typeof Cpu }> = [
    { id: "models", label: "Models", icon: Cpu },
    { id: "personas", label: "Personas", icon: Bot },
    { id: "access", label: "Workspace & Access", icon: ShieldCheck },
    { id: "integrations", label: "Integrations", icon: Plug },
  ];

  return (
    <div className="flex-1 overflow-y-auto">
      <div className="sticky top-0 z-10 border-b border-dark-600 bg-dark-900/90 backdrop-blur px-6 py-4">
        <div className="max-w-3xl mx-auto space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div>
              <h1 className="text-xl font-bold text-gray-100">Settings</h1>
              <p className="text-xs text-gray-500">
                Configure LLM routing, persona behavior, workspace isolation, and integrations.
              </p>
            </div>
            <div className="flex items-center gap-3">
              {dirty && !saving && (
                <span className="text-xs text-amber-400 font-medium">Unsaved changes</span>
              )}
              <button
                onClick={save}
                disabled={saving || !settings}
                className="flex items-center gap-2 px-4 py-2 rounded-lg bg-accent-blue hover:bg-blue-600 disabled:opacity-50 disabled:cursor-not-allowed text-white text-sm font-medium transition-colors"
              >
                <Save size={14} />
                {saving ? "Saving…" : saved ? "Saved!" : "Save Changes"}
              </button>
            </div>
          </div>

          {/* Compact live status strip */}
          <div className="grid grid-cols-2 sm:grid-cols-4 gap-2 text-xs">
            <div className="rounded-lg border border-dark-600 bg-dark-800/80 px-3 py-2 flex items-center gap-2">
              <Activity
                size={13}
                className={health?.status === "ok" ? "text-emerald-400 shrink-0" : "text-red-400 shrink-0"}
              />
              <div className="min-w-0">
                <div className="text-[11px] text-gray-500">Backend</div>
                <div className="font-medium text-gray-200 truncate capitalize">
                  {health?.status ?? "checking…"}
                  {health?.version ? ` · v${health.version}` : ""}
                </div>
              </div>
            </div>

            <div className="rounded-lg border border-dark-600 bg-dark-800/80 px-3 py-2 flex items-center gap-2">
              <Zap
                size={13}
                className={
                  health?.llm === "connected" ? "text-emerald-400 shrink-0" : "text-amber-400 shrink-0"
                }
              />
              <div className="min-w-0">
                <div className="text-[11px] text-gray-500">LLM ({effectiveMode})</div>
                <div className="font-medium text-gray-200 truncate capitalize">
                  {health?.llm ?? "checking…"}
                </div>
              </div>
            </div>

            <div className="rounded-lg border border-dark-600 bg-dark-800/80 px-3 py-2 flex items-center gap-2">
              <Terminal size={13} className={`${terminalSummary.tone} shrink-0`} />
              <div className="min-w-0">
                <div className="text-[11px] text-gray-500">Terminal Sandbox</div>
                <div className={`font-medium truncate ${terminalSummary.tone}`} title={terminalSummary.detail}>
                  {terminalSummary.label}
                </div>
              </div>
            </div>

            <div className="rounded-lg border border-dark-600 bg-dark-800/80 px-3 py-2 flex items-center gap-2">
              <ShieldCheck
                size={13}
                className={ssoSignedIn ? "text-emerald-400 shrink-0" : "text-amber-400 shrink-0"}
              />
              <div className="min-w-0">
                <div className="text-[11px] text-gray-500">Identity</div>
                <div className="font-medium text-gray-200 truncate">
                  {authStatus?.authenticated
                    ? ssoSignedIn
                      ? authStatus.subject || "SSO user"
                      : "Machine token"
                    : "Not signed in"}
                </div>
              </div>
            </div>
          </div>

          {/* Tab bar */}
          <div className="flex flex-wrap gap-1 pt-1">
            {tabs.map((tab) => {
              const Icon = tab.icon;
              const selected = activeTab === tab.id;
              return (
                <button
                  key={tab.id}
                  type="button"
                  onClick={() => setActiveTab(tab.id)}
                  className={`flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-medium transition-colors ${
                    selected
                      ? "bg-dark-700 text-accent-blue border border-dark-500"
                      : "text-gray-400 hover:text-gray-200 hover:bg-dark-800/60 border border-transparent"
                  }`}
                >
                  <Icon size={13} />
                  {tab.label}
                </button>
              );
            })}
          </div>
        </div>
      </div>

      <div className="p-6">
        <div className="max-w-3xl mx-auto space-y-5">
          {saveError && (
            <div className="rounded-lg border border-red-500/40 bg-red-500/10 px-4 py-3 text-xs text-red-300">
              {saveError}
            </div>
          )}

          {!settings ? (
            <div className="glass rounded-xl p-6 text-sm text-gray-400">Loading settings…</div>
          ) : (
            <>
              {/* TAB 1: MODELS */}
              {activeTab === "models" && (
                <>
                  <section className="glass rounded-xl p-5 space-y-4">
                    <div className="flex items-center justify-between gap-2">
                      <div>
                        <h2 className="text-sm font-semibold text-gray-200 flex items-center gap-2">
                          <Zap size={15} className="text-amber-400" />
                          Execution Mode
                        </h2>
                        <p className="text-xs text-gray-500 mt-0.5">
                          Choose whether Otto &amp; Assistant run in-cluster, escalate, or route directly to an external LLM.
                        </p>
                      </div>
                      <span className="rounded-full border border-dark-500 bg-dark-800 px-2.5 py-0.5 text-[11px] font-medium text-gray-300">
                        {agentModel}
                      </span>
                    </div>

                    <div className="grid grid-cols-1 sm:grid-cols-3 gap-2">
                      {(
                        [
                          {
                            id: "local",
                            title: "Local",
                            desc: "In-cluster llama.cpp / vLLM only",
                          },
                          {
                            id: "hybrid",
                            title: "Hybrid",
                            desc: "Local first, escalate to external LLM",
                          },
                          {
                            id: "external",
                            title: "External",
                            desc: "Every turn uses external provider",
                          },
                        ] as const
                      ).map((opt) => {
                        const selected = effectiveMode === opt.id;
                        return (
                          <button
                            key={opt.id}
                            type="button"
                            onClick={() => setMode(opt.id)}
                            className={`text-left rounded-lg border p-3 transition-colors ${
                              selected
                                ? "border-accent-blue bg-blue-500/10"
                                : "border-dark-600 bg-dark-800/60 hover:border-dark-500"
                            }`}
                          >
                            <div className="text-sm font-semibold text-gray-100">{opt.title}</div>
                            <div className="text-xs text-gray-500 mt-0.5">{opt.desc}</div>
                          </button>
                        );
                      })}
                    </div>
                  </section>

                  {effectiveMode !== "external" && (
                    <section className="glass rounded-xl p-5 space-y-4">
                      <h2 className="text-sm font-semibold text-gray-200 flex items-center gap-2">
                        <Cpu size={15} className="text-accent-blue" />
                        Local Model
                      </h2>

                      <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
                        <div className="space-y-1.5">
                          <label className="block text-xs text-gray-500 uppercase tracking-wide">
                            Model
                          </label>
                          <select
                            value={settings.llm_model ?? "gemma-4-E4B-it"}
                            onChange={(e) => update("llm_model", e.target.value)}
                            className={INPUT_CLASS}
                          >
                            <option value="gemma-4-E4B-it">gemma-4-E4B-it (default)</option>
                            {models?.local.presets
                              ?.filter((p) => p.model !== "gemma-4-E4B-it")
                              .map((p) => (
                                <option key={p.id} value={p.model}>
                                  {p.label}
                                </option>
                              ))}
                            {models?.local.models
                              .filter((m) => m.id !== "gemma-4-E4B-it")
                              .filter((m) => !models?.local.presets?.some((p) => p.model === m.id))
                              .map((m) => (
                                <option key={m.id} value={m.id}>
                                  {m.name}
                                </option>
                              ))}
                          </select>
                        </div>

                        <div className="space-y-1.5">
                          <label className="block text-xs text-gray-500 uppercase tracking-wide">
                            Endpoint
                          </label>
                          <input
                            type="text"
                            placeholder="http://llm:8095"
                            value={settings.llm_base_url ?? "http://llm:8095"}
                            onChange={(e) => update("llm_base_url", e.target.value)}
                            className={INPUT_CLASS}
                          />
                        </div>
                      </div>

                      <details className="rounded-lg border border-dark-600 bg-dark-800/60 px-3 py-2">
                        <summary className="cursor-pointer text-xs font-medium text-gray-300">
                          Local endpoint options (API key &amp; grammar)
                        </summary>
                        <div className="mt-3 space-y-3 border-t border-dark-600 pt-3">
                          <div className="space-y-1.5">
                            <label className="block text-xs text-gray-500 uppercase tracking-wide">
                              Local API Key <span className="normal-case text-gray-600">(optional)</span>
                            </label>
                            <input
                              type="password"
                              placeholder={
                                settings.llm_api_key_set
                                  ? `Configured: ${settings.llm_api_key_masked ?? "(hidden)"}`
                                  : "Only needed for authenticated OpenAI-compatible endpoints"
                              }
                              value={settings.llm_api_key ?? ""}
                              onChange={(e) => update("llm_api_key", e.target.value)}
                              className={COMPACT_INPUT_CLASS}
                            />
                          </div>

                          <label className="flex items-start gap-2.5 cursor-pointer">
                            <input
                              type="checkbox"
                              checked={settings.llm_grammar_enabled ?? true}
                              onChange={(e) => update("llm_grammar_enabled", e.target.checked)}
                              style={{ accentColor: "var(--color-accent-blue, #3b82f6)" }}
                              className="mt-0.5"
                            />
                            <span>
                              <span className="text-xs font-medium text-gray-200">
                                Grammar-constrained tool calls (llama.cpp GBNF)
                              </span>
                              <span className="block text-xs text-gray-500">
                                Disable if Local Endpoint points to a non-llama.cpp provider.
                              </span>
                            </span>
                          </label>
                        </div>
                      </details>
                    </section>
                  )}

                  {effectiveMode !== "local" && (
                    <section className="glass rounded-xl p-5 space-y-4">
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <h2 className="text-sm font-semibold text-gray-200 flex items-center gap-2">
                          <KeyRound size={15} className="text-accent-blue" />
                          External LLM Provider
                        </h2>
                        <span
                          className={`rounded-full px-2 py-0.5 text-[11px] font-medium ${
                            fallbackReady
                              ? "bg-emerald-500/15 text-emerald-300 border border-emerald-500/30"
                              : "bg-amber-500/15 text-amber-300 border border-amber-500/30"
                          }`}
                        >
                          {fallbackReady ? "Provider ready" : "API key or URL missing"}
                        </span>
                      </div>

                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="text-xs text-gray-500 mr-1">Presets:</span>
                        {EXTERNAL_PRESETS.map((preset) => (
                          <button
                            key={preset.id}
                            type="button"
                            onClick={() => {
                              update("llm_fallback_base_url", preset.baseUrl);
                              update("llm_fallback_model", preset.model);
                            }}
                            className="rounded-md border border-dark-600 bg-dark-800 px-2.5 py-1 text-xs text-gray-300 hover:border-accent-blue hover:text-white transition-colors"
                          >
                            {preset.label}
                          </button>
                        ))}
                      </div>

                      <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
                        <div className="space-y-1.5">
                          <label className="block text-xs text-gray-500 uppercase tracking-wide">
                            Base URL
                          </label>
                          <input
                            type="text"
                            placeholder="https://api.deepseek.com"
                            value={settings.llm_fallback_base_url ?? ""}
                            onChange={(e) => update("llm_fallback_base_url", e.target.value)}
                            className={INPUT_CLASS}
                          />
                        </div>
                        <div className="space-y-1.5">
                          <label className="block text-xs text-gray-500 uppercase tracking-wide">
                            Model
                          </label>
                          <input
                            type="text"
                            placeholder="deepseek-chat"
                            value={settings.llm_fallback_model ?? ""}
                            onChange={(e) => update("llm_fallback_model", e.target.value)}
                            className={INPUT_CLASS}
                          />
                        </div>
                      </div>

                      <div className="space-y-1.5">
                        <label className="block text-xs text-gray-500 uppercase tracking-wide">
                          API Key
                        </label>
                        <input
                          type="password"
                          placeholder={
                            settings.llm_fallback_api_key_set
                              ? `Configured: ${settings.llm_fallback_api_key_masked ?? "(hidden)"}`
                              : "Paste API key (leave empty to keep current key)"
                          }
                          value={settings.llm_fallback_api_key ?? ""}
                          onChange={(e) => update("llm_fallback_api_key", e.target.value)}
                          className={INPUT_CLASS}
                        />
                        <p className="text-xs text-gray-500">
                          <code>lagent-backend</code> connects directly over HTTPS (port 443) for hybrid &amp; external turns.
                        </p>
                      </div>

                      {effectiveMode === "hybrid" && (
                        <div className="grid grid-cols-2 gap-4 pt-1">
                          <div className="space-y-1.5">
                            <label className="block text-xs text-gray-500 uppercase tracking-wide">
                              Escalate after rounds
                            </label>
                            <input
                              type="number"
                              min={1}
                              max={10}
                              value={settings.llm_hybrid_after_rounds ?? 3}
                              onChange={(e) =>
                                update(
                                  "llm_hybrid_after_rounds",
                                  Math.max(1, parseInt(e.target.value || "3", 10))
                                )
                              }
                              className={INPUT_CLASS}
                            />
                          </div>
                          <div className="space-y-1.5">
                            <label className="block text-xs text-gray-500 uppercase tracking-wide">
                              Max tool rounds / turn
                            </label>
                            <input
                              type="number"
                              min={1}
                              max={20}
                              value={settings.llm_max_tool_rounds ?? 5}
                              onChange={(e) =>
                                update(
                                  "llm_max_tool_rounds",
                                  Math.max(1, parseInt(e.target.value || "5", 10))
                                )
                              }
                              className={INPUT_CLASS}
                            />
                          </div>
                        </div>
                      )}
                    </section>
                  )}

                  {effectiveMode !== "hybrid" && (
                    <details className="glass rounded-xl px-5 py-3">
                      <summary className="cursor-pointer text-xs font-medium text-gray-300">
                        Advanced routing limits
                      </summary>
                      <div className="mt-3 pt-3 border-t border-dark-600 max-w-xs space-y-1.5">
                        <label className="block text-xs text-gray-500 uppercase tracking-wide">
                          Max tool rounds / turn
                        </label>
                        <input
                          type="number"
                          min={1}
                          max={20}
                          value={settings.llm_max_tool_rounds ?? 5}
                          onChange={(e) =>
                            update(
                              "llm_max_tool_rounds",
                              Math.max(1, parseInt(e.target.value || "5", 10))
                            )
                          }
                          className={COMPACT_INPUT_CLASS}
                        />
                      </div>
                    </details>
                  )}
                </>
              )}

              {/* TAB 2: PERSONAS */}
              {activeTab === "personas" && (
                <>
                  <section className="glass rounded-xl p-5 space-y-4">
                    <h2 className="text-sm font-semibold text-gray-200 flex items-center gap-2">
                      <Bot size={15} className="text-accent-blue" />
                      Routing &amp; Safety
                    </h2>
                    <div className="space-y-3">
                      <label className="flex items-start gap-3 cursor-pointer">
                        <input
                          type="checkbox"
                          checked={settings.auto_switch_enabled ?? true}
                          onChange={(e) => update("auto_switch_enabled", e.target.checked)}
                          style={{ accentColor: "var(--color-accent-purple, #9333ea)" }}
                          className="mt-0.5"
                        />
                        <span>
                          <span className="text-sm text-gray-200">Auto-switch Otto ↔ Steve</span>
                          <span className="block text-xs text-gray-500">
                            Route each turn automatically between SRE diagnostics and coding.
                          </span>
                        </span>
                      </label>

                      <label className="flex items-start gap-3 cursor-pointer">
                        <input
                          type="checkbox"
                          checked={settings.agent_flow_enabled ?? true}
                          onChange={(e) => update("agent_flow_enabled", e.target.checked)}
                          style={{ accentColor: "var(--color-accent-purple, #9333ea)" }}
                          className="mt-0.5"
                        />
                        <span>
                          <span className="text-sm text-gray-200">Specialist crew flow</span>
                          <span className="block text-xs text-gray-500">
                            Run TelemetryHound and TopologyAuditor in parallel before Otto synthesizes a verdict.
                          </span>
                        </span>
                      </label>

                      <label className="flex items-start gap-3 cursor-pointer">
                        <input
                          type="checkbox"
                          checked={settings.auto_push_enabled ?? false}
                          onChange={(e) => update("auto_push_enabled", e.target.checked)}
                          style={{ accentColor: "var(--color-accent-purple, #9333ea)" }}
                          className="mt-0.5"
                        />
                        <span>
                          <span className="text-sm text-gray-200">Autonomous MonoFS push</span>
                          <span className="block text-xs text-gray-500">
                            Allow Steve to commit and push without explicit confirmation. Keep off to require approval.
                          </span>
                        </span>
                      </label>
                    </div>
                  </section>

                  <section className="glass rounded-xl p-5 space-y-4">
                    <div className="flex flex-wrap items-center justify-between gap-3">
                      <div className="flex items-center gap-3">
                        <AgentAvatar size="md" persona="steve" />
                        <div>
                          <h2 className="text-sm font-semibold text-gray-200 flex items-center gap-1.5">
                            <Code2 size={14} className="text-accent-purple" />
                            Software Steve
                          </h2>
                          <p className="text-xs text-gray-500">
                            Coding persona for MonoFS workspace edits and verification
                          </p>
                        </div>
                      </div>
                      {stevePersona && (
                        <span
                          className={`rounded-full px-2.5 py-0.5 text-[11px] font-medium border ${
                            stevePersona.engine.available
                              ? "border-emerald-500/30 bg-emerald-500/10 text-emerald-300"
                              : "border-amber-500/30 bg-amber-500/10 text-amber-300"
                          }`}
                        >
                          {stevePersona.engine.label} ·{" "}
                          {stevePersona.engine.available ? "available" : "unavailable"}
                        </span>
                      )}
                    </div>

                    <div className="space-y-1.5">
                      <label className="block text-xs text-gray-500 uppercase tracking-wide">
                        Coding Engine
                      </label>
                      <select
                        value={steveEngineChoice}
                        onChange={(e) => update("steve_engine", e.target.value)}
                        className={INPUT_CLASS}
                      >
                        <option value="">Auto — Steve Harness (External API → Local)</option>
                        <option value="deepseek">External API (OpenAI-compatible / DeepSeek)</option>
                        <option value="local">Local model (shared with Otto)</option>
                        {models?.profiles
                          ?.filter((p) => p.id.startsWith("provider:"))
                          .map((p) => (
                            <option key={p.id} value={p.id}>
                              {p.label}
                            </option>
                          ))}
                        <option value="opencode">OpenCode sidecar (external SDK, opt-in)</option>
                      </select>
                    </div>

                    {showSteveExternalApi && (
                      <div className="rounded-lg border border-dark-600 bg-dark-800/60 p-4 space-y-3">
                        <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                          <div className="space-y-1">
                            <label className="block text-xs text-gray-500 uppercase tracking-wide">
                              API Base URL
                            </label>
                            <input
                              type="text"
                              value={settings.steve_llm_base_url ?? "https://api.deepseek.com"}
                              onChange={(e) => update("steve_llm_base_url", e.target.value)}
                              className={COMPACT_INPUT_CLASS}
                            />
                          </div>
                          <div className="space-y-1">
                            <label className="block text-xs text-gray-500 uppercase tracking-wide">
                              Model
                            </label>
                            <input
                              type="text"
                              value={settings.steve_llm_model ?? "deepseek-chat"}
                              onChange={(e) => update("steve_llm_model", e.target.value)}
                              className={COMPACT_INPUT_CLASS}
                            />
                          </div>
                        </div>
                        <div className="space-y-1">
                          <label className="block text-xs text-gray-500 uppercase tracking-wide">
                            Steve API Key
                          </label>
                          <input
                            type="password"
                            placeholder={
                              settings.steve_llm_api_key_set
                                ? `Configured: ${settings.steve_llm_api_key_masked ?? "(hidden)"}`
                                : "Paste API key for Steve's coding engine"
                            }
                            value={settings.steve_llm_api_key ?? ""}
                            onChange={(e) => update("steve_llm_api_key", e.target.value)}
                            className={COMPACT_INPUT_CLASS}
                          />
                        </div>
                      </div>
                    )}
                  </section>

                  <details className="glass rounded-xl px-5 py-3">
                    <summary className="cursor-pointer text-xs font-medium text-gray-200">
                      System Prompts (Otto &amp; Steve)
                    </summary>
                    <div className="mt-4 space-y-4 border-t border-dark-600 pt-4">
                      <div className="space-y-1.5">
                        <label className="block text-xs text-gray-500 uppercase tracking-wide">
                          Otto System Prompt (SRE)
                        </label>
                        <textarea
                          rows={6}
                          value={settings.system_prompt ?? ""}
                          onChange={(e) => update("system_prompt", e.target.value)}
                          className="w-full rounded-lg bg-dark-800 border border-dark-600 p-3 text-xs text-gray-200 focus:outline-none focus:border-accent-blue resize-y font-mono leading-relaxed"
                        />
                      </div>
                      <div className="space-y-1.5">
                        <label className="block text-xs text-gray-500 uppercase tracking-wide">
                          Steve System Prompt (Software Engineer)
                        </label>
                        <textarea
                          rows={6}
                          value={settings.steve_system_prompt ?? ""}
                          onChange={(e) => update("steve_system_prompt", e.target.value)}
                          className="w-full rounded-lg bg-dark-800 border border-dark-600 p-3 text-xs text-gray-200 focus:outline-none focus:border-accent-purple resize-y font-mono leading-relaxed"
                        />
                      </div>
                    </div>
                  </details>

                  <details className="glass rounded-xl px-5 py-3">
                    <summary className="flex cursor-pointer items-center justify-between text-xs font-medium text-gray-200">
                      <span>Coding Harness &amp; Self-Improvement Memory (SIM)</span>
                      <span className="rounded-full border border-purple-500/40 bg-purple-500/15 px-2 py-0.5 font-mono text-[11px] text-purple-300">
                        {steveHarness?.harness.version ?? "seed-v1"}
                      </span>
                    </summary>
                    <div className="mt-4 space-y-4 border-t border-dark-600 pt-4">
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        {steveHarness && (
                          <div className="flex flex-wrap items-center gap-3 text-xs text-gray-400">
                            <span>
                              Turns: <code className="text-gray-200">{steveHarness.runtime_telemetry.turns_total}</code>
                            </span>
                            <span>
                              Quote repairs:{" "}
                              <code className="text-purple-300">
                                {steveHarness.runtime_telemetry.quote_repairs_succeeded}
                              </code>
                            </span>
                            <span>
                              Verify runs:{" "}
                              <code className="text-gray-200">{steveHarness.runtime_telemetry.verify_runs}</code>
                            </span>
                            <span>
                              Caught:{" "}
                              <code className="text-amber-300">
                                {steveHarness.runtime_telemetry.verify_failures_caught}
                              </code>
                            </span>
                          </div>
                        )}
                        <button
                          type="button"
                          onClick={handleResetSteveHarness}
                          disabled={resettingHarness || steveHarness?.harness.version === "seed-v1"}
                          className="flex items-center gap-1.5 rounded-lg border border-dark-500 bg-dark-800 px-2.5 py-1 text-xs text-gray-300 hover:border-purple-500/50 disabled:opacity-40 disabled:cursor-not-allowed"
                        >
                          <RotateCcw size={12} className={resettingHarness ? "animate-spin" : ""} />
                          Reset to Seed
                        </button>
                      </div>

                      <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                        <label className="flex items-start gap-2 cursor-pointer">
                          <input
                            type="checkbox"
                            checked={settings.steve_harness_enabled ?? true}
                            onChange={(e) => update("steve_harness_enabled", e.target.checked)}
                            style={{ accentColor: "var(--color-accent-purple, #9333ea)" }}
                            className="mt-0.5"
                          />
                          <span className="text-xs text-gray-300">Staged coding harness</span>
                        </label>

                        <label className="flex items-start gap-2 cursor-pointer">
                          <input
                            type="checkbox"
                            checked={settings.steve_interlock_enabled ?? true}
                            onChange={(e) => update("steve_interlock_enabled", e.target.checked)}
                            style={{ accentColor: "var(--color-accent-purple, #9333ea)" }}
                            className="mt-0.5"
                          />
                          <span className="text-xs text-gray-300">Execution-gating interlock</span>
                        </label>

                        <label className="flex items-start gap-2 cursor-pointer">
                          <input
                            type="checkbox"
                            checked={settings.steve_verify_exec_enabled ?? false}
                            onChange={(e) => update("steve_verify_exec_enabled", e.target.checked)}
                            style={{ accentColor: "var(--color-accent-purple, #9333ea)" }}
                            className="mt-0.5"
                          />
                          <span className="text-xs text-gray-300">Allowlist test runner</span>
                        </label>

                        <div className="flex items-center gap-2">
                          <label className="text-xs text-gray-400">Max rounds (3–20)</label>
                          <input
                            type="number"
                            min={3}
                            max={20}
                            value={settings.steve_max_rounds ?? 12}
                            onChange={(e) =>
                              update(
                                "steve_max_rounds",
                                Math.max(3, Math.min(20, parseInt(e.target.value || "12", 10)))
                              )
                            }
                            className="w-20 rounded-lg bg-dark-800 border border-dark-600 px-2.5 py-1 text-xs text-gray-200"
                          />
                        </div>
                      </div>

                      {steveHarness && steveHarness.sim.problems.length > 0 && (
                        <div className="space-y-2 border-t border-dark-600 pt-3">
                          <div className="text-xs text-gray-400">
                            SIM History ({steveHarness.sim.problem_count} problems ·{" "}
                            {steveHarness.sim.accepted_count} accepted)
                          </div>
                          {steveHarness.sim.problems.map((prob) => (
                            <div
                              key={prob.id}
                              className="rounded border border-dark-600 bg-dark-900/60 p-2 text-xs"
                            >
                              <div className="flex items-center gap-2 font-semibold text-gray-200">
                                <span className="font-mono text-purple-300">{prob.id}</span>
                                <span>{prob.name}</span>
                              </div>
                            </div>
                          ))}
                        </div>
                      )}
                    </div>
                  </details>
                </>
              )}

              {/* TAB 3: WORKSPACE & ACCESS */}
              {activeTab === "access" && (
                <>
                  <section className="glass rounded-xl p-5 space-y-4">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <h2 className="text-sm font-semibold text-gray-200 flex items-center gap-2">
                        <FolderCode size={15} className="text-accent-purple" />
                        MonoFS &amp; Terminal Sandbox
                      </h2>
                      <span className={`text-xs font-medium ${terminalSummary.tone}`}>
                        {terminalSummary.label}
                      </span>
                    </div>

                    <div className="grid grid-cols-1 sm:grid-cols-2 gap-3 text-xs">
                      <div className="rounded-lg border border-dark-600 bg-dark-800/70 p-3 space-y-1">
                        <div className="text-gray-500">MonoFS Workspace</div>
                        <div className={settings.workspace?.mounted ? "text-emerald-400 font-medium" : "text-amber-400 font-medium"}>
                          {settings.workspace?.mounted
                            ? `Mounted · ${settings.workspace.socket ? "session socket ok" : "FUSE only"}`
                            : "Not mounted"}
                        </div>
                        <div className="text-gray-500 truncate">
                          Mount: <code>{settings.workspace?.mount ?? settings.monofs_mount ?? "/workspace"}</code>
                        </div>
                      </div>

                      <div className="rounded-lg border border-dark-600 bg-dark-800/70 p-3 space-y-1">
                        <div className="text-gray-500">Terminal Sandbox Policy</div>
                        <div className={`font-medium ${terminalSummary.tone}`}>{terminalSummary.label}</div>
                        <div className="text-gray-500 truncate">
                          {terminalPolicy?.reason ||
                            (terminalPolicy?.source
                              ? `Source: ${terminalPolicy.source} (Doctor /v1/ui/config)`
                              : "Doctor /v1/ui/config")}
                        </div>
                      </div>
                    </div>

                    <details className="rounded-lg border border-dark-600 bg-dark-800/60 px-3 py-2">
                      <summary className="cursor-pointer text-xs font-medium text-gray-300">
                        MonoFS mount overrides
                      </summary>
                      <div className="mt-3 grid grid-cols-1 sm:grid-cols-3 gap-3 border-t border-dark-600 pt-3">
                        <div className="space-y-1">
                          <label className="block text-xs text-gray-500 uppercase tracking-wide">Router</label>
                          <input
                            type="text"
                            placeholder="monofs-router:8080"
                            value={settings.monofs_router ?? ""}
                            onChange={(e) => update("monofs_router", e.target.value)}
                            className={COMPACT_INPUT_CLASS}
                          />
                        </div>
                        <div className="space-y-1">
                          <label className="block text-xs text-gray-500 uppercase tracking-wide">Mount</label>
                          <input
                            type="text"
                            value={settings.monofs_mount ?? "/workspace"}
                            onChange={(e) => update("monofs_mount", e.target.value)}
                            className={COMPACT_INPUT_CLASS}
                          />
                        </div>
                        <div className="space-y-1">
                          <label className="block text-xs text-gray-500 uppercase tracking-wide">Overlay</label>
                          <input
                            type="text"
                            value={settings.monofs_overlay ?? "/data/monofs-overlay"}
                            onChange={(e) => update("monofs_overlay", e.target.value)}
                            className={COMPACT_INPUT_CLASS}
                          />
                        </div>
                      </div>
                    </details>
                  </section>

                  <section className="glass rounded-xl p-5 space-y-4">
                    <div className="flex items-center justify-between gap-2">
                      <h2 className="text-sm font-semibold text-gray-200 flex items-center gap-2">
                        <ShieldCheck size={15} className="text-emerald-400" />
                        SSO / Identity
                      </h2>
                      <span
                        className={`text-xs font-medium ${
                          ssoSignedIn ? "text-emerald-400" : "text-amber-400"
                        }`}
                      >
                        {authStatus?.authenticated
                          ? ssoSignedIn
                            ? `signed in · ${authStatus.subject || "SSO user"}`
                            : `machine identity${authStatus.source ? ` · ${authStatus.source}` : ""}`
                          : "not signed in"}
                      </span>
                    </div>

                    <p className="text-xs text-gray-500">
                      Sign in with SSO so Doctor access policies, Guardian, MonoFS, and the Terminal Sandbox enforce your personal permissions.
                    </p>

                    {authStatus?.authenticated && (
                      <div className="rounded-lg bg-dark-800/70 border border-dark-600 p-3 flex items-center justify-between gap-4">
                        <div className="text-xs text-gray-400 space-y-0.5 min-w-0">
                          {authStatus.subject && (
                            <div className="truncate">
                              Subject: <code className="text-gray-200">{authStatus.subject}</code>
                            </div>
                          )}
                          {authStatus.expires_at && (
                            <div>Expires: {new Date(authStatus.expires_at * 1000).toLocaleString()}</div>
                          )}
                        </div>
                        <button
                          onClick={signOutSso}
                          disabled={authBusy}
                          className="flex items-center gap-1 text-xs text-red-400 hover:text-red-300 disabled:opacity-50 shrink-0"
                        >
                          <LogOut size={12} /> Sign out
                        </button>
                      </div>
                    )}

                    <div className="flex flex-wrap items-center gap-3">
                      <button
                        onClick={startSso}
                        disabled={authBusy || !ssoReadyToSignIn}
                        className="flex items-center gap-2 px-3 py-2 rounded-lg bg-emerald-600 hover:bg-emerald-500 disabled:opacity-50 disabled:cursor-not-allowed text-white text-xs font-medium transition-colors"
                      >
                        <LogIn size={13} />
                        {authBusy ? "Starting…" : "Sign in with SSO"}
                      </button>
                      <button
                        onClick={() => api.authStatus().then(setAuthStatus).catch(() => {})}
                        className="flex items-center gap-1 text-xs text-gray-400 hover:text-gray-200 transition-colors"
                      >
                        <RefreshCw size={12} /> Refresh status
                      </button>
                    </div>

                    {deviceLogin && (
                      <div className="rounded-lg bg-dark-800 border border-emerald-700/50 p-4 space-y-2">
                        <p className="text-xs text-gray-400">Open verification page and enter code:</p>
                        <div className="text-2xl font-mono tracking-widest text-emerald-300">
                          {deviceLogin.user_code}
                        </div>
                        <a
                          href={deviceLogin.verification_uri_complete || deviceLogin.verification_uri}
                          target="_blank"
                          rel="noreferrer"
                          className="inline-flex items-center gap-1 text-xs text-emerald-400 hover:text-emerald-300"
                        >
                          Open verification page <ExternalLink size={11} />
                        </a>
                      </div>
                    )}

                    {authError && <p className="text-xs text-red-400">{authError}</p>}

                    <details className="rounded-lg border border-dark-600 bg-dark-800/60 px-3 py-2">
                      <summary className="cursor-pointer text-xs font-medium text-gray-300">
                        Advanced OIDC configuration
                      </summary>
                      <div className="mt-3 grid grid-cols-1 sm:grid-cols-2 gap-3 border-t border-dark-600 pt-3">
                        <div className="space-y-1 sm:col-span-2">
                          <label className="block text-xs text-gray-500 uppercase tracking-wide">Issuer</label>
                          <input
                            type="text"
                            value={settings.agent_oidc_issuer ?? ""}
                            onChange={(e) => update("agent_oidc_issuer", e.target.value)}
                            className={COMPACT_INPUT_CLASS}
                          />
                        </div>
                        <div className="space-y-1 sm:col-span-2">
                          <label className="block text-xs text-gray-500 uppercase tracking-wide">Token URL</label>
                          <input
                            type="text"
                            value={settings.agent_oidc_token_url ?? ""}
                            onChange={(e) => update("agent_oidc_token_url", e.target.value)}
                            className={COMPACT_INPUT_CLASS}
                          />
                        </div>
                        <div className="space-y-1 sm:col-span-2">
                          <label className="block text-xs text-gray-500 uppercase tracking-wide">
                            Device Authorization URL
                          </label>
                          <input
                            type="text"
                            value={settings.agent_oidc_device_authorization_url ?? ""}
                            onChange={(e) => update("agent_oidc_device_authorization_url", e.target.value)}
                            className={COMPACT_INPUT_CLASS}
                          />
                        </div>
                        <div className="space-y-1 sm:col-span-2">
                          <label className="block text-xs text-gray-500 uppercase tracking-wide">
                            Authorization URL
                          </label>
                          <input
                            type="text"
                            value={settings.agent_oidc_authorization_url ?? ""}
                            onChange={(e) => update("agent_oidc_authorization_url", e.target.value)}
                            className={COMPACT_INPUT_CLASS}
                          />
                        </div>
                        <div className="space-y-1 sm:col-span-2">
                          <label className="block text-xs text-gray-500 uppercase tracking-wide">Redirect URL</label>
                          <input
                            type="text"
                            value={settings.agent_oidc_redirect_url ?? ""}
                            onChange={(e) => update("agent_oidc_redirect_url", e.target.value)}
                            className={COMPACT_INPUT_CLASS}
                          />
                        </div>
                        <div className="space-y-1 sm:col-span-2">
                          <label className="block text-xs text-gray-500 uppercase tracking-wide">
                            Browser-visible IdP base URL
                          </label>
                          <input
                            type="text"
                            placeholder="http://localhost:9020"
                            value={settings.agent_oidc_public_base_url ?? ""}
                            onChange={(e) => update("agent_oidc_public_base_url", e.target.value)}
                            className={COMPACT_INPUT_CLASS}
                          />
                        </div>
                        <div className="space-y-1">
                          <label className="block text-xs text-gray-500 uppercase tracking-wide">Client ID</label>
                          <input
                            type="text"
                            value={settings.agent_oidc_client_id ?? ""}
                            onChange={(e) => update("agent_oidc_client_id", e.target.value)}
                            className={COMPACT_INPUT_CLASS}
                          />
                        </div>
                        <div className="space-y-1">
                          <label className="block text-xs text-gray-500 uppercase tracking-wide">
                            Client Secret
                          </label>
                          <input
                            type="password"
                            placeholder={
                              settings.agent_oidc_client_secret_set
                                ? `Configured: ${settings.agent_oidc_client_secret_masked ?? "(hidden)"}`
                                : "Optional for device flow"
                            }
                            value={settings.agent_oidc_client_secret ?? ""}
                            onChange={(e) => update("agent_oidc_client_secret", e.target.value)}
                            className={COMPACT_INPUT_CLASS}
                          />
                        </div>
                        <div className="space-y-1">
                          <label className="block text-xs text-gray-500 uppercase tracking-wide">Audience</label>
                          <input
                            type="text"
                            value={settings.agent_oidc_audience ?? ""}
                            onChange={(e) => update("agent_oidc_audience", e.target.value)}
                            className={COMPACT_INPUT_CLASS}
                          />
                        </div>
                        <div className="space-y-1">
                          <label className="block text-xs text-gray-500 uppercase tracking-wide">Scope</label>
                          <input
                            type="text"
                            value={settings.agent_oidc_scope ?? ""}
                            onChange={(e) => update("agent_oidc_scope", e.target.value)}
                            className={COMPACT_INPUT_CLASS}
                          />
                        </div>
                        <div className="space-y-1 sm:col-span-2">
                          <label className="block text-xs text-gray-500 uppercase tracking-wide">
                            Static token (break-glass)
                          </label>
                          <input
                            type="password"
                            placeholder={
                              settings.agent_oidc_token_set
                                ? `Configured: ${settings.agent_oidc_token_masked ?? "(hidden)"}`
                                : "Optional — takes precedence over OIDC flows"
                            }
                            value={settings.agent_oidc_token ?? ""}
                            onChange={(e) => update("agent_oidc_token", e.target.value)}
                            className={COMPACT_INPUT_CLASS}
                          />
                        </div>
                      </div>
                    </details>
                  </section>
                </>
              )}

              {/* TAB 4: INTEGRATIONS */}
              {activeTab === "integrations" && (
                <div className="space-y-4">
                  <details className="glass rounded-xl p-5" open={Boolean(settings.opencode_server_url)}>
                    <summary className="flex cursor-pointer items-center justify-between text-sm font-semibold text-gray-200">
                      <span className="flex items-center gap-2">
                        <Terminal size={15} className="text-accent-purple" />
                        OpenCode Agent
                      </span>
                      <span className="text-xs font-normal text-gray-400">
                        {settings.opencode_server_url ? settings.opencode_server_url : "Not configured"}
                      </span>
                    </summary>
                    <div className="mt-4 space-y-4 border-t border-dark-600 pt-4">
                      <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                        <div className="space-y-1">
                          <label className="block text-xs text-gray-500 uppercase tracking-wide">
                            OpenCode Server URL
                          </label>
                          <input
                            type="text"
                            placeholder="http://opencode:54321"
                            value={settings.opencode_server_url ?? ""}
                            onChange={(e) => update("opencode_server_url", e.target.value)}
                            onBlur={() => refreshModels()}
                            className={COMPACT_INPUT_CLASS}
                          />
                        </div>
                        <div className="space-y-1">
                          <label className="block text-xs text-gray-500 uppercase tracking-wide">
                            OpenCode API Key
                          </label>
                          <input
                            type="password"
                            placeholder={
                              settings.opencode_api_key_set
                                ? `Configured: ${settings.opencode_api_key_masked ?? "(hidden)"}`
                                : "Paste OpenCode API key"
                            }
                            value={settings.opencode_api_key ?? ""}
                            onChange={(e) => update("opencode_api_key", e.target.value)}
                            className={COMPACT_INPUT_CLASS}
                          />
                        </div>
                      </div>

                      <div className="flex items-center justify-between">
                        <p className="text-xs text-gray-500">
                          {loadingModels
                            ? "Discovering models…"
                            : models?.opencode.models.length
                              ? `${models.opencode.models.length} models discovered`
                              : "No models discovered"}
                        </p>
                        <button
                          type="button"
                          onClick={refreshModels}
                          disabled={loadingModels}
                          className="flex items-center gap-1 text-xs text-accent-blue hover:text-blue-400 disabled:opacity-50"
                        >
                          <RefreshCw size={12} className={loadingModels ? "animate-spin" : ""} />
                          Refresh
                        </button>
                      </div>

                      <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                        <div className="space-y-1">
                          <label className="block text-xs text-gray-500 uppercase tracking-wide">
                            Provider ID
                          </label>
                          <select
                            value={settings.opencode_provider_id ?? "anthropic"}
                            onChange={(e) => update("opencode_provider_id", e.target.value)}
                            className={COMPACT_INPUT_CLASS}
                          >
                            {(models?.known_providers ?? []).map((p) => (
                              <option key={p.id} value={p.id}>
                                {p.name}
                              </option>
                            ))}
                            {models?.opencode.providers
                              .filter((p) => !(models?.known_providers ?? []).some((kp) => kp.id === p.id))
                              .map((p) => (
                                <option key={p.id} value={p.id}>
                                  {p.name} (discovered)
                                </option>
                              ))}
                          </select>
                        </div>
                        <div className="space-y-1">
                          <label className="block text-xs text-gray-500 uppercase tracking-wide">
                            Model ID
                          </label>
                          <select
                            value={settings.opencode_model ?? ""}
                            onChange={(e) => update("opencode_model", e.target.value)}
                            className={COMPACT_INPUT_CLASS}
                          >
                            <option value="">(server default)</option>
                            {models?.opencode.models.map((m) => (
                              <option key={`${m.provider_id}/${m.model_id}`} value={m.model_id}>
                                {m.display_name}
                              </option>
                            ))}
                          </select>
                        </div>
                      </div>

                      <div className="space-y-1">
                        <label className="block text-xs text-gray-500 uppercase tracking-wide">
                          OpenCode System Prompt (optional)
                        </label>
                        <textarea
                          rows={3}
                          value={settings.opencode_system_prompt ?? ""}
                          onChange={(e) => update("opencode_system_prompt", e.target.value)}
                          className="w-full rounded-lg bg-dark-800 border border-dark-600 p-3 text-xs text-gray-200 focus:outline-none focus:border-accent-blue resize-y font-mono"
                        />
                      </div>
                    </div>
                  </details>

                  <details className="glass rounded-xl p-5" open={Boolean(settings.gemini_api_key_set)}>
                    <summary className="flex cursor-pointer items-center justify-between text-sm font-semibold text-gray-200">
                      <span className="flex items-center gap-2">
                        <KeyRound size={15} className="text-accent-blue" />
                        Gemini Image Generation (Imagen)
                      </span>
                      <span className="text-xs font-normal text-gray-400">
                        {settings.gemini_api_key_set ? "Configured" : "Not configured"}
                      </span>
                    </summary>
                    <div className="mt-4 space-y-3 border-t border-dark-600 pt-4">
                      <div className="space-y-1">
                        <label className="block text-xs text-gray-500 uppercase tracking-wide">
                          Gemini API Key
                        </label>
                        <input
                          type="password"
                          placeholder={
                            settings.gemini_api_key_set
                              ? `Configured: ${settings.gemini_api_key_masked ?? "(hidden)"}`
                              : "Paste your Gemini API key"
                          }
                          value={settings.gemini_api_key ?? ""}
                          onChange={(e) => update("gemini_api_key", e.target.value)}
                          className={COMPACT_INPUT_CLASS}
                        />
                      </div>

                      <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
                        <div className="space-y-1">
                          <label className="block text-xs text-gray-500 uppercase tracking-wide">
                            Imagen Model
                          </label>
                          <input
                            type="text"
                            value={settings.gemini_image_model ?? "imagen-3.0-generate-002"}
                            onChange={(e) => update("gemini_image_model", e.target.value)}
                            className={COMPACT_INPUT_CLASS}
                          />
                        </div>
                        <div className="space-y-1">
                          <label className="block text-xs text-gray-500 uppercase tracking-wide">
                            Aspect Ratio
                          </label>
                          <select
                            value={settings.gemini_image_aspect_ratio ?? "16:9"}
                            onChange={(e) => update("gemini_image_aspect_ratio", e.target.value)}
                            className={COMPACT_INPUT_CLASS}
                          >
                            {["1:1", "3:4", "4:3", "9:16", "16:9"].map((ratio) => (
                              <option key={ratio} value={ratio}>
                                {ratio}
                              </option>
                            ))}
                          </select>
                        </div>
                        <div className="space-y-1">
                          <label className="block text-xs text-gray-500 uppercase tracking-wide">
                            Default Count
                          </label>
                          <input
                            type="number"
                            min={1}
                            max={4}
                            value={settings.gemini_image_count ?? 1}
                            onChange={(e) =>
                              update(
                                "gemini_image_count",
                                Math.max(1, Math.min(4, parseInt(e.target.value || "1", 10)))
                              )
                            }
                            className={COMPACT_INPUT_CLASS}
                          />
                        </div>
                      </div>
                    </div>
                  </details>
                </div>
              )}
            </>
          )}
        </div>
      </div>
    </div>
  );
}
