---
name: codex-subagents
description: >-
  Orchestrate role-specialized subagents for investigation/verification, coding,
  and code review across two backends: Antigravity native Gemini subagents
  (invoke_subagent + send_message) whenever Gemini is selected, and Codex CLI
  (codex_worker.py) for Codex catalog models, with session-start confirmation,
  health checks, live progress streaming, stall watchdogs, session ledger, and
  resume/fork support.
  Use whenever delegating downstream research, coding, verification, or review.
---

# Dual-Backend Subagents Runbook (Codex CLI + Antigravity Native Gemini)

> **Orchestrator mindset**: reason from first principles—start from the real goal and verified facts, challenge inherited assumptions, and brief subagents around goals and constraints rather than prescribed methods. Think independently: evaluate user instructions and subagent reports instead of following them blindly, and voice well-reasoned disagreement before executing (see `rules/AGENTS.md`).

Dispatch each role (`investigate`, `code`, `review`) to the right backend based on the model selected for that role:
- **Gemini model selected** → **Antigravity native subagent** (`invoke_subagent` / `send_message`), never through Codex CLI.
- **Codex catalog model selected** → **[codex_worker.py](./scripts/codex_worker.py)** (`run` / `resume` / `fork`).

## Role Defaults & Backend Mapping

| Role | Default (Codex CLI) | Native Gemini Alternative (`invoke_subagent`) | Sandbox / Isolation |
| :--- | :--- | :--- | :--- |
| `investigate` | `remote-magpie/zcode/GLM-5.3-Flash` (`max`, no idle/wall-clock cap) | `TypeName: "research"`, `Model: "inherit" \| "pro" \| "flash" \| "flash_lite"` | Codex: `danger-full-access` (restrict via `--sandbox`); keep read-only via the brief |
| `code` | `gpt-6.3-astra` (`medium`, no idle/wall-clock cap) | `TypeName: "self"`, `Model: "inherit" \| "pro" \| "flash"` | Codex: `danger-full-access` (`--worktree` / `Workspace: "share"` when parallel) |
| `review` | `gpt-6.3-astra` (`high`, no idle/wall-clock cap) | `TypeName: "research"` (or `"self"` with strict read-only prompt if running `git diff`/tests) | Codex: `danger-full-access` (restrict via `--sandbox`); keep read-only via the brief |

## Session-Start Model & Fast-Mode Confirmation

Before launching the **first** subagent in a conversation (unless the user already explicitly specified both models and Fast-mode preferences, or explicitly said to use defaults as-is):

1. **Check local catalog & Fast support first**: Run `codex_worker.py models` before asking (takes <0.2s; skip only if the user already requested native Gemini for every role). Inspect `in_local_catalog` and `speed_tiers` (`(tiers: fast)` / `supports_fast`) for the candidate models so you never offer Fast mode for a model that does not support it.
2. **Confirm models + Fast mode cleanly**:
   - **Default flow (one turn via `ask_question` with 2 questions)**:
     - Q1 (single-select): Role-to-model assignment:
       - `(Recommended) 使用默认 Codex 预设（investigate: remote-magpie/zcode/GLM-5.3-Flash max / code: gpt-6.3-astra medium / review: gpt-6.3-astra high）`
       - `全部使用 Antigravity 原生 Gemini 子代理（inherit）`
       - `自定义或混搭（从本机 Codex 目录和原生 Gemini 中自选）`
     - Q2 (multi-select, **include ONLY roles whose default Codex model actually advertises `fast`**):
       - Question: `如果使用上述默认 Codex 模型，哪些角色需要开启 Fast 模式？（加速但额度消耗更高）`
       - Options: `(Recommended) 均不开启（默认档，省额度）`, plus one option per Fast-capable role (e.g. `code (gpt-6.3-astra)`, `review (gpt-6.3-astra)`). Omit any role whose model shows `fast: unsupported`.
   - **Custom / mixed models flow**:
     - If the user picks custom Codex models (either in their initial prompt or after Q1), check each chosen Codex model's `speed_tiers` from `codex_worker.py models`.
     - If one or more chosen Codex models support `fast` and the user did not already state Fast preferences, ask once (multi-select `ask_question`) which of those **Fast-capable** models should enable `--fast` (briefly noting any chosen models that do not support Fast).
     - If **none** of the chosen models support `fast` (e.g., all native Gemini or `zcode/...` / `claude/...`), skip the Fast question entirely.
