"""Test public external-process factory with explicit failing fixtures."""
import importlib.util
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


class ProviderTests(unittest.TestCase):
    def test_timeout_classification_is_terminal_but_not_malformed(self):
        spec = importlib.util.spec_from_file_location("hea_provider_timeout_test", ROOT / "provider_profile.py")
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        from hea_runtime.client import ClientError
        verdict = module.terminal_error(ClientError("AGY run timed out", "timeout"))
        self.assertEqual(verdict["reason"], "timeout")
        self.assertFalse(verdict["retryable"])
        self.assertFalse(verdict["should_fallback"])
        self.assertFalse(verdict["should_rotate_credential"])

    def test_factory_returns_a_terminal_error_client_not_standard_fallback(self):
        spec = importlib.util.spec_from_file_location("hea_provider_test", ROOT / "provider_profile.py")
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        from hea_runtime.client import ClientError
        with patch.object(module, "load_client_class", side_effect=RuntimeError("fixture factory failure")):
            client = module.AGYProfile().create_client(command="missing-fixture")
        with self.assertRaises(ClientError):
            client.chat.completions.create(messages=[])
        self.assertFalse(client.is_closed)
        client.cancel()
        client.close()
        self.assertTrue(client.is_closed)
        profile = module.AGYProfile()
        self.assertEqual(profile.auth_type, "external_process")
        self.assertEqual(profile.process_command_env_vars, ("HERMES_EXTERNAL_AGENTS_AGY_COMMAND",))
        self.assertEqual(profile.build_extra_body(session_id="child-one"), {"hea_session": "child-one"})
        verdict = profile.classify_api_error(ClientError("fixture"), model="agy-default")
        self.assertFalse(verdict["retryable"])
        self.assertFalse(verdict["should_fallback"])

    def test_profile_exposes_model_listing_and_curated_fallbacks(self):
        spec = importlib.util.spec_from_file_location("hea_provider_catalog_meta", ROOT / "provider_profile.py")
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        profile = module.AGYProfile()
        self.assertTrue(profile.supports_model_listing)
        self.assertIn("gemini-4-neon", profile.fallback_models)
        self.assertIn("claude-sonnet-5-5", profile.fallback_models)
        self.assertNotIn("gemini-4-neon-high", profile.fallback_models)
        self.assertNotIn("agy-default", profile.fallback_models)
        self.assertEqual(profile.supported_reasoning_efforts("gemini-4-neon"), ("low", "medium", "high", "xhigh"))
        self.assertEqual(profile.supported_reasoning_efforts("gemini-4-neon-high"), ("low", "medium", "high", "xhigh"))
        self.assertEqual(profile.supported_reasoning_efforts("gemini-pro-orchestrator-neon"), ())
        self.assertIsNone(profile.supported_reasoning_efforts("unknown-model"))
        self.assertEqual(profile._setup_reasoning_efforts("claude-sonnet-5-5"), ("low", "medium", "high"))

    def test_fetch_and_discover_models_parses_agy_output_and_caches(self):
        import subprocess
        spec = importlib.util.spec_from_file_location("hea_provider_discover_test", ROOT / "provider_profile.py")
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        profile = module.AGYProfile()
        stdout = (
            "Fetching available models...\n"
            "gemini-4-neon-high\tGemini 4 Neon (High)\n"
            "gemini-4-neon-low\tGemini 4 Neon (Low)\n"
            "gemini-pro-orchestrator-neon\tGemini Pro Orchestrator Neon\n"
            "bad id with space\tIgnored\n"
            "gemini-4-neon-high\tDuplicate\n"
        )
        completed = subprocess.CompletedProcess([sys.executable, "models"], 0, stdout=stdout, stderr="")
        with (
            patch.object(module, "_resolve_agy_executable", return_value=sys.executable),
            patch.object(module.subprocess, "run", return_value=completed) as run_mock,
        ):
            rows = profile.discover_models()
            self.assertEqual(
                rows,
                [
                    {"id": "gemini-4-neon", "label": "Gemini 4 Neon"},
                    {"id": "gemini-pro-orchestrator-neon", "label": "Gemini Pro Orchestrator Neon"},
                ],
            )
            self.assertEqual(profile.fetch_models(), ["gemini-4-neon", "gemini-pro-orchestrator-neon"])
            self.assertEqual(profile.supported_reasoning_efforts("gemini-4-neon"), ("low", "high"))
            self.assertEqual(profile._setup_reasoning_efforts("gemini-4-neon"), ("low", "high"))
            self.assertEqual(profile.supported_reasoning_efforts("gemini-pro-orchestrator-neon"), ())
            self.assertEqual(run_mock.call_count, 1)
            profile.invalidate_catalog_cache()
            self.assertEqual(profile.fetch_models(), ["gemini-4-neon", "gemini-pro-orchestrator-neon"])
            self.assertEqual(run_mock.call_count, 2)
        self.assertEqual(
            profile.build_extra_body(session_id="child-one", reasoning_config={"effort": "high"}),
            {"hea_session": "child-one", "hea_reasoning_effort": "high"},
        )
        self.assertEqual(
            profile.build_extra_body(session_id="child-one", reasoning_config={"enabled": False, "effort": "high"}),
            {"hea_session": "child-one", "hea_reasoning_effort": "none"},
        )
        self.assertEqual(
            profile.build_extra_body(session_id="child-one", reasoning_config={"effort": "none"}),
            {"hea_session": "child-one", "hea_reasoning_effort": "none"},
        )
        self.assertEqual(
            profile.build_extra_body(session_id="child-one", reasoning_config={}),
            {"hea_session": "child-one"},
        )

    def test_model_discovery_fails_open_on_error_and_rejects_windows_cmd(self):
        import os
        import subprocess
        import tempfile
        spec = importlib.util.spec_from_file_location("hea_provider_fail_test", ROOT / "provider_profile.py")
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        profile = module.AGYProfile()
        failed = subprocess.CompletedProcess([sys.executable, "models"], 1, stdout="", stderr="err")
        with (
            patch.object(module, "_resolve_agy_executable", return_value=sys.executable),
            patch.object(module.subprocess, "run", return_value=failed),
        ):
            self.assertIsNone(profile.discover_models())
            self.assertIsNone(profile.fetch_models())
        with (
            patch.object(module, "_resolve_agy_executable", return_value=sys.executable),
            patch.object(module.subprocess, "run", side_effect=subprocess.TimeoutExpired(["agy", "models"], 1)),
        ):
            self.assertIsNone(profile.fetch_models())
        with tempfile.TemporaryDirectory() as tmp:
            cmd_path = Path(tmp) / "agy.cmd"
            cmd_path.write_text("@echo off\n", encoding="utf-8")
            with (
                patch.dict(os.environ, {"HERMES_EXTERNAL_AGENTS_AGY_COMMAND": str(cmd_path)}),
                patch.object(module.os, "name", "nt"),
                patch.object(module.subprocess, "run") as run_mock,
            ):
                self.assertIsNone(profile.fetch_models())
                run_mock.assert_not_called()

    def test_direct_primary_chat_is_refused_without_delegation_token(self):
        import tempfile
        from hea_runtime.client import AGYClient, ClientError
        spec = importlib.util.spec_from_file_location("hea_provider_antiproxy_test", ROOT / "provider_profile.py")
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        profile = module.AGYProfile()
        self.assertEqual(profile.auth_type, "external_process")
        self.assertFalse(profile.supports_streaming)
        with tempfile.TemporaryDirectory() as workspace, tempfile.TemporaryDirectory() as data_dir:
            client = AGYClient(
                workspace=workspace,
                data_dir=data_dir,
                settings={"allow_external_tools": True},
                runner_factory=lambda cfg: (_ for _ in ()).throw(AssertionError("runner must not be called")),
            )
            with self.assertRaisesRegex(ClientError, "Missing trusted delegation job token"):
                client.chat.completions.create(
                    model="gemini-4-hydrogen",
                    messages=[{"role": "user", "content": "hi"}],
                )


if __name__ == "__main__":
    unittest.main()
