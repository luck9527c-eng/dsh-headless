#!/usr/bin/env python3
"""Run `dsh --profile headless` safely with desktop model config, UTF-8 stdin, and heartbeat."""

from __future__ import annotations

import argparse
import copy
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

import yaml

DEFAULT_DESKTOP_PATCH = pathlib.Path.home() / ".dsh" / "profiles" / "desktop" / "cordis.patch.yml"
DEFAULT_EFFORT = "max"
DEFAULT_HEARTBEAT_SECONDS = 30
PERMISSION_MODES = ("read-only", "workspace-write", "danger-full-access")
APPROVAL_POLICIES = ("ask", "never")
RECURSION_ENV_VAR = "DSH_HEADLESS_ACTIVE"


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


def _first_model_id(provider_cfg: dict[str, Any]) -> str | None:
    models = provider_cfg.get("models")
    if isinstance(models, list):
        for entry in models:
            if isinstance(entry, dict) and isinstance(entry.get("id"), str) and entry["id"]:
                return entry["id"]
    return None


def build_model_patch(
    desktop_patch_path: pathlib.Path,
    provider: str | None = None,
    model: str | None = None,
    effort: str | None = None,
) -> list[dict[str, Any]]:
    """Extract only the target provider from desktop patch and configure default model."""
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

    if not providers:
        raise ValueError(f"No `llm-pi-ai` providers found in {desktop_patch_path}")

    resolved_provider = provider or desktop_default.get("provider")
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
            resolved_model = _first_model_id(provider_cfg)
    if not resolved_model:
        raise ValueError(
            f"Cannot infer model for provider '{resolved_provider}'; pass --model."
        )

    resolved_effort = effort or desktop_default.get("reasoningEffort") or DEFAULT_EFFORT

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
            "config": {
                "provider": resolved_provider,
                "model": resolved_model,
                "reasoningEffort": resolved_effort,
            },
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


def parse_ndjson_summary(stdout_text: str) -> dict[str, Any]:
    """Extract sessionId, final text, and reason from `dsh --json` NDJSON output."""
    events: list[dict[str, Any]] = []
    session_id: str | None = None
    final_text: str | None = None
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
        if obj.get("type") == "final":
            if isinstance(obj.get("text"), str):
                final_text = obj["text"]
            if "reason" in obj:
                reason = obj["reason"]

    return {
        "sessionId": session_id,
        "finalText": final_text,
        "reason": reason,
        "eventCount": len(events),
    }


