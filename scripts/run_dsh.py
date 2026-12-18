#!/usr/bin/env python3
"""Run `dsh --profile headless` safely with silent watchdog and zero context noise."""

from __future__ import annotations

import argparse
import copy
import json
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

import yaml

DEFAULT_EFFORT = "max"
DEFAULT_IDLE_TIMEOUT_SECONDS = 600
PERMISSION_MODES = ("read-only", "workspace-write", "danger-full-access")
APPROVAL_POLICIES = ("ask", "never")
RECURSION_ENV_VAR = "DSH_HEADLESS_ACTIVE"
BUILTIN_PROVIDERS = frozenset({"deepseek-official"})


def get_dsh_home() -> pathlib.Path:
    """Resolve `$DSH_HOME`, defaulting to `~/.dsh`."""
    override = os.environ.get("DSH_HOME")
    if override:
        return pathlib.Path(override).expanduser()
    return pathlib.Path.home() / ".dsh"


def default_desktop_patch_path() -> pathlib.Path:
    return get_dsh_home() / "profiles" / "desktop" / "cordis.patch.yml"


def default_headless_patch_path() -> pathlib.Path:
    return get_dsh_home() / "profiles" / "headless" / "cordis.patch.yml"


def default_sessions_dir() -> pathlib.Path:
    return get_dsh_home() / "sessions"


class _DshYamlLoader(yaml.SafeLoader):
    """YAML 1.2-compatible loader that preserves `off`/`on` keys and tolerates `!!js`."""


