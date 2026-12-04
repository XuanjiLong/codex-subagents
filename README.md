# Codex Subagents

A toggleable Antigravity plugin and universal Agent Skill (`SKILL.md`) that lets your primary AI agent act as the **orchestrator** (communicating with you, deciding, planning, and verifying) while delegating downstream execution to role-specialized subagents (`investigate`, `code`, `review`).

- **On Google Antigravity (Dual-Backend)**: Automatically routes Gemini roles to Antigravity's native subagents (`invoke_subagent` / `send_message`) and Codex catalog models to **Codex CLI** via `codex_worker.py`—mix and match freely per role within the same session.
- **On Any Other Host Agent** (Claude Code, Cursor, Codex CLI, Windsurf, OpenCode, etc.): Uses **Codex CLI** via `codex_worker.py` to dispatch, monitor, resume, and fork role-specialized Codex subagents.

## Prerequisites

- **Python 3.10+**
- **Codex CLI** (`codex` installed and authenticated; required for Codex-backed roles)
- Default presets reference specific Codex model slugs (`cursor/grok-4.7@500k`, `gpt-6.1-terra`, `gpt-6.2-sol`). Run `codex_worker.py models` to inspect your own local Codex catalog and advertised speed tiers—at session start, the orchestrator automatically confirms models with you so you can keep defaults, pick models from your local catalog, or (on Antigravity) switch roles to native Gemini.

## Installation

### 1. Google Antigravity (Global Plugin, Recommended)

```bash
mkdir -p ~/.gemini/config/plugins
git clone https://github.com/XuanjiLong/codex-subagents.git ~/.gemini/config/plugins/codex-subagents
```

- Update anytime: `git -C ~/.gemini/config/plugins/codex-subagents pull`
- Enable or disable live (no restart needed) from Antigravity's **Customizations** page.

### 2. Universal Agent Skills (`npx skills add`)

Works across Claude Code, Cursor, Codex CLI, Gemini CLI, Windsurf, OpenCode, and Antigravity:

```bash
npx skills add XuanjiLong/codex-subagents
```

### 3. Claude Code / Cursor / Manual Skill Install

Copy or clone `skills/codex-subagents` into your agent's skills directory (and optionally include `rules/AGENTS.md` in your `CLAUDE.md` or `AGENTS.md` for full orchestration policy):

```bash
# Claude Code global skill
mkdir -p ~/.claude/skills
git clone https://github.com/XuanjiLong/codex-subagents.git /tmp/codex-subagents-src \
  && cp -R /tmp/codex-subagents-src/skills/codex-subagents ~/.claude/skills/codex-subagents \
  && rm -rf /tmp/codex-subagents-src

# Or project-local skill (Cursor / Codex / universal .agents/)
mkdir -p .agents/skills
# copy skills/codex-subagents into .agents/skills/codex-subagents
```

### 4. Project-Scoped Antigravity Plugin

Place the repository under `<repo>/.agents/plugins/codex-subagents/` to share the full plugin (rules + skill + script) with your team via Git.

## Roles & Defaults

Before dispatching the first subagent in a conversation, the agent checks `codex_worker.py models` and confirms the model assignment and eligible Fast-mode toggles with you:

| Role | Default (Codex CLI) | Native Gemini Mapping (Antigravity) | Default Sandbox / Watchdogs |
| :--- | :--- | :--- | :--- |
| `investigate` | `cursor/grok-4.7@500k` (`high`) | `invoke_subagent(TypeName="research")` | `danger-full-access` / idle `180s`, cmd `600s`, wall-clock unlimited |
| `code` | `gpt-6.1-terra` (`max`) | `invoke_subagent(TypeName="self")` | `danger-full-access` / idle `300s`, cmd `600s`, wall-clock unlimited |
| `review` | `gpt-6.2-sol` (`high`) | `invoke_subagent(TypeName="research")` (or read-only `"self"`) | `danger-full-access` / idle `180s`, cmd `600s`, wall-clock unlimited |

## Key Capabilities

- **Hybrid Dual-Backend Routing**: Mix native Gemini and Codex CLI models freely per role within the same session (e.g., Gemini `flash` for investigation, `gpt-6.1-terra max` for coding, `gpt-6.2-sol high` for review).
- **Session-Start Confirmation & Health Check (`models`)**: Verifies `codex` binary, local gateway reachability, default preset availability, advertised speed tiers (`fast` / `ultrafast`), and native Gemini tiers.
- **Per-Role Fast Mode (`--fast` / `--service-tier`)**: Opt in to Codex Fast mode per role or per task without modifying global `config.toml`; `resume`/`fork` automatically preserves the session's speed tier via the local ledger.
- **Workspace-Write Networking for `code` & DSN Redaction**: Enables `workspace-write` network/localhost sockets by default for `code` (so local test servers and DB integration tests work out of the box while keeping the filesystem locked to the workspace; `--no-network` disables it; `investigate`/`review` stay strictly `read-only` + offline), and automatically redacts URI-embedded DB passwords (`scheme://user:<REDACTED>@host`).
- **Live Progress Streaming & Truncation-Proof Summary**: Real-time timestamped stderr stream for Codex tasks, plus clean `RESPONSE_FILE` (under `~/.codex/subagent-outputs/`) and trailing `=== CODEX_WORKER_SUMMARY ===` footer.
- **State-Aware Watchdogs**: Distinguishes `idle_timeout`, `cmd_timeout`, `unresumable_session`, `quota_limit`, and `max_duration_timeout`, cleanly terminating the process group.
- **Adaptive Review with Orchestrator Triage**: Automatically reviews substantive edits, then requires the orchestrator to vet every review finding for real reachability and ROI—filtering out over-defensive or low-value suggestions before deciding whether to rework.
- **Crash-Safe Session Ledger & Resume-First Recovery (`sessions`)**: Records every Codex subagent thread immediately on startup (not only at exit), aggregates unique threads with `--role` / `--label` filtering, flags mid-run killed tasks as `interrupted (resumable)`, and preserves model, effort, Fast tier, and `--network` on `resume`.

## CLI Quick Reference

Invoke `scripts/codex_worker.py` relative to your installed skill path:

```bash
# Check Codex health, default presets, and local catalog + speed tiers
python3 <WORKER> models

# Recall recent or interrupted threads for a repo
python3 <WORKER> sessions --cwd /path/to/repo --role code --limit 10

# Start a new coding/investigation/review subagent
python3 <WORKER> run --role code --cwd /path/to/repo --prompt-file brief.md [--fast] [--no-network] [--worktree] [--label plan-task1]

# Resume an existing or interrupted subagent session (inherits role/model/effort/tier/network from ledger)
python3 <WORKER> resume --session <SESSION_ID> --cwd /path/to/repo --prompt-file followup.md

# Fork a session to explore an alternative approach
python3 <WORKER> fork --session <SESSION_ID> --cwd /path/to/repo --prompt-file fork-brief.md
```

## License

MIT — see [LICENSE](./LICENSE).
