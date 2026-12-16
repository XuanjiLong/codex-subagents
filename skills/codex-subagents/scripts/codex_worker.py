#!/usr/bin/env python3
"""Helper wrapper for invoking role-specialized Codex CLI subagents.

Supports:
  - models:   Inspect Codex health, role defaults availability, and local model catalog
  - sessions: List recent Codex subagent runs from the local session ledger
  - run:      Start a new `codex exec` session using a role preset
  - resume:   Continue an existing Codex session by SESSION_ID (or --last)
  - fork:     Fork an existing Codex session into a new thread

Streams compact, timestamped progress updates to stderr in real time so
background task monitors (e.g. `manage_task status`) can inspect live progress
while keeping stdout clean for the final text or JSON summary.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import urlparse

# All Codex roles default to full access; pass --sandbox read-only|workspace-write to restrict explicitly.
DEFAULT_SANDBOX = "danger-full-access"

ROLE_PRESETS: dict[str, dict[str, Any]] = {
    "investigate": {
        "model": "zcode/GLM-5.3-Flash",
        "effort": "max",
        "sandbox": DEFAULT_SANDBOX,
        "network": False,
    },
    "code": {
        "model": "gpt-6.3-astra",
        "effort": "medium",
        "sandbox": DEFAULT_SANDBOX,
        "network": True,
    },
    "review": {
        "model": "gpt-6.3-astra",
        "effort": "high",
        "sandbox": DEFAULT_SANDBOX,
        "network": False,
    },
}

QUOTA_LIMIT_RE = re.compile(
    r"(?i)(\b429\b|too many requests|rate[_\s-]?limit|usage[_\s-]?limit|quota|"
    r"insufficient[_\s-]?(quota|balance|credits?)|credit balance|billing|"
    r"limit reached|exceeded.*limit|exhausted|额度|限流|配额|超出.*上限)"
)

UNRESUMABLE_SESSION_RE = re.compile(
    r"(?i)(cannot resume|thread/resume failed|multi-agent v2 sub-agent|"
    r"code -32600|session not found|thread not found)"
)

TRANSIENT_ERROR_RE = re.compile(
    r"(?i)(workspace routing discovery failed|HTTP 50[0234]|"
    r"50[234]\s+(bad gateway|service unavailable|gateway timeout)|"
    r"Reconnecting\.\.\.\s*5/5|upstream connect error|connection reset by peer|"
    r"transport channel closed.*HTTP 50[0234])"
)

DSN_CREDENTIAL_RE = re.compile(
    r"((?:postgres(?:ql)?(?:\+[a-zA-Z0-9_]+)?|mysql(?:\+[a-zA-Z0-9_]+)?|"
    r"rediss?|mongodb(?:\+srv)?|amqps?)://[^:\s/@]+:)([^@\s/'\"]+)(@)"
)

DEEP_EFFORTS = {"xhigh", "max", "ultra", "persistent"}
VALID_SANDBOX_MODES = {"read-only", "workspace-write", "danger-full-access"}
DEFAULT_IDLE_TIMEOUT_STANDARD = 180
DEFAULT_IDLE_TIMEOUT_DEEP = 300
DEFAULT_CMD_TIMEOUT = 600
DEFAULT_MAX_DURATION = 0
DEFAULT_MAX_OUTPUT_CHARS = 16000
DEFAULT_MAX_STDERR_LINES = 40
OUTPUT_RETENTION_DAYS = 14
OUTPUT_RETENTION_MAX_FILES = 200


def resolve_codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME", "~/.codex")).expanduser().resolve()


def resolve_history_path() -> Path:
    override = os.environ.get("CODEX_SUBAGENTS_HISTORY")
    if override:
        return Path(override).expanduser().resolve()
    return resolve_codex_home() / ".codex-subagents-history.jsonl"


def resolve_outputs_dir() -> Path:
    override = os.environ.get("CODEX_SUBAGENTS_OUTPUT_DIR")
    if override:
        return Path(override).expanduser().resolve()
    return resolve_codex_home() / "subagent-outputs"


def load_history(limit: int | None = None) -> list[dict[str, Any]]:
    path = resolve_history_path()
    if not path.exists():
        return []
    entries: list[dict[str, Any]] = []
    try:
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            raw = raw.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
                if isinstance(obj, dict):
                    entries.append(obj)
            except json.JSONDecodeError:
                continue
    except OSError:
        return []
    if limit is not None and limit > 0:
        return entries[-limit:]
    return entries


def append_history(entry: dict[str, Any]) -> None:
    path = resolve_history_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fp:
            fp.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


def is_pid_alive(pid: int | None) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def lookup_rollout_meta(session_id: str | None) -> dict[str, Any] | None:
    if not session_id or "/" in session_id or "\\" in session_id or ".." in session_id:
        return None
    sessions_dir = resolve_codex_home() / "sessions"
    if not sessions_dir.is_dir():
        return None
    try:
        candidates = sorted(
            (p for p in sessions_dir.rglob(f"*{session_id}.jsonl") if p.is_file()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return None
    if not candidates:
        return None

    for rollout_path in candidates:
        extracted: dict[str, Any] = {}
        try:
            with rollout_path.open("r", encoding="utf-8", errors="replace") as fp:
                for raw in fp:
                    line = raw.strip()
                    if not line or '"turn_context"' not in line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(obj, dict) or obj.get("type") != "turn_context":
                        continue
                    payload = obj.get("payload")
                    if not isinstance(payload, dict):
                        continue
                    for key in ("model", "effort", "service_tier", "cwd"):
                        val = payload.get(key)
                        if isinstance(val, str) and val:
                            extracted[key] = val
                    sp = payload.get("sandbox_policy")
                    if isinstance(sp, dict):
                        sp_type = sp.get("type")
                        if isinstance(sp_type, str) and sp_type in VALID_SANDBOX_MODES:
                            extracted["sandbox"] = sp_type
                        sp_net = sp.get("network_access")
                        if isinstance(sp_net, bool):
                            extracted["network_access"] = sp_net
        except OSError:
            continue
        if extracted:
            extracted["_sources"] = {k: "rollout" for k in extracted}
            return extracted
    return None


def lookup_session_meta(session_id: str | None) -> dict[str, Any] | None:
    if not session_id:
        return None
    merged: dict[str, Any] = {}
    sources: dict[str, str] = {}
    found = False
    for entry in load_history():
        if entry.get("session_id") != session_id:
            continue
        found = True
        for k in ("role", "model", "effort", "service_tier", "sandbox", "network_access", "network_explicit", "label", "cwd"):
            if entry.get(k) is not None:
                merged[k] = entry[k]
                sources[k] = "ledger"

    missing_core = any(merged.get(k) is None for k in ("model", "effort", "sandbox", "service_tier"))
    if missing_core:
        rollout_meta = lookup_rollout_meta(session_id)
        if rollout_meta:
            found = True
            for k, v in rollout_meta.items():
                if k == "_sources":
                    continue
                if merged.get(k) is None and v is not None:
                    merged[k] = v
                    sources[k] = "rollout"

    if not found:
        return None
    merged["_sources"] = sources
    return merged


def lookup_last_session_meta(cwd: Path) -> dict[str, Any] | None:
    target = str(cwd)
    last_sid: str | None = None
    for entry in load_history():
        if entry.get("cwd") == target and isinstance(entry.get("session_id"), str) and entry["session_id"]:
            last_sid = entry["session_id"]
    return lookup_session_meta(last_sid) if last_sid else None


def resolve_idle_timeout(
    explicit: int | None,
    effort: str | None,
    command: str,
    prev_meta: dict[str, Any] | None = None,
) -> int:
    if explicit is not None:
        return max(0, explicit)
    effective_effort = effort or (prev_meta.get("effort") if prev_meta else None)
    if effective_effort and str(effective_effort).lower() in DEEP_EFFORTS:
        return DEFAULT_IDLE_TIMEOUT_DEEP
    if effective_effort is None and command in ("resume", "fork"):
        return DEFAULT_IDLE_TIMEOUT_DEEP
    return DEFAULT_IDLE_TIMEOUT_STANDARD


def resolve_max_duration(
    explicit: int | None,
    role: str | None = None,
    effort: str | None = None,
    command: str = "run",
    prev_meta: dict[str, Any] | None = None,
) -> int:
    if explicit is not None:
        return max(0, explicit)
    return DEFAULT_MAX_DURATION


def terminate_process_group(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    try:
        pgid = os.getpgid(proc.pid)
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.terminate()
        except OSError:
            return
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        try:
            pgid = os.getpgid(proc.pid)
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.kill()
            except OSError:
                pass


def is_quota_limit_text(text: str) -> bool:
    return bool(QUOTA_LIMIT_RE.search(text))


def is_unresumable_session_text(text: str) -> bool:
    return bool(UNRESUMABLE_SESSION_RE.search(text))


def is_transient_error_text(text: str) -> bool:
    return bool(TRANSIENT_ERROR_RE.search(text))


def redact_secrets(text: str) -> str:
    if not text or "://" not in text:
        return text
    return DSN_CREDENTIAL_RE.sub(r"\1<REDACTED>\3", text)


def now_hms() -> str:
    return datetime.now().strftime("%H:%M:%S")


def compact(text: str, limit: int = 120) -> str:
    one_line = " ".join(text.strip().split())
    if len(one_line) <= limit:
        return one_line
    return one_line[: limit - 1] + "…"


def truncate_stderr(lines: list[str], max_lines: int) -> str:
    cleaned = [ln.rstrip("\r\n") for ln in lines if ln.strip()]
    if not cleaned:
        return ""
    if max_lines <= 0 or len(cleaned) <= max_lines:
        return "\n".join(cleaned)
    head_n = min(10, max(1, max_lines // 3))
    tail_n = max(1, max_lines - head_n)
    omitted = len(cleaned) - head_n - tail_n
    return "\n".join(
        cleaned[:head_n]
        + [f"... [omitted {omitted} stderr lines] ..."]
        + cleaned[-tail_n:]
    )


def prune_outputs_dir(
    out_dir: Path,
    max_age_days: int = OUTPUT_RETENTION_DAYS,
    max_files: int = OUTPUT_RETENTION_MAX_FILES,
) -> None:
    try:
        files = sorted(
            (p for p in out_dir.iterdir() if p.is_file() and p.name.endswith((".md", ".progress.log"))),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return
    cutoff = time.time() - max_age_days * 86400
    for idx, path in enumerate(files):
        try:
            if idx >= max_files or path.stat().st_mtime < cutoff:
                path.unlink(missing_ok=True)
        except OSError:
            continue


def save_clean_response(
    message: str,
    explicit_path: str | None,
    role: str | None,
    session_id: str | None,
) -> str | None:
    if not message:
        return None
    if explicit_path:
        target = Path(explicit_path).expanduser().resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(message, encoding="utf-8")
        return str(target)
    out_dir = resolve_outputs_dir()
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        role_tag = re.sub(r"[^a-zA-Z0-9_-]", "", role or "run") or "run"
        sid_tag = re.sub(r"[^a-zA-Z0-9_-]", "", (session_id or "nosid")[:12]) or "nosid"
        target = out_dir / f"{stamp}-{role_tag}-{sid_tag}-{os.getpid()}.md"
        target.write_text(message, encoding="utf-8")
        prune_outputs_dir(out_dir)
        return str(target)
    except OSError:
        with tempfile.NamedTemporaryFile(
            prefix="codex-response-",
            suffix=".md",
            mode="w",
            encoding="utf-8",
            delete=False,
        ) as fp:
            fp.write(message)
            return fp.name


def default_progress_path(role: str | None) -> Path | None:
    """Auto-create a per-run live progress log so hosts that only show output on exit can still be watched."""
    try:
        out_dir = resolve_outputs_dir()
        out_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        role_tag = re.sub(r"[^a-zA-Z0-9_-]", "", role or "run") or "run"
        return out_dir / f"{stamp}-{role_tag}-{os.getpid()}.progress.log"
    except OSError:
        return None


def cap_output_message(message: str, max_chars: int, response_file: str | None) -> str:
    """Return message inline, or a clean head+tail excerpt pointing at response_file if over max_chars."""
    if max_chars <= 0 or len(message) <= max_chars:
        return message
    head_len = max(200, int(max_chars * 0.6))
    tail_len = max(200, max_chars - head_len)
    omitted = len(message) - head_len - tail_len
    ref = f"; full clean response saved to {response_file}" if response_file else ""
    return (
        f"{message[:head_len]}\n\n"
        f"... [truncated {omitted} chars{ref}] ...\n\n"
        f"{message[-tail_len:]}"
    )


def is_git_repo(cwd: Path) -> bool:
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--is-inside-work-tree"],
            cwd=str(cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=5,
        )
        return res.returncode == 0 and res.stdout.strip() == "true"
    except Exception:
        return False


def load_prompt(args: argparse.Namespace) -> str:
    if args.prompt_file:
        return Path(args.prompt_file).read_text(encoding="utf-8")
    if args.prompt is not None:
        if args.prompt == "-":
            return sys.stdin.read()
        return args.prompt
    if not sys.stdin.isatty():
        return sys.stdin.read()
    raise SystemExit("Error: provide --prompt, --prompt-file, or pipe prompt via stdin.")


class ProgressEmitter:
    def __init__(self, enabled: bool, progress_file: Path | None) -> None:
        self.enabled = enabled
        self._lock = threading.Lock()
        self._fp: TextIO | None = None
        if progress_file is not None:
            progress_file.parent.mkdir(parents=True, exist_ok=True)
            self._fp = progress_file.open("a", encoding="utf-8")

    def emit(self, message: str) -> None:
        line = f"[{now_hms()}] {redact_secrets(message)}"
        with self._lock:
            if self.enabled:
                print(line, file=sys.stderr, flush=True)
            if self._fp is not None:
                self._fp.write(line + "\n")
                self._fp.flush()

    def close(self) -> None:
        with self._lock:
            if self._fp is not None:
                self._fp.close()
                self._fp = None


def extract_item_text(item: dict[str, Any]) -> str:
    text = item.get("text")
    if isinstance(text, str) and text.strip():
        return text
    content = item.get("content")
    if isinstance(content, list):
        parts = [
            p.get("text", "")
            for p in content
            if isinstance(p, dict) and isinstance(p.get("text"), str)
        ]
        return "\n".join(p for p in parts if p)
    return ""


def handle_event(
    evt: dict[str, Any],
    state: dict[str, Any],
    emitter: ProgressEmitter,
) -> None:
    evt_type = evt.get("type", "")
    with state["lock"]:
        state["last_activity_mono"] = time.monotonic()
        state["last_event_time"] = now_hms()

    if state["session_id"] is None:
        found: str | None = None
        for key in ("thread_id", "session_id", "conversation_id"):
            val = evt.get(key)
            if isinstance(val, str) and val:
                found = val
                break
        if found is None and isinstance(evt.get("thread"), dict):
            val = evt["thread"].get("id")
            if isinstance(val, str) and val:
                found = val
        if found:
            state["session_id"] = found
            emitter.emit(f"session={found}")
            on_sid = state.get("on_session_id")
            if callable(on_sid):
                on_sid(found)

    if evt_type in ("error", "turn.failed"):
        msg = evt.get("message") or (evt.get("error") or {}).get("message")
        if isinstance(msg, str) and msg:
            state["errors"].append(msg)
            if is_quota_limit_text(msg):
                with state["lock"]:
                    state["quota_hits"].append(msg)
                emitter.emit(f"QUOTA_LIMIT: {compact(msg, 160)}")
            else:
                emitter.emit(f"error: {compact(msg, 160)}")
        return

    if evt_type == "turn.completed":
        with state["lock"]:
            state["active_cmds"].clear()
        usage = evt.get("usage")
        if isinstance(usage, dict):
            state["usage"] = usage
            inp = usage.get("input_tokens")
            cached = usage.get("cached_input_tokens")
            out = usage.get("output_tokens")
            emitter.emit(f"turn done (in={inp}, cached={cached}, out={out})")
        else:
            emitter.emit("turn done")
        return

    item = evt.get("item")
    if not isinstance(item, dict):
        return

    item_type = item.get("type", "")
    item_id = str(item.get("id") or f"{item_type}:unnamed")

    if item_type == "reasoning" and evt_type == "item.completed":
        text = extract_item_text(item)
        if text:
            emitter.emit(f"think: {compact(text, 90)}")

    elif item_type == "command_execution":
        cmd_str = compact(str(item.get("command", "")), 100)
        if evt_type == "item.started":
            with state["lock"]:
                state["active_cmds"].add(item_id)
                state.setdefault("cmd_started_mono", {})[item_id] = time.monotonic()
            emitter.emit(f"cmd start: {cmd_str}")
        elif evt_type == "item.completed":
            with state["lock"]:
                state["active_cmds"].discard(item_id)
                state["completed_actions"] += 1
                started_at = state.setdefault("cmd_started_mono", {}).pop(item_id, None)
            ec = item.get("exit_code")
            dur = f", {time.monotonic() - started_at:.1f}s" if started_at is not None and (time.monotonic() - started_at) >= 1.0 else ""
            if ec == 0:
                emitter.emit(f"cmd done (exit=0{dur})")
            else:
                emitter.emit(f"cmd done (exit={ec}{dur}): {cmd_str}")

    elif item_type == "file_change" and evt_type == "item.completed":
        with state["lock"]:
            state["completed_actions"] += 1
        changes = item.get("changes")
        if isinstance(changes, list) and changes:
            summary = ", ".join(
                f"{c.get('kind', 'edit')}:{c.get('path', '?')}"
                for c in changes[:5]
                if isinstance(c, dict)
            )
            if len(changes) > 5:
                summary += f" (+{len(changes) - 5} more)"
            emitter.emit(f"files: {compact(summary, 140)}")
        else:
            emitter.emit("files: updated")

    elif item_type == "mcp_tool_call":
        server = item.get("server", "mcp")
        tool = item.get("tool", "?")
        status = item.get("status", evt_type)
        if evt_type == "item.started":
            with state["lock"]:
                state["active_cmds"].add(item_id)
        elif evt_type == "item.completed":
            with state["lock"]:
                state["active_cmds"].discard(item_id)
                state["completed_actions"] += 1
        emitter.emit(f"mcp {status}: {server}.{tool}")

    elif item_type == "web_search" and evt_type == "item.started":
        query = compact(str(item.get("query", "")), 100)
        emitter.emit(f"search: {query}")

    elif item_type == "todo_list" and evt_type in ("item.updated", "item.completed"):
        items = item.get("items")
        if isinstance(items, list):
            done = sum(1 for i in items if isinstance(i, dict) and i.get("completed"))
            emitter.emit(f"plan: {done}/{len(items)} completed")

    elif item_type in ("agent_message", "assistant_message", "message") and evt_type == "item.completed":
        text = extract_item_text(item)
        if text:
            state["last_agent_msg"] = text
            emitter.emit(f"reply: {compact(text, 100)}")


def resolve_service_tier(
    args: argparse.Namespace,
    prev_meta: dict[str, Any] | None = None,
    switching_model: bool = False,
) -> tuple[str | None, str | None]:
    """Return (service_tier, inherited_source)."""
    explicit = getattr(args, "service_tier", None)
    if explicit:
        return explicit, None
    if getattr(args, "fast", False):
        return "fast", None
    if args.command in ("resume", "fork") and prev_meta and not switching_model:
        prev_tier = prev_meta.get("service_tier")
        if isinstance(prev_tier, str) and prev_tier and prev_tier != "default":
            prev_sources = prev_meta.get("_sources") or {}
            return prev_tier, prev_sources.get("service_tier", "ledger")
    return None, None


def resolve_network_access(
    args: argparse.Namespace,
    effective_role: str | None,
    effective_sandbox: str | None,
    prev_meta: dict[str, Any] | None = None,
) -> tuple[bool, str | None]:
    """Return (network_access_enabled, inherited_source)."""
    explicit = getattr(args, "network", None)
    if explicit is not None:
        return bool(explicit), None
    if args.command in ("resume", "fork") and prev_meta:
        prev_sources = prev_meta.get("_sources") or {}
        if prev_meta.get("network_access") is True:
            return True, prev_sources.get("network_access", "ledger")
        if prev_meta.get("network_explicit") is True and prev_meta.get("network_access") is False:
            return False, prev_sources.get("network_access", "ledger")
    if effective_sandbox == "workspace-write" and effective_role and ROLE_PRESETS.get(effective_role, {}).get("network"):
        return True, None
    return False, None


def resolve_git_toplevel(cwd: Path) -> Path | None:
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=str(cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=5,
        )
        if res.returncode == 0 and res.stdout.strip():
            return Path(res.stdout.strip()).resolve()
    except Exception:
        pass
    return None


def detect_writable_roots(
    args: argparse.Namespace,
    cwd: Path,
    effective_sandbox: str | None,
) -> list[str]:
    """Return extra writable roots for workspace-write sessions (auto-allowing ~/.gitnexus for GitNexus repos)."""
    if effective_sandbox != "workspace-write":
        return []
    extras: list[str] = []
    for raw_dir in getattr(args, "add_dir", None) or []:
        resolved = str(Path(raw_dir).expanduser().resolve())
        if resolved not in extras:
            extras.append(resolved)

    # Auto-allow ~/.gitnexus so `node .gitnexus/run.cjs analyze --index-only` can update global registry.json cleanly
    home_gitnexus = (Path.home() / ".gitnexus").expanduser()
    repo_root = resolve_git_toplevel(cwd) or cwd
    if home_gitnexus.exists() and ((cwd / ".gitnexus").exists() or (repo_root / ".gitnexus").exists()):
        resolved_gn = str(home_gitnexus.resolve())
        if resolved_gn not in extras:
            extras.append(resolved_gn)

    if not extras:
        return []
    # Always include cwd defensively so primary workspace remains writable alongside extras
    roots = [str(cwd)]
    for item in extras:
        if item not in roots:
            roots.append(item)
    return roots


def build_command(
    args: argparse.Namespace,
    cwd: Path,
    out_file: Path,
    prev_meta: dict[str, Any] | None = None,
) -> tuple[list[str], dict[str, Any], dict[str, str | None]]:
    preset = ROLE_PRESETS[args.role] if getattr(args, "role", None) else {}
    prev_sources = (prev_meta.get("_sources") or {}) if prev_meta else {}
    is_inherit_cmd = args.command in ("resume", "fork")

    explicit_or_preset_model = args.model or preset.get("model")
    prev_model = prev_meta.get("model") if prev_meta else None
    switching_model = bool(
        is_inherit_cmd and explicit_or_preset_model and prev_model and explicit_or_preset_model != prev_model
    )

    if explicit_or_preset_model:
        model: str | None = explicit_or_preset_model
        model_source: str | None = None
    elif is_inherit_cmd and prev_model:
        model = prev_model
        model_source = prev_sources.get("model", "ledger")
    else:
        model = None
        model_source = None

    explicit_or_preset_effort = args.effort or preset.get("effort")
    if explicit_or_preset_effort:
        effort: str | None = explicit_or_preset_effort
        effort_source: str | None = None
    elif is_inherit_cmd and prev_meta and prev_meta.get("effort") and not switching_model:
        effort = prev_meta["effort"]
        effort_source = prev_sources.get("effort", "ledger")
    else:
        effort = None
        effort_source = None

    explicit_or_preset_sandbox = getattr(args, "sandbox", None) or preset.get("sandbox")
    if explicit_or_preset_sandbox:
        sandbox: str | None = explicit_or_preset_sandbox
        sandbox_source: str | None = None
    elif is_inherit_cmd and prev_meta and prev_meta.get("sandbox"):
        sandbox = prev_meta["sandbox"]
        sandbox_source = prev_sources.get("sandbox", "ledger")
    else:
        sandbox = None
        sandbox_source = None

    effective_role = getattr(args, "role", None) or (prev_meta.get("role") if prev_meta else None)
    effective_sandbox = sandbox
    service_tier, tier_source = resolve_service_tier(args, prev_meta, switching_model=switching_model)
    network_access, network_source = resolve_network_access(
        args, effective_role, effective_sandbox, prev_meta
    )
    writable_roots = detect_writable_roots(args, cwd, effective_sandbox)

    cmd: list[str] = ["codex", "exec"]

    if args.command == "run":
        cmd.extend(["-C", str(cwd)])
        if sandbox:
            cmd.extend(["-s", sandbox])
        if model:
            cmd.extend(["-m", model])
        if effort:
            cmd.extend(["-c", f'model_reasoning_effort="{effort}"'])
        if service_tier:
            cmd.extend(["-c", f'service_tier="{service_tier}"'])
        if network_access:
            cmd.extend(["-c", "sandbox_workspace_write.network_access=true"])
        elif getattr(args, "network", None) is False:
            cmd.extend(["-c", "sandbox_workspace_write.network_access=false"])
        if writable_roots:
            cmd.extend(["-c", f"sandbox_workspace_write.writable_roots={json.dumps(writable_roots)}"])
        if args.worktree:
            cmd.append("--worktree")
        if args.skip_git_repo_check or (not args.worktree and not is_git_repo(cwd)):
            cmd.append("--skip-git-repo-check")
        cmd.extend(["--json", "-o", str(out_file), "-"])

    elif args.command == "resume":
        cmd.append("resume")
        if model:
            cmd.extend(["-m", model])
        if effort:
            cmd.extend(["-c", f'model_reasoning_effort="{effort}"'])
        if service_tier:
            cmd.extend(["-c", f'service_tier="{service_tier}"'])
        if sandbox:
            cmd.extend(["-c", f'sandbox_mode="{sandbox}"'])
        if network_access:
            cmd.extend(["-c", "sandbox_workspace_write.network_access=true"])
        elif getattr(args, "network", None) is False:
            cmd.extend(["-c", "sandbox_workspace_write.network_access=false"])
        if writable_roots:
            cmd.extend(["-c", f"sandbox_workspace_write.writable_roots={json.dumps(writable_roots)}"])
        if args.worktree:
            cmd.append("--worktree")
        if args.skip_git_repo_check or (not args.worktree and not is_git_repo(cwd)):
            cmd.append("--skip-git-repo-check")
        cmd.extend(["--json", "-o", str(out_file)])
        if args.last:
            cmd.append("--last")
        else:
            cmd.append(args.session)
        cmd.append("-")

    elif args.command == "fork":
        cmd.append("fork")
        if model:
            cmd.extend(["-m", model])
        if effort:
            cmd.extend(["-c", f'model_reasoning_effort="{effort}"'])
        if service_tier:
            cmd.extend(["-c", f'service_tier="{service_tier}"'])
        if sandbox:
            cmd.extend(["-c", f'sandbox_mode="{sandbox}"'])
        if network_access:
            cmd.extend(["-c", "sandbox_workspace_write.network_access=true"])
        elif getattr(args, "network", None) is False:
            cmd.extend(["-c", "sandbox_workspace_write.network_access=false"])
        if writable_roots:
            cmd.extend(["-c", f"sandbox_workspace_write.writable_roots={json.dumps(writable_roots)}"])
        if args.worktree:
            cmd.append("--worktree")
        if args.skip_git_repo_check or (not args.worktree and not is_git_repo(cwd)):
            cmd.append("--skip-git-repo-check")
        cmd.extend(["--json", "-o", str(out_file), args.session, "-"])

    meta = {
        "command": args.command,
        "role": getattr(args, "role", None),
        "model": model,
        "effort": effort,
        "service_tier": service_tier,
        "sandbox": sandbox,
        "network_access": network_access,
        "writable_roots": writable_roots,
        "cwd": str(cwd),
    }
    sources = {
        "role": None if getattr(args, "role", None) else (prev_sources.get("role", "ledger") if prev_meta and prev_meta.get("role") else None),
        "model": model_source,
        "effort": effort_source,
        "sandbox": sandbox_source,
        "service_tier": tier_source,
        "network_access": network_source,
    }
    return cmd, meta, sources


def add_common_args(parser: argparse.ArgumentParser, role_required: bool) -> None:
    parser.add_argument(
        "--role",
        choices=sorted(ROLE_PRESETS.keys()),
        required=role_required,
        help="Role preset: investigate, code, or review",
    )
    parser.add_argument("--cwd", default=".", help="Working directory for the subagent")
    parser.add_argument("--model", help="Override preset model slug")
    parser.add_argument("--effort", help="Override preset reasoning effort")
    parser.add_argument(
        "--fast",
        action="store_true",
        help="Enable Codex Fast mode (shorthand for --service-tier fast)",
    )
    parser.add_argument(
        "--service-tier",
        choices=["default", "fast", "priority", "ultrafast"],
        default=None,
        help="Override Codex service_tier (e.g. fast, priority, ultrafast, default)",
    )
    parser.add_argument(
        "--sandbox",
        choices=["read-only", "workspace-write", "danger-full-access"],
        help=f"Override sandbox mode (default for all roles: {DEFAULT_SANDBOX})",
    )
    net_grp = parser.add_mutually_exclusive_group()
    net_grp.add_argument(
        "--network",
        dest="network",
        action="store_true",
        default=None,
        help="Allow network/localhost socket access inside workspace-write sandbox (default: ON for code, OFF for read-only roles)",
    )
    net_grp.add_argument(
        "--no-network",
        dest="network",
        action="store_false",
        help="Explicitly disable network access (turns off default networking for code or overrides ledger inheritance)",
    )
    parser.add_argument("--worktree", action="store_true", help="Run inside a managed Git worktree")
    parser.add_argument(
        "--add-dir",
        action="append",
        default=[],
        help="Additional writable directory inside workspace-write sandbox (repeatable; ~/.gitnexus is auto-added for GitNexus repos)",
    )
    parser.add_argument("--skip-git-repo-check", action="store_true", help="Allow non-Git working directory")
    parser.add_argument("--label", help="Optional short task label recorded in the session ledger (e.g. 'plan2d-task6')")
    parser.add_argument("--prompt", help="Prompt text (or '-' to read from stdin)")
    parser.add_argument("--prompt-file", help="Path to file containing the prompt")
    parser.add_argument("--format", choices=["text", "json"], default="text", help="Output format")
    parser.add_argument("--quiet", action="store_true", help="Suppress live progress lines on stderr")
    parser.add_argument(
        "--progress-file",
        help="Path to append timestamped progress lines (default: auto-created *.progress.log under the outputs dir)",
    )
    parser.add_argument(
        "--no-progress-file",
        action="store_true",
        help="Do not write the default live progress log file",
    )
    parser.add_argument(
        "--idle-timeout",
        type=int,
        default=None,
        help="Seconds with no model events before terminating (default: 180s standard, 300s deep/inherited; 0 disables)",
    )
    parser.add_argument(
        "--cmd-timeout",
        type=int,
        default=DEFAULT_CMD_TIMEOUT,
        help=f"Seconds allowed while a shell/MCP command is in progress (default: {DEFAULT_CMD_TIMEOUT}s; 0 disables)",
    )
    parser.add_argument(
        "--max-duration",
        type=int,
        default=None,
        help="Optional hard wall-clock cap in seconds (default: 0 = unlimited while actively working)",
    )
    parser.add_argument(
        "--response-file",
        help="Optional explicit path to save the clean final response (default: auto-saved under ~/.codex/subagent-outputs/)",
    )
    parser.add_argument(
        "--max-output-chars",
        type=int,
        default=DEFAULT_MAX_OUTPUT_CHARS,
        help=f"Max chars for inline final response (full response is always saved to RESPONSE_FILE; default: {DEFAULT_MAX_OUTPUT_CHARS}; 0 disables)",
    )
    parser.add_argument(
        "--max-stderr-lines",
        type=int,
        default=DEFAULT_MAX_STDERR_LINES,
        help=f"Max stderr lines printed on failure (default: {DEFAULT_MAX_STDERR_LINES}; 0 disables)",
    )


def check_codex_health(base_url: str | None) -> dict[str, Any]:
    codex_bin = shutil.which("codex")
    version: str | None = None
    if codex_bin:
        try:
            res = subprocess.run(
                [codex_bin, "--version"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=3,
            )
            if res.returncode == 0:
                version = res.stdout.strip()
        except Exception:
            version = None

    gateway: dict[str, Any] | None = None
    if base_url:
        parsed = urlparse(base_url)
        host = parsed.hostname
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        if host in ("127.0.0.1", "localhost", "::1"):
            reachable = False
            try:
                with socket.create_connection((host, port), timeout=1.5):
                    reachable = True
            except OSError:
                reachable = False
            gateway = {"url": base_url, "local": True, "reachable": reachable}
        else:
            gateway = {"url": base_url, "local": False, "reachable": None}

    return {"codex_bin": codex_bin, "codex_version": version, "gateway": gateway}


def list_local_models(output_format: str) -> int:
    codex_home = resolve_codex_home()
    config_path = codex_home / "config.toml"
    catalog_path: Path | None = None
    default_model: str | None = None
    default_effort: str | None = None
    base_url: str | None = None

    if config_path.exists():
        text = config_path.read_text(encoding="utf-8", errors="replace")
        m_cat = re.search(r'^\s*model_catalog_json\s*=\s*"([^"]+)"', text, re.MULTILINE)
        if m_cat:
            catalog_path = Path(m_cat.group(1)).expanduser()
        m_mod = re.search(r'^\s*model\s*=\s*"([^"]+)"', text, re.MULTILINE)
        if m_mod:
            default_model = m_mod.group(1)
        m_eff = re.search(r'^\s*model_reasoning_effort\s*=\s*"([^"]+)"', text, re.MULTILINE)
        if m_eff:
            default_effort = m_eff.group(1)
        m_url = re.search(r'^\s*openai_base_url\s*=\s*"([^"]+)"', text, re.MULTILINE)
        if m_url:
            base_url = m_url.group(1)

    if catalog_path is None or not catalog_path.exists():
        fallback = codex_home / "models_cache.json"
        catalog_path = fallback if fallback.exists() else None

    models_out: list[dict[str, Any]] = []
    available_slugs: set[str] = set()
    slug_tiers: dict[str, list[str]] = {}
    if catalog_path and catalog_path.exists():
        raw = json.loads(catalog_path.read_text(encoding="utf-8", errors="replace"))
        entries = raw.get("models", raw) if isinstance(raw, dict) else raw
        if isinstance(entries, list):
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                if entry.get("visibility") == "hide":
                    continue
                slug = entry.get("slug") or entry.get("id") or entry.get("name")
                if not slug:
                    continue
                available_slugs.add(slug)
                levels = entry.get("supported_reasoning_levels")
                efforts = (
                    [lv.get("effort") if isinstance(lv, dict) else str(lv) for lv in levels]
                    if isinstance(levels, list)
                    else []
                )
                tiers: list[str] = []
                for st in entry.get("additional_speed_tiers") or []:
                    if isinstance(st, str) and st and st not in tiers:
                        tiers.append(st)
                for st in entry.get("service_tiers") or []:
                    if isinstance(st, dict):
                        tid = st.get("id")
                        if tid == "priority" and "fast" not in tiers:
                            tiers.append("fast")
                        elif isinstance(tid, str) and tid and tid not in ("priority", "default") and tid not in tiers:
                            tiers.append(tid)
                slug_tiers[slug] = tiers
                models_out.append(
                    {
                        "slug": slug,
                        "display_name": entry.get("display_name") or slug,
                        "efforts": [e for e in efforts if e],
                        "speed_tiers": tiers,
                        "supports_fast": "fast" in tiers,
                    }
                )

    health = check_codex_health(base_url)
    role_defaults_status = {
        role: {
            **cfg,
            "in_local_catalog": cfg["model"] in available_slugs,
            "speed_tiers": slug_tiers.get(cfg["model"], []),
            "supports_fast": "fast" in slug_tiers.get(cfg["model"], []),
        }
        for role, cfg in ROLE_PRESETS.items()
    }

    payload = {
        "health": health,
        "codex_default": {"model": default_model, "effort": default_effort},
        "role_defaults": role_defaults_status,
        "native_gemini_models": [
            {"slug": "gemini:inherit", "backend": "antigravity_native", "note": "Uses current Antigravity main Gemini model via invoke_subagent"},
            {"slug": "gemini:pro", "backend": "antigravity_native", "note": "Larger Gemini model via invoke_subagent"},
            {"slug": "gemini:flash", "backend": "antigravity_native", "note": "Faster, lighter Gemini model via invoke_subagent"},
            {"slug": "gemini:flash_lite", "backend": "antigravity_native", "note": "Lightest Gemini model via invoke_subagent"},
        ],
        "catalog_source": str(catalog_path) if catalog_path else None,
        "models": models_out,
    }

    if output_format == "json":
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print("Health:")
        if health["codex_bin"]:
            print(f"  - codex: ✓ {health['codex_version'] or 'installed'} ({health['codex_bin']})")
        else:
            print("  - codex: ✗ not found in PATH")
        gw = health["gateway"]
        if gw and gw["local"]:
            mark = "✓ reachable" if gw["reachable"] else "✗ unreachable"
            print(f"  - local gateway: {mark} ({gw['url']})")
        elif gw:
            print(f"  - gateway: {gw['url']}")

        print("\nRole defaults (Codex CLI):")
        for role, cfg in role_defaults_status.items():
            avail = "✓ in catalog" if cfg["in_local_catalog"] else "⚠ not in local catalog"
            spd = f"tiers: {','.join(cfg['speed_tiers'])}" if cfg["speed_tiers"] else "fast: unsupported"
            print(
                f"  - {role}: {cfg['model']} (effort={cfg['effort']}, "
                f"sandbox={cfg['sandbox']}) [{avail} | {spd}]"
            )
        print("\nAntigravity native Gemini options (run via invoke_subagent, NOT Codex CLI):")
        print("  - gemini:inherit (current main Gemini model)")
        print("  - gemini:pro     (larger Gemini model for complex coding/review)")
        print("  - gemini:flash   (faster Gemini model for investigation/verification)")
        print("  - gemini:flash_lite (lightest Gemini model for trivial lookups)")
        print(f"\nLocal Codex catalog ({catalog_path or 'not found'}):")
        if not models_out:
            print("  (no visible models found)")
        for m in models_out:
            eff = f" [{','.join(m['efforts'])}]" if m["efforts"] else ""
            spd = f" (tiers: {','.join(m['speed_tiers'])})" if m.get("speed_tiers") else ""
            print(f"  - {m['slug']} ({m['display_name']}){eff}{spd}")
    return 0


def list_sessions(
    cwd_filter: str | None,
    role_filter: str | None,
    limit: int,
    output_format: str,
    all_turns: bool = False,
) -> int:
    entries = load_history()
    if cwd_filter:
        target = str(Path(cwd_filter).expanduser().resolve())
        entries = [
            e
            for e in entries
            if isinstance(e.get("cwd"), str)
            and (e["cwd"] == target or e["cwd"].startswith(target + os.sep))
        ]
    if role_filter:
        entries = [e for e in entries if e.get("role") == role_filter]

    if all_turns:
        selected = list(reversed(entries[-limit:] if limit > 0 else entries))
    else:
        # Aggregate per session_id so each distinct subagent thread shows once with turn count & live/interrupted status
        grouped: dict[str, dict[str, Any]] = {}
        order: list[str] = []
        for idx, e in enumerate(entries):
            sid = e.get("session_id") or f"(unknown-{idx})"
            if sid not in grouped:
                grouped[sid] = {
                    "session_id": e.get("session_id"),
                    "role": e.get("role"),
                    "model": e.get("model"),
                    "effort": e.get("effort"),
                    "service_tier": e.get("service_tier"),
                    "network_access": e.get("network_access"),
                    "label": e.get("label"),
                    "cwd": e.get("cwd"),
                    "first_ts": e.get("ts"),
                    "ts": e.get("ts"),
                    "first_prompt_preview": e.get("prompt_preview"),
                    "last_prompt_preview": e.get("prompt_preview"),
                    "turns": 0,
                    "status": "unknown",
                    "exit_code": e.get("exit_code"),
                    "failure_kind": e.get("failure_kind"),
                    "duration_sec": e.get("duration_sec"),
                    "response_file": e.get("response_file"),
                    "worker_pid": e.get("worker_pid"),
                }
                order.append(sid)
            g = grouped[sid]
            for k in ("role", "model", "effort", "service_tier", "network_access", "label", "cwd"):
                if e.get(k) is not None:
                    g[k] = e[k]
            g["ts"] = e.get("ts") or g["ts"]
            if e.get("prompt_preview"):
                if not g["first_prompt_preview"]:
                    g["first_prompt_preview"] = e["prompt_preview"]
                g["last_prompt_preview"] = e["prompt_preview"]
            if e.get("response_file"):
                g["response_file"] = e["response_file"]
            g["worker_pid"] = e.get("worker_pid")
            is_start_event = e.get("event") == "start" or e.get("failure_kind") == "running"
            if is_start_event:
                g["turns"] += 1
                g["status"] = "running" if is_pid_alive(e.get("worker_pid")) else "interrupted (resumable)"
                g["exit_code"] = None
                g["failure_kind"] = "running"
                g["duration_sec"] = None
            else:
                if g["turns"] == 0 or g["status"] not in ("running", "interrupted (resumable)"):
                    # Legacy records without a matching start event still count as 1 turn
                    g["turns"] += 1
                g["exit_code"] = e.get("exit_code")
                g["failure_kind"] = e.get("failure_kind")
                g["duration_sec"] = e.get("duration_sec")
                g["status"] = "OK" if e.get("exit_code") == 0 else (e.get("failure_kind") or "error")
            # Keep most recently updated session at the end of order
            if sid in order:
                order.remove(sid)
                order.append(sid)

        ordered = [grouped[sid] for sid in order]
        selected = list(reversed(ordered[-limit:] if limit > 0 else ordered))

    if output_format == "json":
        print(json.dumps({"history_file": str(resolve_history_path()), "sessions": selected}, ensure_ascii=False, indent=2))
        return 0

    mode_note = "all turns" if all_turns else "unique threads"
    print(f"Recent Codex subagent sessions ({len(selected)} {mode_note}, source={resolve_history_path()}):")
    if not selected:
        print("  (no recorded sessions yet)")
        return 0
    for e in selected:
        ts = str(e.get("ts", ""))[:19].replace("T", " ")
        role = e.get("role") or "inherited"
        model = e.get("model") or "inherited"
        tier = e.get("service_tier")
        tier_s = f"/{tier}" if tier and tier != "default" else ""
        label_s = f" [{e['label']}]" if e.get("label") else ""
        if all_turns:
            fk = e.get("failure_kind") or ("ok" if e.get("exit_code") == 0 else "error")
            status = "OK" if e.get("exit_code") == 0 else fk
            turns_s = ""
        else:
            status = e.get("status") or "unknown"
            turns_s = f", turns={e.get('turns', 1)}"
        dur = e.get("duration_sec")
        dur_str = f"{dur}s" if dur is not None else "in-progress"
        sid = e.get("session_id") or "(unknown)"
        preview = compact(str(e.get("first_prompt_preview") or e.get("prompt_preview") or ""), 80)
        print(f"  - [{ts}] {role}{label_s} | {model}{tier_s} | {status} ({dur_str}{turns_s}) | {sid}")
        if preview:
            print(f"      cwd={e.get('cwd')} | {preview}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Invoke role-specialized Codex CLI subagents.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    p_models = subparsers.add_parser("models", help="Check Codex health and list available local models")
    p_models.add_argument("--format", choices=["text", "json"], default="text", help="Output format")

    p_sessions = subparsers.add_parser("sessions", help="List recent Codex subagent sessions from local ledger")
    p_sessions.add_argument("--cwd", help="Filter sessions by working directory")
    p_sessions.add_argument("--role", choices=sorted(ROLE_PRESETS.keys()), help="Filter sessions by role")
    p_sessions.add_argument("--limit", type=int, default=15, help="Maximum sessions to display (default: 15)")
    p_sessions.add_argument("--all-turns", action="store_true", help="Show raw per-turn records instead of grouping by session_id")
    p_sessions.add_argument("--format", choices=["text", "json"], default="text", help="Output format")

    p_run = subparsers.add_parser("run", help="Start a new Codex subagent session")
    add_common_args(p_run, role_required=True)

    p_resume = subparsers.add_parser("resume", help="Resume an existing Codex subagent session")
    grp = p_resume.add_mutually_exclusive_group(required=True)
    grp.add_argument("--session", help="Session/thread UUID to resume")
    grp.add_argument("--last", action="store_true", help="Resume the most recent session")
    add_common_args(p_resume, role_required=False)

    p_fork = subparsers.add_parser("fork", help="Fork an existing Codex subagent session")
    p_fork.add_argument("--session", required=True, help="Session/thread UUID to fork")
    add_common_args(p_fork, role_required=False)

    args = parser.parse_args()
    if args.command == "models":
        return list_local_models(args.format)
    if args.command == "sessions":
        return list_sessions(args.cwd, args.role, args.limit, args.format, args.all_turns)

    cwd = Path(args.cwd).expanduser().resolve()
    if not cwd.exists():
        print(f"Error: working directory does not exist: {cwd}", file=sys.stderr)
        return 2

    prompt = load_prompt(args)
    if args.progress_file:
        progress_path: Path | None = Path(args.progress_file).expanduser().resolve()
    elif args.no_progress_file:
        progress_path = None
    else:
        progress_path = default_progress_path(getattr(args, "role", None))
    emitter = ProgressEmitter(enabled=not args.quiet, progress_file=progress_path)
    if progress_path is not None:
        # Always announce (even with --quiet) so the host/user can `tail -f` it while the run is in flight.
        print(f"PROGRESS_FILE: {progress_path}", file=sys.stderr, flush=True)

    with tempfile.NamedTemporaryFile(prefix="codex-last-msg-", suffix=".txt", delete=False) as tmp:
        out_file = Path(tmp.name)

    start_mono = time.monotonic()
    try:
        if args.command in ("resume", "fork"):
            if getattr(args, "last", False):
                prev_meta = lookup_last_session_meta(cwd)
            else:
                prev_meta = lookup_session_meta(getattr(args, "session", None))
        else:
            prev_meta = None
        cmd, meta, sources = build_command(args, cwd, out_file, prev_meta)

        def fmt_disp(val: str | None, src: str | None, fallback: str = "inherited") -> str:
            if not val:
                return fallback
            return f"{val}({src})" if src else val

        inferred_role = meta["role"] or (prev_meta.get("role") if prev_meta else None)
        disp_role = fmt_disp(inferred_role, sources["role"])
        disp_model = fmt_disp(meta["model"], sources["model"])
        disp_effort = fmt_disp(meta["effort"], sources["effort"])
        disp_sandbox = fmt_disp(meta["sandbox"], sources["sandbox"])
        disp_tier = fmt_disp(meta["service_tier"], sources["service_tier"], fallback="default")
        disp_net = (
            f"on({sources['network_access']})"
            if sources["network_access"] and meta["network_access"]
            else ("on" if meta["network_access"] else "off")
        )

        idle_timeout = resolve_idle_timeout(args.idle_timeout, meta.get("effort"), args.command, prev_meta)
        cmd_timeout = max(0, args.cmd_timeout)
        max_duration = resolve_max_duration(
            args.max_duration, meta.get("role"), meta.get("effort"), args.command, prev_meta
        )
        max_dur_str = f"{max_duration}s" if max_duration > 0 else "off"
        emitter.emit(
            f"start cmd={meta['command']} role={disp_role} "
            f"model={disp_model} effort={disp_effort} tier={disp_tier} "
            f"sandbox={disp_sandbox} network={disp_net} idle_timeout={idle_timeout}s "
            f"cmd_timeout={cmd_timeout}s max_duration={max_dur_str} cwd={cwd}"
        )

        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            start_new_session=True,
        )

        effective_role_start = inferred_role
        effective_model_start = meta["model"]
        effective_effort_start = meta["effort"]
        effective_sandbox_start = meta["sandbox"]
        effective_label = getattr(args, "label", None) or (prev_meta.get("label") if prev_meta else None)

        start_recorded = {"done": False}

        def record_start_ledger(sid: str) -> None:
            if start_recorded["done"]:
                return
            start_recorded["done"] = True
            append_history(
                {
                    "event": "start",
                    "ts": datetime.now().isoformat(timespec="seconds"),
                    "worker_pid": os.getpid(),
                    "command": meta["command"],
                    "session_id": sid,
                    "label": effective_label,
                    "role": effective_role_start,
                    "model": effective_model_start,
                    "effort": effective_effort_start,
                    "service_tier": meta["service_tier"],
                    "sandbox": effective_sandbox_start,
                    "network_access": meta["network_access"],
                    "network_explicit": getattr(args, "network", None) is not None,
                    "cwd": str(cwd),
                    "exit_code": None,
                    "failure_kind": "running",
                    "prompt_preview": compact(prompt, 120),
                }
            )

        initial_sid = args.session if args.command == "resume" and getattr(args, "session", None) else None
        if initial_sid:
            record_start_ledger(initial_sid)

        state: dict[str, Any] = {
            "session_id": initial_sid,
            "on_session_id": record_start_ledger,
            "last_agent_msg": None,
            "errors": [],
            "quota_hits": [],
            "usage": None,
            "active_cmds": set(),
            "completed_actions": 0,
            "last_activity_mono": start_mono,
            "last_event_time": now_hms(),
            "timed_out_kind": None,
            "timed_out_seconds": None,
            "lock": threading.Lock(),
        }

        stderr_lines: list[str] = []

        def drain_stderr(pipe: TextIO) -> None:
            for line in pipe:
                stderr_lines.append(line)
                if is_quota_limit_text(line):
                    cleaned = compact(line, 160)
                    with state["lock"]:
                        state["quota_hits"].append(cleaned)
                    emitter.emit(f"QUOTA_LIMIT: {cleaned}")

        stderr_thread = threading.Thread(target=drain_stderr, args=(proc.stderr,), daemon=True)
        stderr_thread.start()

        stop_watchdog = threading.Event()

        def watchdog_loop() -> None:
            while not stop_watchdog.wait(1.0):
                if proc.poll() is not None:
                    return
                now_m = time.monotonic()
                total_elapsed = now_m - start_mono
                with state["lock"]:
                    idle_elapsed = now_m - state["last_activity_mono"]
                    in_cmd = bool(state["active_cmds"])
                    active_count = len(state["active_cmds"])
                    completed_count = state["completed_actions"]

                if max_duration > 0 and total_elapsed >= max_duration:
                    with state["lock"]:
                        state["timed_out_kind"] = "max_duration_timeout"
                        state["timed_out_seconds"] = int(total_elapsed)
                    emitter.emit(
                        f"MAX_DURATION_TIMEOUT: exceeded {max_duration}s "
                        f"(elapsed={int(total_elapsed)}s, active_cmds={active_count}, "
                        f"progress_steps={completed_count}); terminating"
                    )
                    terminate_process_group(proc)
                    return

                limit = cmd_timeout if in_cmd else idle_timeout
                if limit > 0 and idle_elapsed >= limit:
                    kind = "cmd_timeout" if in_cmd else "idle_timeout"
                    with state["lock"]:
                        state["timed_out_kind"] = kind
                        state["timed_out_seconds"] = int(idle_elapsed)
                    emitter.emit(
                        f"{kind.upper()}: no events for {int(idle_elapsed)}s "
                        f"(waiting={'command' if in_cmd else 'model'}, "
                        f"active_cmds={active_count}, progress_steps={completed_count}); terminating"
                    )
                    terminate_process_group(proc)
                    return

        watchdog_thread = threading.Thread(target=watchdog_loop, daemon=True)
        watchdog_thread.start()

        assert proc.stdin is not None
        try:
            proc.stdin.write(prompt)
            proc.stdin.close()
        except BrokenPipeError:
            pass

        assert proc.stdout is not None
        for raw_line in proc.stdout:
            line = raw_line.strip()
            if not line or not line.startswith("{"):
                continue
            try:
                evt = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(evt, dict):
                handle_event(evt, state, emitter)

        stop_watchdog.set()
        proc.wait()
        stderr_thread.join(timeout=5)
        watchdog_thread.join(timeout=2)

        duration_sec = round(time.monotonic() - start_mono, 1)
        session_id: str | None = state["session_id"]
        raw_last_message = ""
        if out_file.exists():
            raw_last_message = out_file.read_text(encoding="utf-8", errors="replace").strip()
        if not raw_last_message and state["last_agent_msg"]:
            raw_last_message = str(state["last_agent_msg"]).strip()
        raw_last_message = redact_secrets(raw_last_message)

        effective_role = inferred_role
        effective_model = meta["model"]
        effective_effort = meta["effort"]
        effective_tier = meta["service_tier"]
        effective_sandbox = meta["sandbox"]

        response_file = save_clean_response(
            raw_last_message,
            getattr(args, "response_file", None),
            effective_role,
            session_id,
        )
        capped_message = cap_output_message(raw_last_message, args.max_output_chars, response_file)
        stderr_text = redact_secrets(truncate_stderr(stderr_lines, args.max_stderr_lines))
        full_stderr_raw = "".join(stderr_lines)
        safe_errors = [redact_secrets(err) for err in state["errors"]]

        quota_hits: list[str] = state["quota_hits"]
        timed_out_kind: str | None = state["timed_out_kind"]
        timed_out_seconds: int | None = state["timed_out_seconds"]
        progress_steps: int = state["completed_actions"]

        exit_code = 124 if timed_out_kind else proc.returncode
        quota_detected = bool(quota_hits) or (exit_code != 0 and is_quota_limit_text(raw_last_message))
        combined_error_text = "\n".join([full_stderr_raw, raw_last_message, *state["errors"]])
        unresumable_detected = (
            args.command in ("resume", "fork")
            and exit_code != 0
            and is_unresumable_session_text(combined_error_text)
        )
        transient_detected = exit_code != 0 and is_transient_error_text(combined_error_text)
        if timed_out_kind:
            failure_kind = timed_out_kind
        elif exit_code == 0:
            failure_kind = "none"
        elif quota_detected:
            failure_kind = "quota_limit"
        elif unresumable_detected:
            failure_kind = "unresumable_session"
        elif transient_detected:
            failure_kind = "transient_error"
        else:
            failure_kind = "error"

        append_history(
            {
                "event": "finish",
                "ts": datetime.now().isoformat(timespec="seconds"),
                "worker_pid": os.getpid(),
                "command": meta["command"],
                "session_id": session_id,
                "label": effective_label,
                "role": effective_role,
                "model": effective_model,
                "effort": effective_effort,
                "service_tier": effective_tier,
                "sandbox": effective_sandbox,
                "network_access": meta["network_access"],
                "network_explicit": getattr(args, "network", None) is not None,
                "cwd": str(cwd),
                "duration_sec": duration_sec,
                "exit_code": exit_code,
                "failure_kind": failure_kind,
                "progress_steps": progress_steps,
                "response_file": response_file,
                "prompt_preview": compact(prompt, 120),
            }
        )

        result = {
            "ok": exit_code == 0,
            "exit_code": exit_code,
            "failure_kind": failure_kind,
            "quota_limit_detected": quota_detected,
            "quota_signals": quota_hits[:5],
            "progress_steps": progress_steps,
            "duration_sec": duration_sec,
            "last_event_time": state["last_event_time"],
            "timed_out_seconds": timed_out_seconds,
            "session_id": session_id,
            **meta,
            "resolved_role": effective_role,
            "resolved_model": effective_model,
            "resolved_effort": effective_effort,
            "usage": state["usage"],
            "response": capped_message,
            "response_file": response_file,
            "progress_file": str(progress_path) if progress_path else None,
            "errors": safe_errors,
            "stderr": stderr_text if exit_code != 0 else "",
        }

        if args.format == "json":
            print(json.dumps(result, ensure_ascii=False, indent=2), flush=True)
        else:
            print("---")
            if capped_message:
                print(capped_message)
            if safe_errors:
                print("\n[EVENT_ERRORS]")
                for err in safe_errors:
                    print(f"- {err}")
            if exit_code != 0 and stderr_text:
                print("\n[STDERR]")
                print(stderr_text)
            # Emit compact summary footer at the VERY END so host middle-truncation never drops it.
            print("\n=== CODEX_WORKER_SUMMARY ===")
            print(f"SESSION_ID: {session_id or '(unknown)'}")
            tier_suffix = f" | TIER: {disp_tier}" if effective_tier else ""
            net_suffix = f" | NETWORK: {disp_net}" if meta["network_access"] else ""
            print(f"ROLE: {disp_role} | MODEL: {disp_model} | EFFORT: {disp_effort}{tier_suffix}{net_suffix}")
            print(
                f"EXIT_CODE: {exit_code} | FAILURE_KIND: {failure_kind} | "
                f"DURATION: {duration_sec}s | PROGRESS_STEPS: {progress_steps}"
            )
            if isinstance(state["usage"], dict):
                u = state["usage"]
                print(
                    f"USAGE: in={u.get('input_tokens')} "
                    f"cached={u.get('cached_input_tokens')} "
                    f"out={u.get('output_tokens')}"
                )
            if timed_out_kind:
                print(
                    f"TIMEOUT_DETAIL: {timed_out_kind} at {timed_out_seconds}s "
                    f"(last_event={state['last_event_time']}, progress_steps={progress_steps})"
                )
            if quota_hits:
                print(f"QUOTA_SIGNAL: {compact(quota_hits[-1], 160)}")
            if progress_path is not None:
                print(f"PROGRESS_FILE: {progress_path}")
            if response_file:
                print(f"RESPONSE_FILE: {response_file}")

        return exit_code
    finally:
        emitter.close()
        try:
            out_file.unlink(missing_ok=True)
        except OSError:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
