# dsh-headless — AI Setup & Operations Guide

Repository: `https://github.com/luck9527c-eng/dsh-headless`

Use this document when installing, adapting, verifying, or operating the `dsh-headless` skill on a user's machine.

---

## 1. Purpose & Architecture

`dsh-headless` wraps `dsh --profile headless` via `scripts/run_dsh.py` so an orchestrating agent can delegate tasks to local DeepSeek Harness non-interactively.

Why the wrapper exists (do not bypass it with raw `dsh` CLI args unless intentionally testing):
1. `dsh --profile desktop` fails in CLI (`profile "desktop" is managed exclusively by the Electron application`).
2. `dsh --profile headless` disables `@deepseek-ai/dsh-credentials-local` by default, causing `MISSING_CREDENTIAL` for providers that rely on `~/.dsh/.credentials.yaml`.
3. On Windows, `dsh` resolves to `dsh.cmd`; passing multiline prompts, Chinese text, quotes, or `$variables` as positional arguments corrupts escaping or hits encoding issues. `run_dsh.py` pipes UTF-8 via `stdin` (`-`) and reconfigures stdout/stderr to UTF-8.
4. Model resolution is designed to minimize first-run config errors:
   - Respects `$DSH_HOME` (default `~/.dsh`).
   - If `$DSH_HOME/profiles/headless/cordis.patch.yml` already configures `llm-pi-ai` or `agent-default-model` (and no CLI override is given), `run_dsh.py` respects it directly.
   - Otherwise, if `desktop/cordis.patch.yml` exists, it auto-discovers `agent-default-model` (preferring DeepSeek models if unspecified), isolates only the target `llm-pi-ai` provider (or uses built-in `deepseek-official`), enables `credentials`, injects `low: "low"` only into models declaring `reasoningEfforts`, and **omits** `reasoningEffort` for models that do not declare `reasoningEfforts` (preventing `UNSUPPORTED_REASONING_EFFORT`).
   - If no `desktop/cordis.patch.yml` exists (pure CLI install), it smoothly falls back to native `headless` + `credentials` instead of failing. No API keys are stored in the skill directory.

---

## 2. Installation & Verification Procedure

Complete all steps in order before declaring the skill ready.

### Step 1: Check Prerequisites
Run non-mutating checks first:
- `dsh --version` and `dsh --profile headless --help` (confirm `dsh` is in `PATH`).
- `python --version` (requires 3.10+) and `python -c "import yaml"` (install `pip install pyyaml` if missing).
- Check whether `~/.dsh/profiles/desktop/cordis.patch.yml` exists. If absent, confirm whether the user wants `--no-desktop-patch` (native `headless` + env credentials) or a custom `--desktop-patch`.

### Step 2: Place the Skill Directory
Install into the user's active skill discovery location:
- Global (e.g. Antigravity): `~/.agents/skills/dsh-headless` (verify `~/.gemini/config/skills.json` includes it if applicable).
- Or project-local: `<repo>/.agents/skills/dsh-headless` (or `.agent/skills/dsh-headless`).

Do **not** commit `__pycache__/` or secrets into the skill folder.

### Step 3: Check Default Provider/Model Override (Optional)
`scripts/run_dsh.py` auto-discovers `agent-default-model` from `~/.dsh/profiles/desktop/cordis.patch.yml` automatically—no code edits are needed when the user's desktop default is already what they want.
If they want a different headless default, either:
- Set `DSH_HEADLESS_PROVIDER`, `DSH_HEADLESS_MODEL`, `DSH_HEADLESS_EFFORT`, `DSH_HEADLESS_DESKTOP_PATCH`, or
- Pass `--provider`, `--model`, `--effort` at runtime.

Never print or copy raw API keys from `desktop/cordis.patch.yml` or `~/.dsh/.credentials.yaml`.

### Step 4: Verify Without Guessing
1. **Run offline unit tests**:
   ```bash
   python -m unittest discover -s "<skill_dir>/tests" -v
   ```
