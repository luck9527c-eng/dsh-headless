"""Offline unit tests for scripts/run_dsh.py."""

from __future__ import annotations

import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import yaml

SCRIPTS_DIR = pathlib.Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import run_dsh  # noqa: E402


SAMPLE_DESKTOP_PATCH = """\
# comment with !!js
- id: ui-settings
  config:
    expr: !!js process.cwd()
- id: llm-pi-ai
  name: "@deepseek-ai/dsh-llm-pi-ai"
  config:
    providers:
      alpha:
        apiKeyEnv: ALPHA_KEY
        models:
          - id: alpha-model-1
            reasoningEfforts:
              off: null
              high: high
              max: max
      beta:
        apiKeyEnv: BETA_KEY
        models:
          - id: beta-model-1
            reasoningEfforts:
              off: null
              max: max
- id: agent-default-model
  name: "@deepseek-ai/dsh-agent-default-model"
  config:
    provider: alpha
    model: alpha-model-1
    reasoningEffort: max
"""


class RunDshTests(unittest.TestCase):
    def test_yaml12_preserves_off_key_and_js_tag(self) -> None:
        loaded = yaml.load(SAMPLE_DESKTOP_PATCH, Loader=run_dsh._DshYamlLoader)
        self.assertEqual(loaded[0]["config"]["expr"], "process.cwd()")
        efforts = loaded[1]["config"]["providers"]["alpha"]["models"][0]["reasoningEfforts"]
        self.assertIn("off", efforts)
        self.assertNotIn(False, efforts)

    def test_build_model_patch_auto_discovers_desktop_default_and_isolates_provider(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            patch_file = pathlib.Path(tmp) / "cordis.patch.yml"
            patch_file.write_text(SAMPLE_DESKTOP_PATCH, encoding="utf-8")

            entries = run_dsh.build_model_patch(patch_file)

        by_id = {e["id"]: e for e in entries}
        self.assertFalse(by_id["credentials"]["disabled"])
        providers = by_id["llm-pi-ai"]["config"]["providers"]
        self.assertEqual(list(providers.keys()), ["alpha"])
        efforts = providers["alpha"]["models"][0]["reasoningEfforts"]
        self.assertEqual(list(efforts.keys()), ["off", "low", "high", "max"])
        self.assertEqual(efforts["low"], "low")
        self.assertEqual(
            by_id["agent-default-model"]["config"],
            {"provider": "alpha", "model": "alpha-model-1", "reasoningEffort": "max"},
        )

    def test_build_model_patch_explicit_provider_and_effort_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            patch_file = pathlib.Path(tmp) / "cordis.patch.yml"
            patch_file.write_text(SAMPLE_DESKTOP_PATCH, encoding="utf-8")

            entries = run_dsh.build_model_patch(patch_file, provider="beta", effort="low")

        by_id = {e["id"]: e for e in entries}
        self.assertEqual(list(by_id["llm-pi-ai"]["config"]["providers"].keys()), ["beta"])
        self.assertEqual(
            by_id["agent-default-model"]["config"],
            {"provider": "beta", "model": "beta-model-1", "reasoningEffort": "low"},
        )

    def test_format_event_summary_truncates_tool_input(self) -> None:
        long_cmd = "echo " + ("x" * 100)
        summary = run_dsh.format_event_summary(
            {"type": "tool_call", "tool": "pwsh", "input": {"command": long_cmd}}
        )
        assert summary is not None
        self.assertTrue(summary.startswith("tool pwsh(echo "))
        self.assertTrue(summary.endswith("...)"))

    def test_parse_ndjson_summary(self) -> None:
        ndjson = "\n".join(
            [
                json.dumps({"type": "session", "sessionId": "session-123"}),
                "not-json-line",
                json.dumps(
                    {
                        "type": "final",
                        "sessionId": "session-123",
                        "reason": {"kind": "completed"},
                        "text": "OK",
                    }
                ),
            ]
        )
        summary = run_dsh.parse_ndjson_summary(ndjson)
        self.assertEqual(
            summary,
            {
                "sessionId": "session-123",
                "finalText": "OK",
                "reason": {"kind": "completed"},
                "eventCount": 2,
            },
        )

    def test_anti_recursion_guard_blocks_nested_invocation(self) -> None:
        with mock.patch.dict(os.environ, {run_dsh.RECURSION_ENV_VAR: "1"}):
            stderr = io.StringIO()
            with mock.patch.object(sys, "stderr", stderr):
                rc = run_dsh.main(["--prompt", "hello"])
        self.assertEqual(rc, 3)
        self.assertIn("recursive invocation blocked", stderr.getvalue())

    def test_negative_idle_timeout_rejected(self) -> None:
        stderr = io.StringIO()
        with mock.patch.object(sys, "stderr", stderr):
            rc = run_dsh.main(["--idle-timeout", "-1", "--prompt", "hello"])
        self.assertEqual(rc, 2)
        self.assertIn("--idle-timeout", stderr.getvalue())

    def test_plain_mode_passes_internal_json_and_outputs_only_final_text(self) -> None:
        captured_calls: list[dict[str, object]] = []

        def fake_run(**kwargs: object) -> dict[str, object]:
            captured_calls.append(kwargs)
            return {
                "returncode": 0,
                "stdout": (
                    '{"type":"session","sessionId":"s-1"}\n'
                    '{"type":"final","sessionId":"s-1","reason":{"kind":"completed"},"text":"clean answer"}\n'
                ),
                "stderr": "",
                "stalled": False,
                "sessionId": "s-1",
                "lastEvent": "final (completed)",
            }

        clean_env = {k: v for k, v in os.environ.items() if k != run_dsh.RECURSION_ENV_VAR}
        with (
            mock.patch.dict(os.environ, clean_env, clear=True),
            mock.patch.object(run_dsh, "resolve_dsh_executable", return_value="dsh"),
            mock.patch.object(run_dsh, "_run_subprocess", side_effect=fake_run),
        ):
            stdout = io.StringIO()
            stderr = io.StringIO()
            with mock.patch.object(sys, "stdout", stdout), mock.patch.object(sys, "stderr", stderr):
                rc = run_dsh.main(
                    [
                        "--no-desktop-patch",
                        "--permission-mode",
                        "read-only",
                        "--prompt",
                        "audit",
                    ]
                )

        self.assertEqual(rc, 0)
        cmd = captured_calls[0]["cmd"]
        assert isinstance(cmd, list)
        self.assertIn("--json", cmd)
        self.assertIn("read-only", cmd)
        self.assertIn("never", cmd)
        self.assertFalse(captured_calls[0]["show_progress"])
        self.assertEqual(captured_calls[0]["idle_timeout"], run_dsh.DEFAULT_IDLE_TIMEOUT_SECONDS)
        self.assertEqual(stdout.getvalue(), "clean answer\n")
        self.assertEqual(stderr.getvalue(), "")

    def test_watchdog_stall_alerts_with_session_id_and_last_event(self) -> None:
        def fake_run(**kwargs: object) -> dict[str, object]:
            return {
                "returncode": 124,
                "stdout": '{"type":"session","sessionId":"s-stalled"}\n',
                "stderr": "",
                "stalled": True,
                "sessionId": "s-stalled",
                "lastEvent": "tool pwsh(npm test)",
            }

        clean_env = {k: v for k, v in os.environ.items() if k != run_dsh.RECURSION_ENV_VAR}
        with (
            mock.patch.dict(os.environ, clean_env, clear=True),
            mock.patch.object(run_dsh, "resolve_dsh_executable", return_value="dsh"),
            mock.patch.object(run_dsh, "_run_subprocess", side_effect=fake_run),
        ):
            stdout = io.StringIO()
            stderr = io.StringIO()
            with mock.patch.object(sys, "stdout", stdout), mock.patch.object(sys, "stderr", stderr):
                rc = run_dsh.main(
                    ["--no-desktop-patch", "--idle-timeout", "120", "--summary-json", "--prompt", "hi"]
                )

        self.assertEqual(rc, 124)
        self.assertIn("watchdog: no activity for 120s", stderr.getvalue())
        self.assertIn("s-stalled", stderr.getvalue())
        self.assertIn("tool pwsh(npm test)", stderr.getvalue())
        parsed = json.loads(stdout.getvalue())
        self.assertEqual(parsed["exitCode"], 124)
        self.assertEqual(parsed["sessionId"], "s-stalled")
        self.assertEqual(parsed["lastEvent"], "tool pwsh(npm test)")

    def test_run_subprocess_silent_while_healthy_and_detects_stall(self) -> None:
        import time as _real_time

        now_val = [0.0]
        killed = [False]

        class FakePopen:
            pid = 99999

            def __init__(self, *args: object, **kwargs: object) -> None:
                self.stdin = io.StringIO()
                self.stdout = io.StringIO(
                    '{"type":"session","sessionId":"s-abc"}\n'
                    '{"type":"tool_call","tool":"read","input":{"file_path":"a.py"}}\n'
                )
                self.stderr = io.StringIO("")
                self.calls = 0

            def wait(self, timeout: float | None = None) -> int:
                self.calls += 1
                if self.calls == 1:
                    _real_time.sleep(0.02)
                    now_val[0] = 15.0
                    raise subprocess.TimeoutExpired(cmd="dsh", timeout=timeout or 1)
                return 0

        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()
        with (
            mock.patch.object(subprocess, "Popen", FakePopen),
            mock.patch.object(run_dsh.time, "monotonic", side_effect=lambda: now_val[0]),
            mock.patch.object(
                run_dsh, "_terminate_process_tree", side_effect=lambda proc: killed.__setitem__(0, True)
            ),
            mock.patch.object(sys, "stdout", stdout_buf),
            mock.patch.object(sys, "stderr", stderr_buf),
        ):
            res = run_dsh._run_subprocess(
                cmd=["dsh"],
                prompt_text="hi",
                cwd=".",
                env={},
                raw_json_passthrough=False,
                parse_events=True,
                show_progress=False,
                mirror_stderr=True,
                idle_timeout=10,
                sessions_dir=pathlib.Path("/nonexistent-sessions-dir"),
            )

        self.assertTrue(killed[0])
        self.assertTrue(res["stalled"])
        self.assertEqual(res["returncode"], 124)
        self.assertEqual(res["sessionId"], "s-abc")
        self.assertEqual(res["lastEvent"], "tool read(a.py)")
        self.assertEqual(stdout_buf.getvalue(), "")
        self.assertEqual(stderr_buf.getvalue(), "")

    def test_run_subprocess_progress_flag_prints_semantic_lines(self) -> None:
        class FakePopen:
            def __init__(self, *args: object, **kwargs: object) -> None:
                self.stdin = io.StringIO()
                self.stdout = io.StringIO(
                    '{"type":"session","sessionId":"s-p"}\n'
                    '{"type":"tool_call","tool":"read","input":{"file_path":"SKILL.md"}}\n'
                    '{"type":"final","sessionId":"s-p","reason":{"kind":"completed"},"text":"OK"}\n'
                )
                self.stderr = io.StringIO("")

            def wait(self, timeout: float | None = None) -> int:
                return 0

        stderr_buf = io.StringIO()
        with (
            mock.patch.object(subprocess, "Popen", FakePopen),
            mock.patch.object(sys, "stderr", stderr_buf),
        ):
            res = run_dsh._run_subprocess(
                cmd=["dsh"],
                prompt_text="hi",
                cwd=".",
                env={},
                raw_json_passthrough=False,
                parse_events=True,
                show_progress=True,
                mirror_stderr=True,
                idle_timeout=600,
                sessions_dir=pathlib.Path("/nonexistent-sessions-dir"),
            )

        self.assertEqual(res["returncode"], 0)
        self.assertIn("session s-p", stderr_buf.getvalue())
        self.assertIn("tool read(SKILL.md)", stderr_buf.getvalue())
        self.assertIn("final (completed)", stderr_buf.getvalue())

    def test_build_model_patch_supports_official_deepseek_without_llm_pi_ai(self) -> None:
        official_patch = """\
- id: agent-default-model
  name: "@deepseek-ai/dsh-agent-default-model"
  config:
    provider: deepseek-official
    model: deepseek-flash
"""
        with tempfile.TemporaryDirectory() as tmp:
            patch_file = pathlib.Path(tmp) / "cordis.patch.yml"
            patch_file.write_text(official_patch, encoding="utf-8")

            entries = run_dsh.build_model_patch(patch_file)
            with self.assertRaises(KeyError):
                run_dsh.build_model_patch(patch_file, provider="nonexistent-custom")

        by_id = {e["id"]: e for e in entries}
        self.assertFalse(by_id["credentials"]["disabled"])
        self.assertNotIn("llm-pi-ai", by_id)
        self.assertEqual(
            by_id["agent-default-model"]["config"],
            {"provider": "deepseek-official", "model": "deepseek-flash"},
        )

    def test_plain_mode_empty_final_text_does_not_leak_raw_ndjson(self) -> None:
        def fake_run(**kwargs: object) -> dict[str, object]:
            return {
                "returncode": 0,
                "stdout": (
                    '{"type":"session","sessionId":"s-empty"}\n'
                    '{"type":"tool_result","status":"completed","result":"HUGE SECRET OUTPUT"}\n'
                    '{"type":"final","sessionId":"s-empty","reason":{"kind":"completed"},"text":""}\n'
                ),
                "stderr": "",
                "stalled": False,
                "sessionId": "s-empty",
                "lastEvent": "final (completed)",
            }

        clean_env = {k: v for k, v in os.environ.items() if k != run_dsh.RECURSION_ENV_VAR}
        with (
            mock.patch.dict(os.environ, clean_env, clear=True),
            mock.patch.object(run_dsh, "resolve_dsh_executable", return_value="dsh"),
            mock.patch.object(run_dsh, "_run_subprocess", side_effect=fake_run),
        ):
            stdout = io.StringIO()
            stderr = io.StringIO()
            with mock.patch.object(sys, "stdout", stdout), mock.patch.object(sys, "stderr", stderr):
                rc = run_dsh.main(["--no-desktop-patch", "--prompt", "edit file silently"])

        self.assertEqual(rc, 0)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), "")

    def test_nonexistent_cwd_returns_setup_error_code_2(self) -> None:
        clean_env = {k: v for k, v in os.environ.items() if k != run_dsh.RECURSION_ENV_VAR}
        with mock.patch.dict(os.environ, clean_env, clear=True):
            stderr = io.StringIO()
            with mock.patch.object(sys, "stderr", stderr):
                rc = run_dsh.main(
                    ["--no-desktop-patch", "--cwd", "/definitely-does-not-exist-xyz", "--prompt", "hi"]
                )
        self.assertEqual(rc, 2)
        self.assertIn("Working directory not found", stderr.getvalue())

    def test_dsh_home_env_is_respected(self) -> None:
        with mock.patch.dict(os.environ, {"DSH_HOME": "/custom/dsh-home"}):
            self.assertEqual(
                run_dsh.default_desktop_patch_path(),
                pathlib.Path("/custom/dsh-home/profiles/desktop/cordis.patch.yml"),
            )
            self.assertEqual(
                run_dsh.default_sessions_dir(),
                pathlib.Path("/custom/dsh-home/sessions"),
            )

    def test_effort_omitted_when_model_declares_no_reasoning_efforts(self) -> None:
        patch_yaml = """\
- id: llm-pi-ai
  config:
    providers:
      relay:
        models:
          - id: gpt-plain
          - id: deepseek-chat-plain
"""
        with tempfile.TemporaryDirectory() as tmp:
            patch_file = pathlib.Path(tmp) / "cordis.patch.yml"
            patch_file.write_text(patch_yaml, encoding="utf-8")

            entries = run_dsh.build_model_patch(patch_file)

        by_id = {e["id"]: e for e in entries}
        # Prefers deepseek model and omits reasoningEffort because none is declared.
        self.assertEqual(
            by_id["agent-default-model"]["config"],
            {"provider": "relay", "model": "deepseek-chat-plain"},
        )

    def test_effort_falls_back_to_high_when_max_not_supported(self) -> None:
        patch_yaml = """\
- id: llm-pi-ai
  config:
    providers:
      relay:
        models:
          - id: deepseek-v4
            reasoningEfforts:
              off: null
              high: high
"""
        with tempfile.TemporaryDirectory() as tmp:
            patch_file = pathlib.Path(tmp) / "cordis.patch.yml"
            patch_file.write_text(patch_yaml, encoding="utf-8")

            entries = run_dsh.build_model_patch(patch_file)

        by_id = {e["id"]: e for e in entries}
        self.assertEqual(
            by_id["agent-default-model"]["config"],
            {"provider": "relay", "model": "deepseek-v4", "reasoningEffort": "high"},
        )

    def test_existing_headless_patch_is_respected_without_overriding(self) -> None:
        captured_calls: list[dict[str, object]] = []

        def fake_run(**kwargs: object) -> dict[str, object]:
            captured_calls.append(kwargs)
            return {
                "returncode": 0,
                "stdout": '{"type":"final","sessionId":"s-h","reason":{"kind":"completed"},"text":"OK"}\n',
                "stderr": "",
                "stalled": False,
                "sessionId": "s-h",
                "lastEvent": "final (completed)",
            }

        with tempfile.TemporaryDirectory() as tmp:
            headless_dir = pathlib.Path(tmp) / "profiles" / "headless"
            headless_dir.mkdir(parents=True)
            (headless_dir / "cordis.patch.yml").write_text(
                '- id: agent-default-model\n  config:\n    provider: deepseek-official\n',
                encoding="utf-8",
            )
            clean_env = {
                k: v for k, v in os.environ.items() if k != run_dsh.RECURSION_ENV_VAR
            }
            clean_env["DSH_HOME"] = tmp
            with (
                mock.patch.dict(os.environ, clean_env, clear=True),
                mock.patch.object(run_dsh, "resolve_dsh_executable", return_value="dsh"),
                mock.patch.object(run_dsh, "_run_subprocess", side_effect=fake_run),
            ):
                stdout = io.StringIO()
                with mock.patch.object(sys, "stdout", stdout):
                    rc = run_dsh.main(["--prompt", "hi"])

        self.assertEqual(rc, 0)
        cmd = captured_calls[0]["cmd"]
        assert isinstance(cmd, list)
        self.assertNotIn("--patch", cmd)

    def test_missing_desktop_patch_falls_back_to_native_headless_smoothly(self) -> None:
        captured_calls: list[dict[str, object]] = []

        def fake_run(**kwargs: object) -> dict[str, object]:
            captured_calls.append(kwargs)
            return {
                "returncode": 0,
                "stdout": '{"type":"final","sessionId":"s-cli","reason":{"kind":"completed"},"text":"OK"}\n',
                "stderr": "",
                "stalled": False,
                "sessionId": "s-cli",
                "lastEvent": "final (completed)",
            }

        with tempfile.TemporaryDirectory() as tmp:
            clean_env = {
                k: v for k, v in os.environ.items() if k != run_dsh.RECURSION_ENV_VAR
            }
            clean_env["DSH_HOME"] = tmp
            with (
                mock.patch.dict(os.environ, clean_env, clear=True),
                mock.patch.object(run_dsh, "resolve_dsh_executable", return_value="dsh"),
                mock.patch.object(run_dsh, "_run_subprocess", side_effect=fake_run),
            ):
                stdout = io.StringIO()
                with mock.patch.object(sys, "stdout", stdout):
                    rc = run_dsh.main(["--prompt", "hi"])

        self.assertEqual(rc, 0)
        self.assertEqual(stdout.getvalue(), "OK\n")


if __name__ == "__main__":
    unittest.main()