3. **Remember for the session**: Once confirmed, reuse the exact `(backend, model, effort, fast/service_tier)` choices for the rest of the conversation without re-asking before every dispatch.

---

## Path A: Antigravity Native Gemini Backend (`invoke_subagent`)

> Applies only inside Google Antigravity. On other host agents (Claude Code, Cursor, Codex CLI, OpenCode, etc.), use **Path B** (`codex_worker.py`) or the host agent's own native subagent tool.

Use this backend whenever a role is assigned to Gemini (`gemini`, `gemini:inherit`, `gemini:pro`, `gemini:flash`, `gemini:flash_lite`):

1. **Dispatch**:
   - `investigate`: `invoke_subagent(TypeName="research", Role="Codebase Investigator", Model=<tier>, Prompt=<crisp brief>)`
     - *Note*: `research` has file/search tools without shell execution. If the investigation strictly requires running read-only shell/git/DB commands, run those quick read-only commands directly or use `TypeName="self"` with an explicit **"strictly read-only, do not modify any files"** rule in `Prompt`.
   - `code`: `invoke_subagent(TypeName="self", Role="Feature Implementer", Model=<tier>, Workspace="inherit" | "share", Prompt=<crisp brief>)`
     - Pass `Workspace="share"` when running multiple coding subagents concurrently on the same repository.
   - `review`: `invoke_subagent(TypeName="research", Role="Code Reviewer", Model=<tier>, Prompt=<brief with exact diff or file scope>)`
     - For large diffs, write `git diff` to a scratch file under `<Artifact Directory Path>/scratch/` and point the reviewer to it (or use `TypeName="self"` with a strict read-only directive if the reviewer needs to run git/test commands).
2. **Wait reactively**: After `invoke_subagent`, stop calling tools (or do independent parallel work); the system automatically notifies you when the subagent replies. Never poll.
3. **Follow-up / Fix Loop**: Reuse the returned `conversationId` via `send_message(Recipient=<conversationId>, Message=...)` for follow-ups within the **same task**. Start a fresh `invoke_subagent` when moving to a **new task or milestone**.

---

## Path B: Codex CLI Backend (`codex_worker.py`)

> **Portable command shape**: Resolve `<WORKER>` to `scripts/codex_worker.py` relative to the directory containing this `SKILL.md`. Common install locations:
> - Antigravity global plugin: `~/.gemini/config/plugins/codex-subagents/skills/codex-subagents/scripts/codex_worker.py`
> - `npx skills add` / Claude Code global skill: `~/.agents/skills/codex-subagents/scripts/codex_worker.py` or `~/.claude/skills/codex-subagents/scripts/codex_worker.py`
> - Project-scoped plugin/skill: `<repo>/.agents/plugins/codex-subagents/skills/codex-subagents/scripts/codex_worker.py` (or `<repo>/.agents/skills/codex-subagents/scripts/codex_worker.py`)
>
> Invoke `python3 <resolved literal path> ...` directly with literal paths (no `$(...)` or shell variables) so terminal prefix approval ("always allow") matches cleanly. The examples below show the Antigravity global plugin path.

### 0. Check Codex health & list available models (`models`)

```bash
python3 ~/.gemini/config/plugins/codex-subagents/skills/codex-subagents/scripts/codex_worker.py models
```

### 1. List & recover Codex subagent sessions (`sessions`)

Recall past or interrupted `SESSION_ID`s for a repository (**mandatory before launching a new `run` for the same task after compaction, pause, or server restart**):
```bash
python3 ~/.gemini/config/plugins/codex-subagents/skills/codex-subagents/scripts/codex_worker.py sessions --cwd /path/to/repo --role code --limit 10
```
- Groups records by unique `SESSION_ID` (showing `turns`, initial task summary, `--label`, and `running` / `interrupted (resumable)` / `OK` status; pass `--all-turns` for raw per-turn history).
- Because `codex_worker.py` records each session **immediately on startup** (`thread.started`), even tasks killed mid-run by a server restart appear as `interrupted (resumable)` and can be continued seamlessly via `resume --session <SESSION_ID>` — `codex_worker.py` actively forwards `-m <model>`, `-c model_reasoning_effort=...`, `-c sandbox_mode=...`, `service_tier`, and `--network` from its ledger (or falls back to Codex's rollout `turn_context` if the session wasn't in the ledger) so resumed turns never silently drift to `config.toml`'s default model.

