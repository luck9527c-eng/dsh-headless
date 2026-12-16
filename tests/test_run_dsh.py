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

    def test_negative_heartbeat_rejected(self) -> None:
        stderr = io.StringIO()
        with mock.patch.object(sys, "stderr", stderr):
            rc = run_dsh.main(["--heartbeat", "-1", "--prompt", "hello"])
        self.assertEqual(rc, 2)
        self.assertIn("--heartbeat", stderr.getvalue())

    def test_no_desktop_patch_and_read_only_permission_flags(self) -> None:
        captured_calls: list[dict[str, object]] = []

        def fake_run(**kwargs: object) -> tuple[int, str, str]:
            captured_calls.append(kwargs)
            return 0, '{"type":"final","sessionId":"s-1","reason":{"kind":"completed"},"text":"done"}\n', ""

        clean_env = {k: v for k, v in os.environ.items() if k != run_dsh.RECURSION_ENV_VAR}
        with (
            mock.patch.dict(os.environ, clean_env, clear=True),
            mock.patch.object(run_dsh, "resolve_dsh_executable", return_value="dsh"),
            mock.patch.object(run_dsh, "_run_subprocess", side_effect=fake_run),
        ):
            stdout = io.StringIO()
            with mock.patch.object(sys, "stdout", stdout):
                rc = run_dsh.main(
                    [
                        "--no-desktop-patch",
                        "--permission-mode",
                        "read-only",
                        "--summary-json",
                        "--prompt",
                        "audit",
                    ]
                )

        self.assertEqual(rc, 0)
        cmd = captured_calls[0]["cmd"]
        assert isinstance(cmd, list)
        self.assertNotIn("--patch", cmd)
        self.assertIn("read-only", cmd)
        self.assertIn("--approval-policy", cmd)
        self.assertIn("never", cmd)
        self.assertTrue(captured_calls[0]["stream_stderr"])
        self.assertEqual(captured_calls[0]["heartbeat_seconds"], run_dsh.DEFAULT_HEARTBEAT_SECONDS)
        self.assertEqual(captured_calls[0]["env"][run_dsh.RECURSION_ENV_VAR], "1")
        parsed = json.loads(stdout.getvalue())
        self.assertEqual(parsed["finalText"], "done")

    def test_summary_json_includes_error_metadata_on_nonzero_exit(self) -> None:
        def fake_run(**kwargs: object) -> tuple[int, str, str]:
            return (
                1,
                '{"type":"final","sessionId":"s-err","reason":{"kind":"error"},"text":""}\n',
                "dsh: boom\n",
            )

        clean_env = {k: v for k, v in os.environ.items() if k != run_dsh.RECURSION_ENV_VAR}
        with (
            mock.patch.dict(os.environ, clean_env, clear=True),
            mock.patch.object(run_dsh, "resolve_dsh_executable", return_value="dsh"),
            mock.patch.object(run_dsh, "_run_subprocess", side_effect=fake_run),
        ):
            stdout = io.StringIO()
            stderr = io.StringIO()
            with mock.patch.object(sys, "stdout", stdout), mock.patch.object(sys, "stderr", stderr):
                rc = run_dsh.main(["--no-desktop-patch", "--summary-json", "--prompt", "hi"])

        self.assertEqual(rc, 1)
        parsed = json.loads(stdout.getvalue())
        self.assertEqual(parsed["exitCode"], 1)
        self.assertEqual(parsed["sessionId"], "s-err")
        self.assertEqual(parsed["stderr"], "dsh: boom")

    def test_run_subprocess_emits_heartbeat_while_idle_and_completes(self) -> None:
        now_val = [0.0]

        class FakePopen:
            def __init__(self, *args: object, **kwargs: object) -> None:
                self.stdin = io.StringIO()
                self.stdout = io.StringIO("done\n")
                self.stderr = io.StringIO("init\n")
                self.calls = 0

            def wait(self, timeout: float | None = None) -> int:
                self.calls += 1
                if self.calls == 1:
                    # Let reader threads finish draining at t=0.0 before advancing clock.
                    import time as _real_time

                    _real_time.sleep(0.02)
                    now_val[0] = 2.0
                    raise subprocess.TimeoutExpired(cmd="dsh", timeout=timeout or 1)
                return 0

        stderr_buf = io.StringIO()
        with (
            mock.patch.object(subprocess, "Popen", FakePopen),
            mock.patch.object(run_dsh.time, "monotonic", side_effect=lambda: now_val[0]),
            mock.patch.object(sys, "stderr", stderr_buf),
        ):
            rc, out, err = run_dsh._run_subprocess(
                cmd=["dsh"],
                prompt_text="hi",
                cwd=".",
                env={},
                stream_stderr=True,
                heartbeat_seconds=1,
            )

        self.assertEqual(rc, 0)
        self.assertEqual(out, "done\n")
        self.assertEqual(err, "init\n")
        self.assertIn("[dsh-headless] heartbeat: running (2s elapsed", stderr_buf.getvalue())
        self.assertIn("init\n", stderr_buf.getvalue())


if __name__ == "__main__":
    unittest.main()
