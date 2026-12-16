---
name: dsh-headless
description: >-
  Drive local DeepSeek Harness (`dsh --profile headless`) as a non-interactive
  agent worker via `scripts/run_dsh.py`. Use when: (1) the user explicitly asks
  to run or delegate work to `dsh` / DeepSeek Harness; (2) a second opinion is
  valuable (independent code review, bug diagnosis, or design comparison); or
  (3) offloading self-contained subtasks to save the primary context window.
---

# Driving `dsh` Headless

Execute tasks through `scripts/run_dsh.py` (resolve path relative to this skill's directory), which wraps `dsh --profile headless` safely on Windows/POSIX: UTF-8 `stdin` piping, `--permission-mode danger-full-access` + `--approval-policy never` by default, anti-recursion guard (`DSH_HEADLESS_ACTIVE=1`), an internal silent watchdog (zero progress noise in caller context; trips with `sessionId` + `lastEvent` only after `--idle-timeout` seconds of total inactivity), and an ephemeral `--patch` enabling local credentials plus the user's desktop `agent-default-model` / `llm-pi-ai` provider (with `low` effort injected) without copying secrets.

## Workflow

1. **Write a self-contained prompt**
   Unless resuming with `--session-id`, `dsh` starts with no conversation history. Include target file paths, scope, constraints, and desired output format. Instruct `dsh` not to delegate back to `dsh-headless`.

2. **Invoke `scripts/run_dsh.py` in the target workspace**
   Prefer `--prompt-file` or UTF-8 `stdin` for long/multiline prompts to avoid shell quoting issues. Run long tasks asynchronously via your shell/command tool without wrapping `dsh` in a short wall-clock kill timeout; the built-in watchdog keeps `stdout`/`stderr` completely silent while `dsh` is active and only alerts if `dsh` stalls.

   Single-shot (plain `stdout` result):
   ```powershell
   @'
   Review src/auth.ts for token refresh race conditions and list concrete fixes.
   '@ | python "<skill_dir>/scripts/run_dsh.py" --cwd "D:/path/to/repo"
   ```

   Multi-turn workflow (capture `sessionId` first, then resume):
   ```powershell
   # Turn 1: returns JSON with sessionId, finalText, reason
   python "<skill_dir>/scripts/run_dsh.py" --cwd "D:/path/to/repo" --summary-json --prompt "Audit module X"

   # Turn 2+: resume the same session
   python "<skill_dir>/scripts/run_dsh.py" --cwd "D:/path/to/repo" --session-id "<sessionId>" --prompt "Apply fix #1 and run tests"
   ```

   Optional flags:
   - `--prompt-file <path>`: read UTF-8 task prompt from file.
   - `--permission-mode <read-only|workspace-write|danger-full-access>`: override sandbox preset (default `danger-full-access`).
   - `--approval-policy <ask|never>`: approval behavior (default `never`).
   - `--add-dir <path>`: repeatable `--add-dir` passthrough.
   - `--json` / `--summary-json`: raw NDJSON stream or compact JSON summary (`sessionId`, `finalText`, `reason`, plus `exitCode`/`lastEvent`/`stderr` on error).
   - `--idle-timeout <seconds>`: watchdog inactivity limit across events, stderr, and session writes (default `600`, `0` disables).
   - `--progress`: print semantic step/tool progress to `stderr` for manual debugging (off by default to avoid polluting caller context).
   - `--provider <id>` / `--model <id>` / `--effort <off|low|high|max>`: override desktop defaults (`DSH_HEADLESS_*` env vars also supported; works with both custom `llm-pi-ai` providers and built-in `deepseek-official`).
   - `--no-desktop-patch`: skip `$DSH_HOME/profiles/desktop/cordis.patch.yml` and run native `headless`.
   - `--dump-config`: print composed `dsh` config without executing a task (useful for troubleshooting).

3. **Handle results and failures**
   - Exit code `0` means normal completion; inspect `stdout` (and `reason.kind` when using `--summary-json`).
   - On non-zero exit (including watchdog exit `124`, which reports `sessionId` and `lastEvent`), fail fast and report the exact exit code, `sessionId`, and `stderr` to the user. Never silently switch to another provider.
