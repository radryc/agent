---
name: skill-builder
description: "Use when the user wants to create, edit, or validate a new SKILL.md file, custom subagent, or persona with specific tools and LLM assignment."
mode: inline
---

# Skill Builder Playbook

Follow this workflow when helping the user design and save a `SKILL.md`:

1. Call `list_llm_profiles()` to see available LLM profiles (`local`, `fallback`, `provider:<name>`).
2. Clarify or infer:
   - `name`: lowercase slug (`^[a-z0-9][a-z0-9_-]{0,47}$`)
   - `mode`: `inline` (playbook), `subagent` (delegated specialist), or `persona` (top-level selectable agent)
   - `llm_profile` & optional `model` override
   - `tools`: minimal least-privilege list of tools
   - `mutating`: `false` unless the agent must write files or run shell commands
   - `allow_spawn`: `true` only for coordinator roles (like `lead`)
3. Draft the `SKILL.md` with YAML frontmatter and clear markdown instructions.
4. Call `skill_validate(content=...)` and fix any errors or warnings.
5. Call `skill_write(...)` (with user approval unless auto-approve is enabled) to save and hot-reload the skill.
