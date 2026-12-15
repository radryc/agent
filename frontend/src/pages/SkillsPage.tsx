import { useEffect, useState } from "react";
import { api } from "../api/client";
import {
  Wrench,
  Sparkles,
  Save,
  Trash2,
  Play,
  CheckCircle2,
  AlertTriangle,
  Plus,
  Lock,
} from "lucide-react";

type SkillMode = "inline" | "subagent" | "persona";

interface SkillSummary {
  name: string;
  description: string;
  mode: SkillMode;
  llm_profile: string;
  model: string;
  temperature: number;
  max_rounds: number;
  tools: string[];
  mutating: boolean;
  allow_spawn: boolean;
  source_dir: string;
  readonly: boolean;
}

const PRESETS: Record<
  string,
  {
    label: string;
    name: string;
    description: string;
    mode: SkillMode;
    tools: string[];
    mutating: boolean;
    allow_spawn: boolean;
    body: string;
  }
> = {
  lead: {
    label: "Lead Coordinator",
    name: "lead",
    description: "Plans tasks, delegates to developer and reviewer, and iterates until approved",
    mode: "subagent",
    tools: ["spawn_subagent", "spawn_subagents", "local_read", "local_grep", "web_search"],
    mutating: false,
    allow_spawn: true,
    body: "# Lead Coordinator\n\n1. Break the user goal into small, verifiable steps.\n2. Delegate implementation to `developer`.\n3. Send the resulting diff to `reviewer` for independent review.\n4. Summarize final status and verification results.",
  },
  developer: {
    label: "Developer",
    name: "developer",
    description: "Implements surgical code changes and runs verification tests",
    mode: "subagent",
    tools: ["local_list", "local_read", "local_edit", "local_write", "local_grep", "shell_exec"],
    mutating: true,
    allow_spawn: false,
    body: "# Developer\n\n1. Inspect surrounding code with `local_read` / `local_grep` before editing.\n2. Make minimal, well-tested changes.\n3. Run unit tests and return a concise diff summary.",
  },
  reviewer: {
    label: "Code Reviewer",
    name: "reviewer",
    description: "Independent read-only code reviewer checking correctness, edge cases, and security",
    mode: "subagent",
    tools: ["local_list", "local_read", "local_grep", "web_fetch"],
    mutating: false,
    allow_spawn: false,
    body: "# Code Reviewer\n\nReview the changed files strictly for bugs, edge cases, and security issues.\nReturn either `APPROVE` or `CHANGES_REQUESTED` with concrete file:line notes.",
  },
  researcher: {
    label: "Web Researcher",
    name: "web-researcher",
    description: "Multi-source web search and structured synthesis with citations",
    mode: "subagent",
    tools: ["web_search", "web_fetch", "open_url"],
    mutating: false,
    allow_spawn: false,
    body: "# Web Researcher\n\nSearch multiple sources, fetch primary documentation, and synthesize a concise answer with inline URL citations.",
  },
};

function buildMarkdown(fields: {
  name: string;
  description: string;
  mode: SkillMode;
  llm_profile: string;
  model: string;
  temperature: number;
  max_rounds: number;
  tools: string[];
  mutating: boolean;
  allow_spawn: boolean;
  body: string;
}): string {
  const lines = [
    "---",
    `name: ${fields.name.trim().toLowerCase()}`,
    `description: ${JSON.stringify(fields.description.trim())}`,
    `mode: ${fields.mode}`,
  ];
  if (fields.llm_profile.trim()) lines.push(`llm_profile: ${fields.llm_profile.trim()}`);
  if (fields.model.trim()) lines.push(`model: ${fields.model.trim()}`);
  lines.push(`temperature: ${fields.temperature}`);
  lines.push(`max_rounds: ${fields.max_rounds}`);
  if (fields.tools.length > 0) {
    lines.push(`tools: [${fields.tools.map((t) => JSON.stringify(t)).join(", ")}]`);
  }
  lines.push(`mutating: ${fields.mutating ? "true" : "false"}`);
  lines.push(`allow_spawn: ${fields.allow_spawn ? "true" : "false"}`);
  lines.push("---", "", fields.body.trim(), "");
  return lines.join("\n");
}