def _terminate_process_tree(proc: Any) -> None:
    """Terminate dsh and any child processes cleanly on interrupt."""
    if sys.platform == "win32" and getattr(proc, "pid", None):
        subprocess.run(
            ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        return
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def _drain_stream(
    pipe: Any,
    chunks: list[str],
    state: dict[str, Any],
    state_lock: threading.Lock,
    mirror_to: Any = None,
    stderr_lock: threading.Lock | None = None,
    count_lines: bool = False,
) -> None:
    """Read text lines from a subprocess pipe until EOF while updating activity timestamps."""
    if pipe is None:
        return
    try:
        for line in iter(pipe.readline, ""):
            chunks.append(line)
            with state_lock:
                state["last_activity"] = time.monotonic()
                if count_lines and line.strip():
                    state["stdout_lines"] += 1
            if mirror_to is not None:
                if stderr_lock is not None:
                    with stderr_lock:
                        mirror_to.write(line)
                        mirror_to.flush()
                else:
                    mirror_to.write(line)
                    mirror_to.flush()
    finally:
        pipe.close()


def _run_subprocess(
    cmd: list[str],
    prompt_text: str | None,
    cwd: str,
    env: dict[str, str],
    stream_stderr: bool,
    heartbeat_seconds: int,
) -> tuple[int, str, str]:
    """Run dsh without a hard timeout, streaming stderr and emitting periodic heartbeats."""
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE if prompt_text is not None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=cwd,
        env=env,
    )

    stdout_chunks: list[str] = []
    stderr_chunks: list[str] = []
    start_time = time.monotonic()
    state_lock = threading.Lock()
    stderr_lock = threading.Lock()
    state: dict[str, Any] = {
        "last_activity": start_time,
        "stdout_lines": 0,
    }

    t_out = threading.Thread(
        target=_drain_stream,
        args=(proc.stdout, stdout_chunks, state, state_lock, None, None, True),
        daemon=True,
    )
    t_err = threading.Thread(
        target=_drain_stream,
        args=(
            proc.stderr,
            stderr_chunks,
            state,
            state_lock,
            sys.stderr if stream_stderr else None,
            stderr_lock,
            False,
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
        except BrokenPipeError:
            pass

    last_heartbeat = start_time
    try:
        while True:
            try:
                poll_interval = 1.0 if heartbeat_seconds > 0 else None
                returncode = proc.wait(timeout=poll_interval)
                break
            except subprocess.TimeoutExpired:
                now = time.monotonic()
                with state_lock:
                    idle_for = now - state["last_activity"]
                    events_seen = state["stdout_lines"]
                if (
                    heartbeat_seconds > 0
                    and (now - last_heartbeat) >= heartbeat_seconds
                    and idle_for >= heartbeat_seconds
                ):
                    elapsed = int(now - start_time)
                    msg = f"[dsh-headless] heartbeat: running ({elapsed}s elapsed"
                    if events_seen > 0:
                        msg += f", {events_seen} output lines"
                    msg += ")\n"
                    with stderr_lock:
                        sys.stderr.write(msg)
                        sys.stderr.flush()
                    last_heartbeat = now
    except KeyboardInterrupt:
        _terminate_process_tree(proc)
        t_out.join(timeout=2)
        t_err.join(timeout=2)
        return 130, "".join(stdout_chunks), "".join(stderr_chunks)

    t_out.join(timeout=2)
    t_err.join(timeout=2)
    return returncode, "".join(stdout_chunks), "".join(stderr_chunks)


def build_arg_parser() -> argparse.ArgumentParser:
    """Create CLI argument parser."""
    parser = argparse.ArgumentParser(
        description="Invoke `dsh --profile headless` safely with optional desktop model config."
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
    parser.add_argument("--json", action="store_true", help="Pass --json to dsh for NDJSON output.")
    parser.add_argument(
        "--summary-json",
        action="store_true",
        help="Implies --json; emits compact JSON with extracted sessionId and finalText.",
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
        "--no-stream-stderr",
        action="store_true",
        help="Buffer dsh stderr until exit instead of streaming live diagnostics.",
    )
    parser.add_argument(
        "--heartbeat",
        type=int,
        default=DEFAULT_HEARTBEAT_SECONDS,
        help=f"Heartbeat interval in seconds on stderr while idle (default: {DEFAULT_HEARTBEAT_SECONDS}, 0 disables).",
    )
    parser.add_argument(
        "--provider",
        default=os.environ.get("DSH_HEADLESS_PROVIDER"),
        help="Provider id under desktop `llm-pi-ai` (defaults to desktop `agent-default-model`).",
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
        default=os.environ.get("DSH_HEADLESS_DESKTOP_PATCH") or str(DEFAULT_DESKTOP_PATCH),
        help="Path to desktop cordis.patch.yml.",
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
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.heartbeat < 0:
        print("[dsh-headless] setup error: --heartbeat must be >= 0.", file=sys.stderr)
        return 2

    if os.environ.get(RECURSION_ENV_VAR) == "1":
        print(
            f"[dsh-headless] recursive invocation blocked ({RECURSION_ENV_VAR}=1).",
            file=sys.stderr,
        )
        return 3

    try:
        dsh_exe = resolve_dsh_executable()
        prompt_text = read_prompt(args)
        patch_entries = (
            None
            if args.no_desktop_patch
            else build_model_patch(
                pathlib.Path(args.desktop_patch),
                args.provider,
                args.model,
                args.effort,
            )
        )
    except Exception as exc:
        print(f"[dsh-headless] setup error: {exc}", file=sys.stderr)
        return 2

    use_json = args.json or args.summary_json
    stream_stderr = not args.no_stream_stderr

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
                ]
            )
            if use_json:
                cmd.append("--json")
            if args.session_id:
                cmd.extend(["--session-id", args.session_id])
            for extra_dir in args.add_dir:
                cmd.extend(["--add-dir", extra_dir])
            cmd.append("-")

        env = os.environ.copy()
        env.setdefault("PYTHONIOENCODING", "utf-8")
        env[RECURSION_ENV_VAR] = "1"

        returncode, stdout_text, stderr_text = _run_subprocess(
            cmd=cmd,
            prompt_text=prompt_text,
            cwd=args.cwd,
            env=env,
            stream_stderr=stream_stderr,
            heartbeat_seconds=0 if args.dump_config else args.heartbeat,
        )

    if not stream_stderr and stderr_text:
        print(stderr_text, file=sys.stderr, end="")

    if args.summary_json:
        summary = parse_ndjson_summary(stdout_text)
        if returncode != 0:
            summary["exitCode"] = returncode
            if stderr_text.strip():
                summary["stderr"] = stderr_text.strip()
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    elif stdout_text:
        print(stdout_text, end="")

    return returncode


if __name__ == "__main__":
    raise SystemExit(main())