# PyYAML implements YAML 1.1 booleans (on/off/yes/no), whereas dsh uses YAML 1.2
# (true/false only), so `reasoningEfforts.off` must stay the string "off".
_DshYamlLoader.yaml_implicit_resolvers = {
    first_char: [
        (tag, regexp)
        for tag, regexp in resolvers
        if tag != "tag:yaml.org,2002:bool"
    ]
    for first_char, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
for _ch in ("t", "T", "f", "F"):
    _DshYamlLoader.add_implicit_resolver(
        "tag:yaml.org,2002:bool",
        re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"),
        [_ch],
    )


def _js_constructor(loader: yaml.Loader, tag_suffix: str, node: yaml.Node) -> str:
    if isinstance(node, yaml.ScalarNode):
        return loader.construct_scalar(node)
    return str(node.value)


_DshYamlLoader.add_multi_constructor("tag:yaml.org,2002:js", _js_constructor)
_DshYamlLoader.add_constructor("!js", lambda loader, node: loader.construct_scalar(node))


def _inject_low_effort(provider_cfg: dict[str, Any]) -> None:
    """Ensure `low` reasoning effort tier exists on every model declaring reasoningEfforts."""
    models = provider_cfg.get("models")
    if not isinstance(models, list):
        return
    for model_entry in models:
        if not isinstance(model_entry, dict):
            continue
        efforts = model_entry.get("reasoningEfforts")
        if isinstance(efforts, dict) and "low" not in efforts:
            updated: dict[str, Any] = {}
            if "off" in efforts:
                updated["off"] = efforts["off"]
            updated["low"] = "low"
            for k, v in efforts.items():
                if k != "off":
                    updated[k] = v
            model_entry["reasoningEfforts"] = updated


def _preferred_model_id(provider_cfg: dict[str, Any]) -> str | None:
    """Prefer the first DeepSeek model id; fall back to the first declared model id."""
    models = provider_cfg.get("models")
    if not isinstance(models, list):
        return None
    first_id: str | None = None
    for entry in models:
        if isinstance(entry, dict) and isinstance(entry.get("id"), str) and entry["id"]:
            mid = entry["id"]
            if first_id is None:
                first_id = mid
            if "deepseek" in mid.lower():
                return mid
    return first_id


def _find_model_entry(provider_cfg: dict[str, Any], model_id: str) -> dict[str, Any] | None:
    models = provider_cfg.get("models")
    if isinstance(models, list):
        for entry in models:
            if isinstance(entry, dict) and entry.get("id") == model_id:
                return entry
    return None


def _resolve_effort_for_model(
    provider_cfg: dict[str, Any],
    resolved_provider: str,
    resolved_model: str,
    explicit_effort: str | None,
    desktop_default: dict[str, Any],
) -> str | None:
    """Choose a reasoningEffort supported by the model; omit when model declares none."""
    if explicit_effort:
        return explicit_effort

    model_entry = _find_model_entry(provider_cfg, resolved_model)
    efforts = model_entry.get("reasoningEfforts") if isinstance(model_entry, dict) else None
    if not isinstance(efforts, dict) or not efforts:
        return None

    desktop_effort = (
        desktop_default.get("reasoningEffort")
        if desktop_default.get("provider") == resolved_provider
        and desktop_default.get("model") == resolved_model
        else None
    )
    if isinstance(desktop_effort, str) and desktop_effort in efforts:
        return desktop_effort

    for preferred in (DEFAULT_EFFORT, "high"):
        if preferred in efforts:
            return preferred
    return None


def _headless_has_model_config(headless_patch_path: pathlib.Path) -> bool:
    """Return True if headless/cordis.patch.yml explicitly sets agent-default-model."""
    if not headless_patch_path.is_file():
        return False
    try:
        raw = yaml.load(headless_patch_path.read_text(encoding="utf-8"), Loader=_DshYamlLoader)
    except Exception:
        return False
    if not isinstance(raw, list):
        return False
    return any(
        isinstance(entry, dict)
        and entry.get("id") == "agent-default-model"
        and isinstance(entry.get("config"), dict)
        and bool(entry["config"].get("provider") or entry["config"].get("model"))
        for entry in raw
    )


def _build_builtin_patch(
    resolved_provider: str | None,
    model: str | None,
    effort: str | None,
    desktop_default: dict[str, Any],
) -> list[dict[str, Any]]:
    """Build patch for built-in official DeepSeek providers (no `llm-pi-ai` block needed)."""
    entries: list[dict[str, Any]] = [
        {
            "id": "credentials",
            "name": "@deepseek-ai/dsh-credentials-local",
            "disabled": False,
        }
    ]
    model_cfg: dict[str, Any] = {}
    effective_provider = resolved_provider or desktop_default.get("provider")
    effective_model = model or (
        desktop_default.get("model")
        if desktop_default.get("provider") == effective_provider
        else None
    )
    effective_effort = effort or desktop_default.get("reasoningEffort")
    if effective_provider:
        model_cfg["provider"] = effective_provider
    if effective_model:
        model_cfg["model"] = effective_model
    if effective_effort:
        model_cfg["reasoningEffort"] = effective_effort
    if model_cfg:
        entries.append(
            {
                "id": "agent-default-model",
                "name": "@deepseek-ai/dsh-agent-default-model",
                "config": model_cfg,
            }
        )
    return entries


def build_model_patch(
    desktop_patch_path: pathlib.Path,
    provider: str | None = None,
    model: str | None = None,
    effort: str | None = None,
) -> list[dict[str, Any]]:
    """Extract target provider from desktop patch (or use built-in official provider)."""
    if not desktop_patch_path.is_file():
        raise FileNotFoundError(
            f"Desktop patch file not found: {desktop_patch_path} "
            "(pass --no-desktop-patch to run native headless profile)"
        )

    raw = yaml.load(desktop_patch_path.read_text(encoding="utf-8"), Loader=_DshYamlLoader)
    if not isinstance(raw, list):
        raise ValueError(f"Expected YAML list in {desktop_patch_path}")

    providers: dict[str, Any] = {}
    desktop_default: dict[str, Any] = {}
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        if entry.get("id") == "llm-pi-ai":
            found_providers = (entry.get("config") or {}).get("providers") or {}
            if isinstance(found_providers, dict):
                providers = found_providers
        elif entry.get("id") == "agent-default-model":
            found_cfg = entry.get("config") or {}
            if isinstance(found_cfg, dict):
                desktop_default = found_cfg

    resolved_provider = provider or desktop_default.get("provider")

    # Built-in official DeepSeek provider (or desktop config without custom llm-pi-ai).
    if resolved_provider in BUILTIN_PROVIDERS or (not providers and not provider):
        return _build_builtin_patch(resolved_provider, model, effort, desktop_default)

    if not providers:
        raise KeyError(
            f"Provider '{resolved_provider}' not found: no `llm-pi-ai` providers in {desktop_patch_path}"
        )

    if not resolved_provider:
        if len(providers) == 1:
            resolved_provider = next(iter(providers))
        else:
            raise ValueError(
                "Cannot infer default provider from `agent-default-model`; pass --provider."
            )

    if resolved_provider not in providers:
        raise KeyError(
            f"Provider '{resolved_provider}' not found under llm-pi-ai in {desktop_patch_path}"
        )

    provider_cfg = copy.deepcopy(providers[resolved_provider])
    if not isinstance(provider_cfg, dict):
        raise ValueError(f"Provider '{resolved_provider}' config must be a mapping")
    _inject_low_effort(provider_cfg)

    resolved_model = model
    if not resolved_model:
        if desktop_default.get("provider") == resolved_provider and desktop_default.get("model"):
            resolved_model = desktop_default["model"]
        else:
            resolved_model = _preferred_model_id(provider_cfg)
    if not resolved_model:
        raise ValueError(
            f"Cannot infer model for provider '{resolved_provider}'; pass --model."
        )

    resolved_effort = _resolve_effort_for_model(
        provider_cfg=provider_cfg,
        resolved_provider=resolved_provider,
        resolved_model=resolved_model,
        explicit_effort=effort,
        desktop_default=desktop_default,
    )

    agent_model_cfg: dict[str, Any] = {
        "provider": resolved_provider,
        "model": resolved_model,
    }
    if resolved_effort is not None:
        agent_model_cfg["reasoningEffort"] = resolved_effort

    return [
        {
            "id": "credentials",
            "name": "@deepseek-ai/dsh-credentials-local",
            "disabled": False,
        },
        {
            "id": "llm-pi-ai",
            "name": "@deepseek-ai/dsh-llm-pi-ai",
            "config": {
                "providers": {
                    resolved_provider: provider_cfg,
                }
            },
        },
        {
            "id": "agent-default-model",
            "name": "@deepseek-ai/dsh-agent-default-model",
            "config": agent_model_cfg,
        },
    ]


def resolve_dsh_executable() -> str:
    """Locate the dsh CLI binary/wrapper on PATH."""
    found = shutil.which("dsh") or shutil.which("dsh.cmd")
    if not found:
        raise FileNotFoundError("`dsh` executable not found in PATH.")
    return found


def read_prompt(args: argparse.Namespace) -> str | None:
    """Read task text from --prompt-file, --prompt, or stdin (unless --dump-config)."""
    if args.dump_config:
        return None
    if args.prompt_file:
        return pathlib.Path(args.prompt_file).read_text(encoding="utf-8")
    if args.prompt is not None:
        return args.prompt
    if not sys.stdin.isatty():
        return sys.stdin.read()
    raise ValueError("No task provided. Pass --prompt, --prompt-file, or pipe via stdin.")


def format_event_summary(obj: dict[str, Any]) -> str | None:
    """Summarize a single `dsh --json` NDJSON event into a compact status label."""
    etype = obj.get("type")
    if etype == "session":
        sid = obj.get("sessionId")
        return f"session {sid}" if sid else "session started"
    if etype == "status":
        phase = obj.get("phase")
        turn = obj.get("turn")
        step = obj.get("step")
        if phase == "turn_start":
            return f"turn {turn} started"
        if phase == "step_start":
            return f"turn {turn} step {step}"
        if phase == "step_end":
            return f"turn {turn} step {step} done"
        if phase == "turn_end":
            kind = (obj.get("reason") or {}).get("kind", "done")
            return f"turn {turn} ended ({kind})"
        return f"status:{phase}"
    if etype == "thinking":
        return "thinking"
    if etype == "tool_call":
        tool = obj.get("tool") or "unknown"
        tool_input = obj.get("input")
        brief = ""
        if isinstance(tool_input, dict):
            for key in ("file_path", "path", "command", "pattern", "query", "url"):
                val = tool_input.get(key)
                if isinstance(val, str) and val.strip():
                    compact = " ".join(val.strip().split())
                    brief = compact[:57] + "..." if len(compact) > 60 else compact
                    break
        return f"tool {tool}({brief})" if brief else f"tool {tool}"
    if etype == "tool_result":
        status = obj.get("status") or "done"
        return f"tool result ({status})"
    if etype == "text":
        return "writing output"
    if etype == "final":
        kind = (obj.get("reason") or {}).get("kind", "done")
        return f"final ({kind})"
    return None


def parse_ndjson_summary(stdout_text: str) -> dict[str, Any]:
    """Extract sessionId, final text, and reason from `dsh --json` NDJSON output."""
    events: list[dict[str, Any]] = []
    session_id: str | None = None
    final_text: str | None = None
    text_chunks: list[str] = []
    reason: Any = None

    for line in stdout_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        events.append(obj)
        if isinstance(obj.get("sessionId"), str) and obj["sessionId"]:
            session_id = obj["sessionId"]
        if obj.get("type") == "text" and isinstance(obj.get("text"), str):
            text_chunks.append(obj["text"])
        if obj.get("type") == "final":
            if isinstance(obj.get("text"), str):
                final_text = obj["text"]
            if "reason" in obj:
                reason = obj["reason"]

    if final_text is None and text_chunks:
        final_text = "".join(text_chunks)

    return {
        "sessionId": session_id,
        "finalText": final_text,
        "reason": reason,
        "eventCount": len(events),
    }


def _find_session_dir(sessions_root: pathlib.Path, session_id: str) -> pathlib.Path | None:
    """Locate the persisted session directory for `session_id` under `$DSH_HOME/sessions`."""
    if not sessions_root.is_dir():
        return None
    try:
        for cwd_dir in sessions_root.iterdir():
            if not cwd_dir.is_dir():
                continue
            candidate = cwd_dir / session_id
            if candidate.is_dir():
                return candidate
    except OSError:
        return None
    return None


def _session_dir_snapshot(session_dir: pathlib.Path | None) -> tuple[int, int] | None:
    """Return `(max_mtime_ns, total_bytes)` for files in a dsh session directory."""
    if session_dir is None or not session_dir.is_dir():
        return None
    max_mtime = 0
    total_size = 0
    try:
        for entry in session_dir.iterdir():
            if entry.is_file():
                st = entry.stat()
                if st.st_mtime_ns > max_mtime:
                    max_mtime = st.st_mtime_ns
                total_size += st.st_size
    except OSError:
        return None
    return (max_mtime, total_size)


def _terminate_process_tree(proc: Any) -> None:
    """Terminate dsh and any child processes cleanly on watchdog trip or interrupt."""
    pid = getattr(proc, "pid", None)
    if sys.platform == "win32" and pid:
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        try:
            proc.wait(timeout=5)
        except Exception:
            pass
        return

    if os.name != "nt" and pid and hasattr(os, "killpg"):
        try:
            os.killpg(pid, signal.SIGTERM)
        except OSError:
            proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(pid, signal.SIGKILL)
            except OSError:
                proc.kill()
            proc.wait()
        return

    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def _drain_stdout(
    pipe: Any,
    chunks: list[str],
    state: dict[str, Any],
    state_lock: threading.Lock,
    raw_json_passthrough: bool,
    parse_events: bool,
    show_progress: bool,
    start_time: float,
    stderr_lock: threading.Lock,
) -> None:
    """Read stdout lines, updating internal watchdog state silently unless `--progress`."""
    if pipe is None:
        return
    try:
        for line in iter(pipe.readline, ""):
            chunks.append(line)
            if raw_json_passthrough:
                sys.stdout.write(line)
                sys.stdout.flush()

            now = time.monotonic()
            summary_label: str | None = None
            sid: str | None = None
            if parse_events:
                stripped = line.strip()
                if stripped:
                    try:
                        obj = json.loads(stripped)
                    except json.JSONDecodeError:
                        obj = None
                    if isinstance(obj, dict):
                        if isinstance(obj.get("sessionId"), str) and obj["sessionId"]:
                            sid = obj["sessionId"]
                        summary_label = format_event_summary(obj)

            with state_lock:
                state["last_activity"] = now
                if sid:
                    state["session_id"] = sid
                if summary_label:
                    state["last_event"] = summary_label

            if show_progress and summary_label:
                elapsed = int(now - start_time)
                with stderr_lock:
                    sys.stderr.write(f"[dsh-headless] {elapsed}s | {summary_label}\n")
                    sys.stderr.flush()
    finally:
        pipe.close()


def _drain_stderr(
    pipe: Any,
    chunks: list[str],
    state: dict[str, Any],
    state_lock: threading.Lock,
    mirror_stderr: bool,
    stderr_lock: threading.Lock,
) -> None:
    """Read stderr lines, updating watchdog activity timestamp."""
    if pipe is None:
        return
    try:
        for line in iter(pipe.readline, ""):
            chunks.append(line)
            with state_lock:
                state["last_activity"] = time.monotonic()
            if mirror_stderr:
                with stderr_lock:
                    sys.stderr.write(line)
                    sys.stderr.flush()
    finally:
        pipe.close()


def _run_subprocess(
    cmd: list[str],
    prompt_text: str | None,
    cwd: str,
    env: dict[str, str],
    raw_json_passthrough: bool,
    parse_events: bool,
    show_progress: bool,
    mirror_stderr: bool,
    idle_timeout: int,
    sessions_dir: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Run dsh under a silent internal watchdog that alerts only on true inactivity."""
    resolved_sessions_dir = sessions_dir if sessions_dir is not None else default_sessions_dir()
    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.PIPE if prompt_text is not None else None,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "cwd": cwd,
        "env": env,
    }
    if os.name != "nt":
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen(cmd, **popen_kwargs)

    stdout_chunks: list[str] = []
    stderr_chunks: list[str] = []
    start_time = time.monotonic()
    state_lock = threading.Lock()
    stderr_lock = threading.Lock()
    state: dict[str, Any] = {
        "last_activity": start_time,
        "session_id": None,
        "last_event": None,
    }

    t_out = threading.Thread(
        target=_drain_stdout,
        args=(
            proc.stdout,
            stdout_chunks,
            state,
            state_lock,
            raw_json_passthrough,
            parse_events,
            show_progress,
            start_time,
            stderr_lock,
        ),
        daemon=True,
    )
    t_err = threading.Thread(
        target=_drain_stderr,
        args=(
            proc.stderr,
            stderr_chunks,
            state,
            state_lock,
            mirror_stderr,
            stderr_lock,
        ),
        daemon=True,
    )
    t_out.start()
    t_err.start()

    if proc.stdin is not None:
        try:
            if prompt_text:
                proc.stdin.write(prompt_text)
            proc.stdin.close()
        except (BrokenPipeError, OSError):
            pass

    cached_session_dir: pathlib.Path | None = None
    last_snapshot: tuple[int, int] | None = None
    last_session_poll = start_time
    stalled = False

    try:
        while True:
            try:
                poll_interval = 1.0 if idle_timeout > 0 else None
                returncode = proc.wait(timeout=poll_interval)
                break
            except subprocess.TimeoutExpired:
                now = time.monotonic()
                with state_lock:
                    sid = state["session_id"]
                    idle_for = now - state["last_activity"]

                if sid and (now - last_session_poll) >= 5.0:
                    last_session_poll = now
                    if cached_session_dir is None:
                        cached_session_dir = _find_session_dir(resolved_sessions_dir, sid)
                    snap = _session_dir_snapshot(cached_session_dir)
                    if snap is not None:
                        if last_snapshot is None:
                            # Establish baseline without resetting idle clock.
                            last_snapshot = snap
                        elif snap != last_snapshot:
                            last_snapshot = snap
                            with state_lock:
                                state["last_activity"] = now
                            idle_for = 0.0

                if idle_timeout > 0 and idle_for >= idle_timeout:
                    stalled = True
                    _terminate_process_tree(proc)
                    returncode = 124
                    break
    except KeyboardInterrupt:
        _terminate_process_tree(proc)
        t_out.join(timeout=2)
        t_err.join(timeout=2)
        with state_lock:
            sid = state["session_id"]
            last_ev = state["last_event"]
        return {
            "returncode": 130,
            "stdout": "".join(stdout_chunks),
            "stderr": "".join(stderr_chunks),
            "stalled": False,
            "sessionId": sid,
            "lastEvent": last_ev,
        }

    t_out.join(timeout=2)
    t_err.join(timeout=2)
    with state_lock:
        sid = state["session_id"]
        last_ev = state["last_event"]
    return {
        "returncode": returncode,
        "stdout": "".join(stdout_chunks),
        "stderr": "".join(stderr_chunks),
        "stalled": stalled,
        "sessionId": sid,
        "lastEvent": last_ev,
    }


def build_arg_parser() -> argparse.ArgumentParser:
    """Create CLI argument parser."""
    parser = argparse.ArgumentParser(
        description="Invoke `dsh --profile headless` with a silent internal watchdog."
    )
    parser.add_argument("--prompt", help="Task prompt text (piped to dsh stdin safely).")
    parser.add_argument("--prompt-file", help="Path to a UTF-8 file containing the task prompt.")
    parser.add_argument("--cwd", default=os.getcwd(), help="Working directory for dsh.")
    parser.add_argument(
        "--add-dir",
        action="append",
        default=[],
        help="Additional directory passed via --add-dir (repeatable).",
    )
    parser.add_argument("--session-id", help="Resume an existing dsh session id.")
    parser.add_argument("--json", action="store_true", help="Emit raw NDJSON event stream to stdout.")
    parser.add_argument(
        "--summary-json",
        action="store_true",
        help="Emit compact JSON with extracted sessionId and finalText.",
    )
    parser.add_argument(
        "--permission-mode",
        choices=PERMISSION_MODES,
        default="danger-full-access",
        help="Sandbox permission preset (default: danger-full-access).",
    )
    parser.add_argument(
        "--approval-policy",
        choices=APPROVAL_POLICIES,
        default="never",
        help="Approval policy passed to dsh headless (default: never).",
    )
    parser.add_argument(
        "--idle-timeout",
        type=int,
        default=DEFAULT_IDLE_TIMEOUT_SECONDS,
        help=(
            "Watchdog inactivity limit in seconds with zero events/output/session writes "
            f"(default: {DEFAULT_IDLE_TIMEOUT_SECONDS}, 0 disables)."
        ),
    )
    parser.add_argument(
        "--progress",
        action="store_true",
        help="Print live semantic step/tool progress lines to stderr (off by default).",
    )
    parser.add_argument(
        "--provider",
        default=os.environ.get("DSH_HEADLESS_PROVIDER"),
        help="Provider id under desktop `llm-pi-ai` (or `deepseek-official`).",
    )
    parser.add_argument(
        "--model",
        default=os.environ.get("DSH_HEADLESS_MODEL"),
        help="Model id (defaults to desktop `agent-default-model`).",
    )
    parser.add_argument(
        "--effort",
        default=os.environ.get("DSH_HEADLESS_EFFORT"),
        help="reasoningEffort: off|low|high|max (defaults to desktop setting or max).",
    )
    parser.add_argument(
        "--desktop-patch",
        default=os.environ.get("DSH_HEADLESS_DESKTOP_PATCH"),
        help="Path to desktop cordis.patch.yml (defaults to $DSH_HOME/profiles/desktop/cordis.patch.yml when present).",
    )
    parser.add_argument(
        "--no-desktop-patch",
        action="store_true",
        help="Skip desktop cordis.patch.yml extraction and run native `dsh --profile headless`.",
    )
    parser.add_argument(
        "--dump-config",
        action="store_true",
        help="Run `dsh --profile headless ... --dump-config` without running a task.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.idle_timeout < 0:
        print("[dsh-headless] setup error: --idle-timeout must be >= 0.", file=sys.stderr)
        return 2

    if os.environ.get(RECURSION_ENV_VAR) == "1":
        print(
            f"[dsh-headless] recursive invocation blocked ({RECURSION_ENV_VAR}=1).",
            file=sys.stderr,
        )
        return 3

    try:
        if not pathlib.Path(args.cwd).is_dir():
            raise FileNotFoundError(f"Working directory not found: {args.cwd}")
        dsh_exe = resolve_dsh_executable()
        prompt_text = read_prompt(args)
        if args.no_desktop_patch:
            patch_entries = None
        elif args.desktop_patch:
            patch_entries = build_model_patch(
                pathlib.Path(args.desktop_patch),
                args.provider,
                args.model,
                args.effort,
            )
        elif (
            _headless_has_model_config(default_headless_patch_path())
            and not args.provider
            and not args.model
            and not args.effort
        ):
            patch_entries = None
        else:
            auto_desktop = default_desktop_patch_path()
            if auto_desktop.is_file():
                patch_entries = build_model_patch(
                    auto_desktop,
                    args.provider,
                    args.model,
                    args.effort,
                )
            elif args.provider and args.provider not in BUILTIN_PROVIDERS:
                raise FileNotFoundError(
                    f"Desktop patch file not found: {auto_desktop} "
                    f"(needed to resolve custom provider '{args.provider}')"
                )
            else:
                patch_entries = _build_builtin_patch(
                    args.provider, args.model, args.effort, {}
                )
    except Exception as exc:
        print(f"[dsh-headless] setup error: {exc}", file=sys.stderr)
        return 2

    with tempfile.TemporaryDirectory(prefix="dsh-headless-") as tmp_dir:
        cmd: list[str] = [dsh_exe, "--profile", "headless"]

        if patch_entries is not None:
            patch_path = pathlib.Path(tmp_dir) / "model.patch.yml"
            patch_path.write_text(
                yaml.safe_dump(patch_entries, allow_unicode=True, sort_keys=False),
                encoding="utf-8",
            )
            cmd.extend(["--patch", str(patch_path)])

        if args.dump_config:
            cmd.append("--dump-config")
        else:
            cmd.extend(
                [
                    "--permission-mode",
                    args.permission_mode,
                    "--approval-policy",
                    args.approval_policy,
                    "--json",
                ]
            )
            if args.session_id:
                cmd.extend(["--session-id", args.session_id])
            for extra_dir in args.add_dir:
                cmd.extend(["--add-dir", extra_dir])
            cmd.append("-")

        env = os.environ.copy()
        env.setdefault("PYTHONIOENCODING", "utf-8")
        env[RECURSION_ENV_VAR] = "1"

        result = _run_subprocess(
            cmd=cmd,
            prompt_text=prompt_text,
            cwd=args.cwd,
            env=env,
            raw_json_passthrough=args.json and not args.dump_config and not args.summary_json,
            parse_events=not args.dump_config,
            show_progress=args.progress and not args.dump_config,
            mirror_stderr=True,
            idle_timeout=0 if args.dump_config else args.idle_timeout,
        )

    returncode: int = result["returncode"]
    stdout_text: str = result["stdout"]
    stderr_text: str = result["stderr"]
    stalled: bool = result["stalled"]
    session_id: str | None = result["sessionId"]
    last_event: str | None = result["lastEvent"]

    if stalled:
        alert = (
            f"[dsh-headless] watchdog: no activity for {args.idle_timeout}s "
            f"(sessionId={session_id or 'unknown'}, lastEvent={last_event or 'none'})\n"
        )
        sys.stderr.write(alert)
        sys.stderr.flush()
        stderr_text = (stderr_text + alert) if stderr_text else alert

    if args.dump_config:
        if stdout_text:
            print(stdout_text, end="")
        return returncode

    if args.summary_json:
        summary = parse_ndjson_summary(stdout_text)
        if not summary["sessionId"] and session_id:
            summary["sessionId"] = session_id
        if returncode != 0:
            summary["exitCode"] = returncode
            if last_event:
                summary["lastEvent"] = last_event
            if stderr_text.strip():
                summary["stderr"] = stderr_text.strip()
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return returncode

    if args.json:
        # Raw NDJSON lines were already streamed during execution.
        return returncode

    # Default plain-text mode: emit only the final answer to stdout (0 noise).
    summary = parse_ndjson_summary(stdout_text)
    final_text = summary["finalText"]
    if final_text:
        sys.stdout.write(final_text)
        if not final_text.endswith("\n"):
            sys.stdout.write("\n")
        sys.stdout.flush()
    elif returncode == 0 and summary["eventCount"] == 0 and stdout_text:
        print(stdout_text, end="")
    elif returncode != 0:
        reason = summary.get("reason")
        if isinstance(reason, dict):
            err_msg = (reason.get("error") or {}).get("message")
            if isinstance(err_msg, str) and err_msg and err_msg not in stderr_text:
                print(f"[dsh-headless] error: {err_msg}", file=sys.stderr)

    return returncode


if __name__ == "__main__":
    raise SystemExit(main())