2. **Dry-run config composition** (no LLM call):
   ```bash
   python "<skill_dir>/scripts/run_dsh.py" --dump-config
   ```
   Confirm `credentials` has `disabled: false`, `agent-default-model` shows the expected `provider`/`model`/`reasoningEffort`, and `llm-pi-ai` contains only the intended provider.
3. **Live smoke test**:
   ```bash
   python "<skill_dir>/scripts/run_dsh.py" --summary-json --prompt "Reply with exactly OK"
   ```
   Confirm exit code `0`, `finalText` is `"OK"`, and `reason.kind` is `"completed"`.
4. **Verify `low` tier** (if needed):
   ```bash
   python "<skill_dir>/scripts/run_dsh.py" --effort low --summary-json --prompt "Reply with exactly OK"
   ```

### Step 5: Post-Setup Cleanup (Save Tokens & Keep Skill Lean)
Once Step 4 passes, clean up setup/human documentation inside `<skill_dir>` so agents inspecting the skill folder never waste context tokens reading `README.md` or `README_AI.md`:
- **Standard install (no `git pull` needed)**: Delete `README.md`, `README_AI.md`, and `.git/` (and optionally `tests/`), keeping only `SKILL.md` and `scripts/run_dsh.py` as the active runtime skill.
- **If the user explicitly wants to keep `.git` for future `git pull` updates**: Keep `README.md` / `README_AI.md` untouched (or run `git update-index --assume-unchanged` only if requested) so the working tree stays clean.

---

## 3. Critical Constraints & Gotchas for AI Agents

- **Anti-recursion guard (`DSH_HEADLESS_ACTIVE=1`)**: `dsh` also reads `~/.agents/skills/`. `run_dsh.py` sets `DSH_HEADLESS_ACTIVE=1` on child processes and aborts with exit code `3` if invoked recursively. Still instruct `dsh` not to delegate back to `dsh-headless`.
- **YAML 1.2 vs YAML 1.1 (`off` key trap)**: `dsh` uses YAML 1.2 where `off` is a string; PyYAML defaults to YAML 1.1 where unquoted `off` becomes boolean `False` (which fails `dsh` schema validation as `{"false": null}`). `_DshYamlLoader` in `run_dsh.py` overrides the boolean resolver to YAML 1.2 (`true`/`false` only) and tolerates `!!js` tags—preserve this loader if editing `run_dsh.py`.
- **`reasoningEfforts.low` injection**: `_inject_low_effort` adds `low: "low"` into each model's `reasoningEfforts` dict if missing so `--effort low` never fails with `UNSUPPORTED_REASONING_EFFORT`.
- **Permissions & approvals**: Defaults are `--permission-mode danger-full-access --approval-policy never` so headless runs never hang on interactive approval prompts (`ask`). Use `--permission-mode read-only` (kept non-interactive via `--approval-policy never`) for untrusted read-only audits.
- **No silent provider fallback**: If the configured provider fails (network unreachable, auth error, non-zero exit), report the exact exit code and `stderr` directly to the user. Never silently switch to another provider.
- **Silent internal watchdog (zero caller context pollution)**: `run_dsh.py` runs `dsh` internally with `--json` and monitors stdout NDJSON events, `stderr`, and `~/.dsh/sessions/` writes in the background without printing heartbeat/progress lines to the caller. Normal runs emit only the clean final answer (or `--summary-json`) with zero process noise. Only if `dsh` has zero activity for `--idle-timeout` seconds (default `600`, `0` disables) does the watchdog kill the process tree and report `sessionId` + `lastEvent` (exit `124`) so the caller can resume or diagnose. Never pass `--progress` in normal agent calls (reserve it for manual terminal debugging).
- **Multi-turn continuation**: Use `--summary-json` on turn 1 to capture `sessionId`, then pass `--session-id <id>` on follow-up turns. On non-zero exit with `--summary-json`, `exitCode`, `lastEvent`, and `stderr` are included in the emitted JSON.