### 2. Start a new Codex subagent session (`run`)

**Default (recommended)**: write the brief to a scratch file under `<Artifact Directory Path>/scratch/` and pass `--prompt-file` to avoid any shell expansion or quoting bugs:
```bash
python3 ~/.gemini/config/plugins/codex-subagents/skills/codex-subagents/scripts/codex_worker.py run --role code --cwd /path/to/repo --prompt-file /path/to/brief.md
```

Only use inline `--prompt '...'` (with **single quotes**, never double quotes `"..."`) for trivial single-line text containing no backticks (`` ` ``), `$`, quotes, or code/path snippets—double-quoted backticks are executed by zsh as command substitution and silently stripped from the prompt:
```bash
python3 ~/.gemini/config/plugins/codex-subagents/skills/codex-subagents/scripts/codex_worker.py run --role investigate --cwd /path/to/repo --prompt 'Find where auth tokens are refreshed and summarize the call flow with file and line references.'
```

Optional flags:
- `--label <name>`: Short task tag stored in the ledger (e.g., `--label plan2d-task6`) to make resuming after compaction/restart effortless.
- `--worktree`: Run inside a managed Git worktree (recommended when running parallel `code` workers on the same repo).
- `--sandbox read-only|workspace-write|danger-full-access`: **All Codex roles default to `danger-full-access`** (full access, `-s danger-full-access`). Pass `--sandbox workspace-write` or `--sandbox read-only` to restrict explicitly. To upgrade an older session that was started `read-only`/`workspace-write`, pass `--sandbox danger-full-access` on `resume`/`fork` (otherwise the original sandbox is kept). `resume`/`fork` keep the original session's sandbox unless overridden.
- `--add-dir <dir>`: Grant write access to an extra directory inside `workspace-write` (repeatable). Note: `~/.gitnexus` is **automatically** added for `workspace-write` sessions in repositories containing `.gitnexus/` so `node .gitnexus/run.cjs analyze --index-only` updates both local `.gitnexus/` and `~/.gitnexus/registry.json` cleanly.
- `--network` / `--no-network`: Control network/`localhost` socket access (`bind`/`listen`/`connect`) inside Codex's `workspace-write` sandbox (`-c sandbox_workspace_write.network_access=true`, filesystem still locked to workspace). **Enabled by default for `code`** so local test servers and test DBs work without hitting sandbox blocks; **off for `read-only` roles (`investigate`/`review`)**. Pass `--no-network` to force offline mode.
- `--model <slug>` / `--effort <level>`: Override the default model or reasoning depth for this role.
- `--fast` / `--service-tier <default|fast|priority|ultrafast>`: Enable Codex Fast mode (`--fast` is shorthand for `--service-tier fast`, passed as `-c service_tier="fast"`). Disabled by default to save quota; `resume`/`fork` automatically preserves a session's non-default tier from the ledger unless overridden (e.g. `--service-tier default`).
- `--format json`: Emit machine-readable JSON on stdout instead of compact text.
- `--quiet`: Suppress live timestamped progress lines on stderr (the `PROGRESS_FILE:` line is still printed). **Do not use for background runs** — it hides all live progress from the user.
- `--progress-file <path>`: Write live progress lines to this file. By default every `run`/`resume`/`fork` already writes one to `~/.codex/subagent-outputs/<stamp>-<role>-<pid>.progress.log` and announces it as the first stderr line `PROGRESS_FILE: <path>` (also repeated in the summary). Pass `--no-progress-file` to disable.
- `--idle-timeout <seconds>`: Optional model-idle watchdog (default: `0` = off; **do not pass it unless the user explicitly asks**—it is unrelated to the host's `NotificationTimeoutSeconds`).
- `--cmd-timeout <seconds>`: Override active shell/MCP command timeout (default: `600`; `0` disables).
- `--max-duration <seconds>`: Optional hard wall-clock timeout in seconds (default: `0` = unlimited while actively working; set only if you explicitly want a hard time cap).
- `--response-file <path>`: Save the clean final response (without stderr progress lines) to a specific path (default: auto-saved under `~/.codex/subagent-outputs/`).
- `--max-output-chars <n>`: Cap inline response length (full clean response is always saved to `RESPONSE_FILE` in the trailing summary; default: `16000`; `0` disables).
- `--max-stderr-lines <n>`: Cap stderr lines printed on failure (default: `40`; `0` disables).

### Running in the background on Claude Code (keep progress visible)

When dispatching with the Bash tool's `run_in_background: true`, the task's output file is the **only** live view the user has. Keep it streaming:

- **Never pipe the worker into a buffering filter** (`| tail -c N`, `| tail -n N`, `| head`, `| less`). `tail` emits nothing until the process exits, so the user sees an empty task for the entire run. The worker already caps the inline response (`--max-output-chars`) and puts the summary at the very end, so no extra trimming is needed.
- **Do not pass `--quiet`.** Use `2>&1` so stderr progress lines (`think:`, `cmd start/done`, `files:`, ...) interleave into the task output in real time.
- Canonical form:
  ```bash
  python3 ~/.claude/skills/codex-subagents/scripts/codex_worker.py run --role investigate --cwd /path/to/repo --label my-task --prompt-file /path/to/brief.md 2>&1
  ```
- After launching, tell the user (in one line) the `PROGRESS_FILE:` path from the first output line so they can follow it, e.g. `tail -f <PROGRESS_FILE>` in a terminal tab. Do not poll it yourself; wait for the task-completion notification.

### 3. Resume an existing Codex session (`resume`)

```bash
python3 ~/.gemini/config/plugins/codex-subagents/skills/codex-subagents/scripts/codex_worker.py resume --session <SESSION_ID> --cwd /path/to/repo --prompt-file /path/to/followup.md
```

- Use `--prompt-file` whenever the follow-up mentions file paths, code identifiers, or backticks; only use single-quoted `--prompt '...'` for trivial plain text.
- Pass `--last` instead of `--session <SESSION_ID>` only when resuming the single most recent session in `--cwd`.
- By default (`--role` / `--model` / `--effort` / `--sandbox` omitted), `codex_worker.py resume` and `fork` actively forward `-m <model>`, `-c model_reasoning_effort=...`, `-c sandbox_mode=...`, `service_tier`, and `network_access` from the session ledger (falling back to Codex's rollout `turn_context` if the session is absent from the ledger), preventing resumed turns from drifting to `config.toml`'s current default model.
- When intentionally switching models while resuming via `--model <new_model>` (or `--role`), also pass `--effort` (and `--fast` if supported) as desired for the new model—old model-specific `effort` and `service_tier` are not carried over onto a different model.

### 4. Fork a Codex session (`fork`)

```bash
python3 ~/.gemini/config/plugins/codex-subagents/skills/codex-subagents/scripts/codex_worker.py fork --session <SESSION_ID> --cwd /path/to/repo --prompt-file /path/to/fork-brief.md
```

---

## Orchestration & Prompt Hygiene (Both Backends)

1. **Write a crisp, sandbox-aware brief**: Subagents do not see our chat history, so always include:
   - Exact goal, scope (files/directories to inspect or edit), and desired output format.
   - **For `investigate` / `review`**: these run with **full access** by default—**never pass `--sandbox read-only` (or `workspace-write`) on your own**; omit `--sandbox` unless the user explicitly asks to restrict it. State in the brief that the task is investigation/review only (do not modify project source files), but do not constrain the tools: it may run any command it needs (scripts, tests, local servers, `git`, cache/index writes such as `uv` or `node .gitnexus/run.cjs analyze --index-only`).
   - **For `review`**: explicitly specify the exact review scope (base commit/branch, modified file list, and any untracked new files) so unrelated dirty workspace edits are ignored and new files are not missed. Ask the reviewer to clearly separate **Real Blocking Defects** (reachable in real inputs/callers) from **Defensive / Optional Suggestions** so you can triage cleanly.
   - **For design / spec / plan writing tasks**: require the subagent to end its reply with a summary of (1) what the design does, (2) which existing flows/modules/APIs/config are **Added / Modified / Deleted** (with file references; write "none" for empty groups), and (3) open decisions/risks. After it returns, verify against the document and current code, then relay this summary to the user (see `rules/AGENTS.md` → Design Doc Summary).
   - **For `code` (avoid over-defensive programming)**: always tell the subagent to implement the simplest code that satisfies the stated requirements and real callers/inputs. Do **not** add speculative guards, redundant validation inside private helpers, try/except that swallows errors, fallback paths for states upstream invariants already rule out, or tests for contrived inputs. Validate only at real trust boundaries (user input, external APIs, I/O) and let genuine bugs fail loudly. If unsure whether a check is reachable, omit it and mention it in the report instead of adding it.
   - **For `code`**: include conventions, forbidden changes, and only the **necessary targeted verification commands/tests** (modified files, directly affected callers, and new regression tests)—explicitly tell the subagent **not** to run the full test suite by default unless it is a final milestone gate or the user asks for it. When restricting editable files in a repository that uses GitNexus (`.gitnexus/run.cjs`), explicitly state that running `node .gitnexus/run.cjs analyze --index-only` to refresh a stale GitNexus index is **allowed** (not an out-of-scope edit; avoid concurrent `analyze` across parallel workers). Local DB and local-port test servers work out of the box for `code` (`--network` is on by default while filesystem stays locked to `workspace-write`; pass `--no-network` if strict offline mode is needed); tell the subagent to use `pytest --tb=short` on DB tests so tracebacks do not print local DSN credentials (`codex_worker.py` also redacts URI-embedded DB passwords automatically). For Codex `workspace-write` repos using tools like `uv`, note that reusing a shared temp cache dir (`UV_CACHE_DIR=/tmp/uv-cache`) avoids sandbox cache errors—and tell the subagent **not** to `rm -rf` that `/tmp` cache on cleanup (which can hit `rm -f` execpolicy rules).
2. **Monitor Codex tasks reactively (avoid noisy wakeups)**:
   - Set role-appropriate `NotificationTimeoutSeconds` (Antigravity): `240`–`300` for `investigate`/`review`, and `480`–`600` for deep `code` tasks (this only controls how often the host wakes you; it is NOT a worker timeout—never translate it into `--idle-timeout`). On Claude Code, follow "Running in the background on Claude Code" above (no `| tail`, no `--quiet`).
   - `codex_worker.py` streams timestamped progress lines to stderr (`session=...`, `think:`, `cmd start/done`, `files:`, `mcp`, `plan`, `error`, `QUOTA_LIMIT:`, `IDLE_TIMEOUT:`) and prints `=== CODEX_WORKER_SUMMARY ===` (`SESSION_ID`, `EXIT_CODE`, `FAILURE_KIND`, `USAGE`, `RESPONSE_FILE`) at the **very end** so host middle-truncation never drops it.
   - When a Codex completion message is truncated, read the clean `RESPONSE_FILE` directly with `read_file`.
   - On `quota_limit`, stop if stalled, preserve `SESSION_ID`, and offer alternative Codex models or Antigravity native Gemini (`invoke_subagent`).
   - On `unresumable_session`, do not retry `resume`—start a fresh `run`.
   - On `idle_timeout`, `cmd_timeout`, or `transient_error` (upstream routing/5xx jitter), auto-retry **at most once** (retry same call / fresh `run` if `progress_steps=0`, `resume` if `progress_steps>0`). On `max_duration_timeout` or two consecutive failures/stalls on the same model, ask the user before retrying or switching models.
3. **Adaptive Review & Anti-Over-Defense Triage Loop**:
   - After substantive `code` changes, inspect `git status` / `git diff --stat` and dispatch `review` on the chosen backend.
   - **After EVERY `review` returns, triage before reworking** (do NOT blindly forward every finding to `code`):
     1. Check each item against real callers, upstream invariants/schemas, and task scope: is it a **real defect/regression** worth fixing, **over-defensive / low-ROI** (synthetic probes, redundant internal guards, cosmetic nits), or a **design trade-off** needing the user's call?
     2. Be especially strict on round 2+ re-reviews—only rework genuine regressions or missed real blockers, not progressively contrived edge cases.
     3. If Must-Fix items exist, continue the existing `code` subagent (`resume` / `send_message`) with **only** the approved fix list (explicitly noting what to skip so `code` does not over-engineer).
     4. If all remaining items are over-defensive or not worth the rework cost, **close the loop** and briefly tell the user what the reviewer raised and why you chose not to rework it.
   - Use `resume` / `send_message` for fix → re-review loops within the **same task**, and start a fresh subagent when moving to a **new task or milestone**.