export default function SkillsPage() {
  const [skills, setSkills] = useState<SkillSummary[]>([]);
  const [toolCatalog, setToolCatalog] = useState<
    Record<string, Array<{ name: string; description: string; mutating: boolean }>>
  >({});
  const [profiles, setProfiles] = useState<Array<{ id: string; label: string }>>([]);

  const [selectedName, setSelectedName] = useState<string | null>(null);
  const [readonly, setReadonly] = useState(false);

  // Form fields
  const [name, setName] = useState("custom-agent");
  const [description, setDescription] = useState("");
  const [mode, setMode] = useState<SkillMode>("subagent");
  const [llmProfile, setLlmProfile] = useState("");
  const [model, setModel] = useState("");
  const [temperature, setTemperature] = useState(0.2);
  const [maxRounds, setMaxRounds] = useState(8);
  const [selectedTools, setSelectedTools] = useState<string[]>(["web_search", "web_fetch"]);
  const [mutating, setMutating] = useState(false);
  const [allowSpawn, setAllowSpawn] = useState(false);
  const [body, setBody] = useState("# Instructions\n\nDescribe how this skill should operate.");
  const [rawMode, setRawMode] = useState(false);
  const [rawContent, setRawContent] = useState("");

  // AI Draft & Sandbox
  const [aiGoal, setAiGoal] = useState("");
  const [generating, setGenerating] = useState(false);
  const [validation, setValidation] = useState<{
    valid: boolean;
    errors: string[];
    warnings: string[];
  } | null>(null);
  const [statusMsg, setStatusMsg] = useState<string | null>(null);
  const [testPrompt, setTestPrompt] = useState("");
  const [testResult, setTestResult] = useState<string | null>(null);
  const [testing, setTesting] = useState(false);

  const loadAll = async () => {
    try {
      const [skRes, catRes, modRes] = await Promise.all([
        api.listSkills(),
        api.skillToolCatalog(),
        api.listModels().catch(() => null),
      ]);
      setSkills(skRes.skills);
      setToolCatalog(catRes.categories);
      if (modRes?.profiles) {
        setProfiles(modRes.profiles.map((p: { id: string; label: string }) => ({ id: p.id, label: p.label })));
      }
    } catch (err) {
      setStatusMsg(err instanceof Error ? err.message : "Failed to load skills");
    }
  };

  useEffect(() => {
    void loadAll();
  }, []);

  const currentMarkdown = rawMode
    ? rawContent
    : buildMarkdown({
        name,
        description,
        mode,
        llm_profile: llmProfile,
        model,
        temperature,
        max_rounds: maxRounds,
        tools: selectedTools,
        mutating,
        allow_spawn: allowSpawn,
        body,
      });

  const selectSkill = async (skillName: string) => {
    try {
      const detail = await api.getSkill(skillName);
      setSelectedName(detail.name);
      setReadonly(detail.readonly);
      setName(detail.name);
      setDescription(detail.description);
      setMode(detail.mode);
      setLlmProfile(detail.llm_profile || "");
      setModel(detail.model || "");
      setTemperature(detail.temperature ?? 0.2);
      setMaxRounds(detail.max_rounds ?? 8);
      setSelectedTools(detail.tools || []);
      setMutating(Boolean(detail.mutating));
      setAllowSpawn(Boolean(detail.allow_spawn));
      setBody(detail.body || "");
      setRawContent(detail.raw || "");
      setValidation(null);
      setStatusMsg(null);
    } catch (err) {
      setStatusMsg(err instanceof Error ? err.message : "Failed to load skill");
    }
  };

  const applyPreset = (key: string) => {
    const p = PRESETS[key];
    if (!p) return;
    setSelectedName(null);
    setReadonly(false);
    setName(p.name);
    setDescription(p.description);
    setMode(p.mode);
    setSelectedTools(p.tools);
    setMutating(p.mutating);
    setAllowSpawn(p.allow_spawn);
    setBody(p.body);
    setRawMode(false);
    setStatusMsg(`Loaded '${p.label}' template`);
  };

  const handleGenerate = async () => {
    if (!aiGoal.trim()) return;
    setGenerating(true);
    setStatusMsg(null);
    try {
      const res = await api.generateSkill({
        goal: aiGoal.trim(),
        mode,
        llm_profile: llmProfile,
        model,
        include_tools: selectedTools,
      });
      setRawContent(res.content);
      setRawMode(true);
      setValidation(res.validation);
      setReadonly(false);
      setStatusMsg("Draft generated — review and click Save.");
    } catch (err) {
      setStatusMsg(err instanceof Error ? err.message : "Generation failed");
    } finally {
      setGenerating(false);
    }
  };

  const handleValidate = async () => {
    try {
      const res = await api.validateSkill(currentMarkdown);
      setValidation(res);
    } catch (err) {
      setStatusMsg(err instanceof Error ? err.message : "Validation failed");
    }
  };

  const handleSave = async () => {
    setStatusMsg(null);
    try {
      const saved = await api.saveSkill(name.trim().toLowerCase(), currentMarkdown);
      setSelectedName(saved.name);
      setReadonly(saved.readonly);
      setStatusMsg(`Saved and hot-reloaded '${saved.name}'.`);
      await loadAll();
    } catch (err) {
      setStatusMsg(err instanceof Error ? err.message : "Save failed");
    }
  };

  const handleDelete = async (target: string) => {
    try {
      await api.deleteSkill(target);
      setStatusMsg(`Deleted '${target}'.`);
      if (selectedName === target) setSelectedName(null);
      await loadAll();
    } catch (err) {
      setStatusMsg(err instanceof Error ? err.message : "Delete failed");
    }
  };

  const handleTest = async () => {
    if (!selectedName || !testPrompt.trim()) return;
    setTesting(true);
    setTestResult(null);
    try {
      const res = await api.testSkill(selectedName, {
        prompt: testPrompt.trim(),
        llm_profile: llmProfile,
        model,
      });
      setTestResult(JSON.stringify(res, null, 2));
    } catch (err) {
      setTestResult(err instanceof Error ? err.message : "Test failed");
    } finally {
      setTesting(false);
    }
  };

  const toggleTool = (tname: string) => {
    setSelectedTools((prev) =>
      prev.includes(tname) ? prev.filter((x) => x !== tname) : [...prev, tname]
    );
  };

  return (
    <div className="h-full overflow-y-auto bg-dark-900 p-4 sm:p-6">
      <div className="mx-auto max-w-7xl space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <p className="s-eyebrow flex items-center gap-2">
              <Wrench size={14} /> Skill Builder
            </p>
            <h1 className="s-title">Skills, Subagents &amp; LLM Routing</h1>
            <p className="s-subtitle">
              Create, validate, and test reusable SKILL.md files — assign dedicated LLMs and tools per agent.
            </p>
          </div>
          <div className="flex flex-wrap gap-2">
            {Object.entries(PRESETS).map(([k, p]) => (
              <button
                key={k}
                onClick={() => applyPreset(k)}
                className="rounded-lg border border-dark-600 bg-dark-800 px-2.5 py-1.5 text-xs text-gray-300 hover:bg-dark-700"
              >
                <Plus size={12} className="inline mr-1" />
                {p.label}
              </button>
            ))}
          </div>
        </div>

        {/* AI Draft Generator Bar */}
        <div className="flex flex-wrap gap-2 rounded-xl border border-dark-600 bg-dark-800 p-3">
          <input
            value={aiGoal}
            onChange={(e) => setAiGoal(e.target.value)}
            placeholder="Describe the skill or subagent you want (e.g. 'Strict Go security reviewer on Claude')..."
            className="flex-1 min-w-[240px] rounded-lg border border-dark-600 bg-dark-900 px-3 py-2 text-sm text-gray-100 placeholder-gray-500"
          />
          <button
            onClick={handleGenerate}
            disabled={generating || !aiGoal.trim()}
            className="flex items-center gap-1.5 rounded-lg bg-emerald-600 px-3 py-2 text-xs font-medium text-white hover:bg-emerald-500 disabled:opacity-50"
          >
            <Sparkles size={14} />
            {generating ? "Generating..." : "AI Draft"}
          </button>
        </div>

        {statusMsg && (
          <div className="rounded-lg border border-dark-600 bg-dark-800 px-3 py-2 text-xs text-gray-200">
            {statusMsg}
          </div>
        )}

        <div className="grid grid-cols-1 lg:grid-cols-12 gap-4">
          {/* Left: Skill Library */}
          <div className="lg:col-span-4 rounded-xl border border-dark-600 bg-dark-800 p-3 space-y-2">
            <h2 className="text-xs font-semibold uppercase tracking-wider text-gray-400">
              Skill Library ({skills.length})
            </h2>
            <div className="space-y-1.5 max-h-[600px] overflow-y-auto">
              {skills.map((s) => (
                <button
                  key={s.name}
                  onClick={() => selectSkill(s.name)}
                  className={`w-full text-left rounded-lg border p-2.5 transition-colors ${
                    selectedName === s.name
                      ? "border-emerald-500/40 bg-emerald-500/10"
                      : "border-dark-600 bg-dark-900/50 hover:bg-dark-700"
                  }`}
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-sm font-medium text-gray-100 truncate">{s.name}</span>
                    <div className="flex items-center gap-1">
                      {s.readonly && <Lock size={11} className="text-gray-500" />}
                      <span className="rounded bg-dark-700 px-1.5 py-0.5 text-[10px] text-gray-300">
                        {s.mode}
                      </span>
                    </div>
                  </div>
                  <p className="text-xs text-gray-500 line-clamp-2 mt-1">{s.description}</p>
                  {(s.llm_profile || s.model) && (
                    <p className="text-[10px] text-emerald-400 mt-1">
                      LLM: {s.llm_profile || "default"}
                      {s.model ? ` / ${s.model}` : ""}
                    </p>
                  )}
                </button>
              ))}
            </div>
          </div>

          {/* Right: Editor & Sandbox */}
          <div className="lg:col-span-8 rounded-xl border border-dark-600 bg-dark-800 p-4 space-y-4">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <button
                  onClick={() => {
                    if (rawMode) {
                      setRawMode(false);
                    } else {
                      setRawContent(currentMarkdown);
                      setRawMode(true);
                    }
                  }}
                  className="rounded-lg border border-dark-600 bg-dark-900 px-2.5 py-1 text-xs text-gray-300"
                >
                  {rawMode ? "Switch to Guided Form" : "Switch to Raw SKILL.md"}
                </button>
                <button
                  onClick={handleValidate}
                  className="rounded-lg border border-dark-600 bg-dark-900 px-2.5 py-1 text-xs text-gray-300 hover:bg-dark-700"
                >
                  Validate
                </button>
              </div>
              <div className="flex items-center gap-2">
                {!readonly && selectedName && (
                  <button
                    onClick={() => handleDelete(selectedName)}
                    className="flex items-center gap-1 rounded-lg border border-red-500/30 bg-red-500/10 px-2.5 py-1.5 text-xs text-red-300 hover:bg-red-500/20"
                  >
                    <Trash2 size={12} /> Delete
                  </button>
                )}
                <button
                  onClick={handleSave}
                  disabled={readonly || !name.trim()}
                  className="flex items-center gap-1 rounded-lg bg-accent-blue px-3 py-1.5 text-xs font-medium text-white hover:opacity-90 disabled:opacity-50"
                >
                  <Save size={12} /> Save SKILL.md
                </button>
              </div>
            </div>

            {validation && (
              <div
                className={`rounded-lg border p-2.5 text-xs ${
                  validation.valid
                    ? "border-emerald-500/30 bg-emerald-500/10 text-emerald-300"
                    : "border-red-500/30 bg-red-500/10 text-red-300"
                }`}
              >
                <div className="flex items-center gap-1.5 font-medium">
                  {validation.valid ? <CheckCircle2 size={14} /> : <AlertTriangle size={14} />}
                  {validation.valid ? "Valid SKILL.md" : "Validation Errors"}
                </div>
                {validation.errors.map((e, i) => (
                  <p key={i} className="mt-1">• {e}</p>
                ))}
                {validation.warnings.map((w, i) => (
                  <p key={i} className="mt-1 text-amber-300">⚠ {w}</p>
                ))}
              </div>
            )}

            {rawMode ? (
              <textarea
                value={rawContent}
                onChange={(e) => setRawContent(e.target.value)}
                rows={18}
                className="w-full rounded-lg border border-dark-600 bg-dark-900 p-3 font-mono text-xs text-gray-100"
              />
            ) : (
              <div className="space-y-3">
                <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
                  <div>
                    <label className="block text-[11px] text-gray-400 mb-1">Name slug</label>
                    <input
                      value={name}
                      onChange={(e) => setName(e.target.value)}
                      className="w-full rounded-lg border border-dark-600 bg-dark-900 px-2.5 py-1.5 text-sm text-gray-100"
                    />
                  </div>
                  <div>
                    <label className="block text-[11px] text-gray-400 mb-1">Mode</label>
                    <select
                      value={mode}
                      onChange={(e) => setMode(e.target.value as SkillMode)}
                      className="w-full rounded-lg border border-dark-600 bg-dark-900 px-2.5 py-1.5 text-sm text-gray-100"
                    >
                      <option value="subagent">subagent</option>
                      <option value="persona">persona</option>
                      <option value="inline">inline</option>
                    </select>
                  </div>
                  <div>
                    <label className="block text-[11px] text-gray-400 mb-1">LLM Profile</label>
                    <select
                      value={llmProfile}
                      onChange={(e) => setLlmProfile(e.target.value)}
                      className="w-full rounded-lg border border-dark-600 bg-dark-900 px-2.5 py-1.5 text-sm text-gray-100"
                    >
                      <option value="">(inherit default)</option>
                      {profiles.map((p) => (
                        <option key={p.id} value={p.id}>
                          {p.id} — {p.label}
                        </option>
                      ))}
                    </select>
                  </div>
                </div>

                <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
                  <div className="sm:col-span-2">
                    <label className="block text-[11px] text-gray-400 mb-1">Description</label>
                    <input
                      value={description}
                      onChange={(e) => setDescription(e.target.value)}
                      className="w-full rounded-lg border border-dark-600 bg-dark-900 px-2.5 py-1.5 text-sm text-gray-100"
                    />
                  </div>
                  <div>
                    <label className="block text-[11px] text-gray-400 mb-1">Model Override</label>
                    <input
                      value={model}
                      onChange={(e) => setModel(e.target.value)}
                      placeholder="optional model id"
                      className="w-full rounded-lg border border-dark-600 bg-dark-900 px-2.5 py-1.5 text-sm text-gray-100"
                    />
                  </div>
                </div>

                <div className="flex flex-wrap items-center gap-4 text-xs text-gray-300">
                  <label className="flex items-center gap-1.5">
                    <input
                      type="checkbox"
                      checked={mutating}
                      onChange={(e) => setMutating(e.target.checked)}
                    />
                    Allow mutating tools
                  </label>
                  <label className="flex items-center gap-1.5">
                    <input
                      type="checkbox"
                      checked={allowSpawn}
                      onChange={(e) => setAllowSpawn(e.target.checked)}
                    />
                    Allow spawning child subagents (coordinator)
                  </label>
                  <label className="flex items-center gap-1.5">
                    Max rounds:
                    <input
                      type="number"
                      min={1}
                      max={30}
                      value={maxRounds}
                      onChange={(e) => setMaxRounds(Number(e.target.value) || 8)}
                      className="w-16 rounded border border-dark-600 bg-dark-900 px-1.5 py-0.5 text-xs"
                    />
                  </label>
                </div>

                {/* Tool Picker */}
                <div>
                  <label className="block text-[11px] text-gray-400 mb-1">Allowed Tools</label>
                  <div className="max-h-36 overflow-y-auto rounded-lg border border-dark-600 bg-dark-900 p-2 space-y-2">
                    {Object.entries(toolCatalog).map(([cat, list]) => (
                      <div key={cat}>
                        <div className="text-[10px] uppercase text-gray-500 mb-1">{cat}</div>
                        <div className="flex flex-wrap gap-1.5">
                          {list.map((t) => {
                            const active = selectedTools.includes(t.name);
                            return (
                              <button
                                key={t.name}
                                type="button"
                                onClick={() => toggleTool(t.name)}
                                title={t.description}
                                className={`rounded px-2 py-0.5 text-[11px] border ${
                                  active
                                    ? "border-emerald-500/40 bg-emerald-500/20 text-emerald-200"
                                    : "border-dark-600 bg-dark-800 text-gray-400 hover:text-gray-200"
                                }`}
                              >
                                {t.name}
                              </button>
                            );
                          })}
                        </div>
                      </div>
                    ))}
                  </div>
                </div>

                <div>
                  <label className="block text-[11px] text-gray-400 mb-1">Instructions (Markdown)</label>
                  <textarea
                    value={body}
                    onChange={(e) => setBody(e.target.value)}
                    rows={8}
                    className="w-full rounded-lg border border-dark-600 bg-dark-900 p-2.5 font-mono text-xs text-gray-100"
                  />
                </div>
              </div>
            )}

            {/* Test Sandbox */}
            {selectedName && (
              <div className="border-t border-dark-600 pt-3 space-y-2">
                <div className="text-xs font-medium text-gray-300">Test Sandbox (Dry-Run)</div>
                <div className="flex gap-2">
                  <input
                    value={testPrompt}
                    onChange={(e) => setTestPrompt(e.target.value)}
                    placeholder={`Send a sample prompt to '${selectedName}'...`}
                    className="flex-1 rounded-lg border border-dark-600 bg-dark-900 px-3 py-1.5 text-xs text-gray-100"
                  />
                  <button
                    onClick={handleTest}
                    disabled={testing || !testPrompt.trim()}
                    className="flex items-center gap-1 rounded-lg border border-dark-600 bg-dark-700 px-3 py-1.5 text-xs text-gray-100 hover:bg-dark-600 disabled:opacity-50"
                  >
                    <Play size={12} /> {testing ? "Running..." : "Test"}
                  </button>
                </div>
                {testResult && (
                  <pre className="max-h-48 overflow-auto rounded-lg border border-dark-600 bg-dark-900 p-2.5 text-[11px] text-gray-200">
                    {testResult}
                  </pre>
                )}
              </div>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}
