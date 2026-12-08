"""Host-backed public registration/route contract tests; no inference."""
import importlib.util
import re
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class BackendTests(unittest.TestCase):
    def test_status_cli_is_read_only_and_requires_child_ownership(self):
        import argparse
        import contextlib
        import io
        import json
        from unittest.mock import patch
        from types import SimpleNamespace
        spec = importlib.util.spec_from_file_location("hea_backend_cli_test", ROOT / "backend.py")
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        registered = []
        ctx = SimpleNamespace(get_config=lambda key, default=None: default,
            register_delegation_provider=lambda provider: None,
            register_cli_command=lambda **kwargs: registered.append(kwargs))
        module.register(ctx)
        self.assertEqual(registered[0]["name"], "external-agents")
        parser = argparse.ArgumentParser()
        registered[0]["setup_fn"](parser)
        args = parser.parse_args(["status", "--job", "a" * 32, "--session", "child-one"])
        calls = []
        client = SimpleNamespace(job_status=lambda token, session: calls.append((token, session)) or
            {"token": token, "session": session, "state": "failed", "error_code": "timeout"},
            close=lambda: calls.append("closed"))
        output = io.StringIO()
        with patch("providers.get_provider_profile", return_value=SimpleNamespace(create_client=lambda: client)):
            with contextlib.redirect_stdout(output):
                registered[0]["handler_fn"](args)
        self.assertEqual(json.loads(output.getvalue())["error_code"], "timeout")
        self.assertEqual(calls, [("a" * 32, "child-one"), "closed"])
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            parser.parse_args(["status", "--job", "a" * 32])
        with patch("providers.get_provider_profile", return_value=SimpleNamespace(create_client=lambda: None)):
            with self.assertRaisesRegex(SystemExit, "unavailable"):
                registered[0]["handler_fn"](args)

    def test_nonlocal_terminal_policy_refuses_local_external_execution(self):
        spec = importlib.util.spec_from_file_location("hea_backend_policy_test", ROOT / "backend.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        from agent.delegation_provider import DelegationRouteError
        with tempfile.TemporaryDirectory() as workspace:
            settings = {"workspace": workspace, "allow_external_tools": True, "executable": sys.executable}
            for policy in ("ssh", "docker", "auto", "modal"):
                with self.subTest(policy=policy):
                    backend = module.ExternalAgentsBackend(
                        lambda key, default=None: settings.get(key, default),
                        get_terminal_backend=lambda: policy)
                    with self.assertRaisesRegex(DelegationRouteError, "local terminal"):
                        backend.route_task({"goal": "Task"}, {})

    def test_requires_explicit_model_and_minimal_effort(self):
        from agent.delegation_provider import DelegationRouteError
        spec = importlib.util.spec_from_file_location("hea_backend_model_test", ROOT / "backend.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as workspace:
            settings = {"workspace": workspace, "allow_external_tools": True,
                        "executable": sys.executable, "model": "gemini-4-hydrogen-low", "effort": "low"}
            provider = module.ExternalAgentsBackend(lambda key, default=None: settings.get(key, default),
                                                    get_terminal_backend=lambda: "local")
            for effort in ("low", "medium", "high", "xhigh", "max"):
                with self.subTest(effort=effort):
                    settings["effort"] = effort
                    route = provider.route_task({"goal": "test"}, {})
                    routed = route["request_overrides"]["extra_body"]["hea_settings"]
                    self.assertEqual(routed["model"], "gemini-4-hydrogen-low")
                    self.assertEqual(routed["effort"], effort)
                    self.assertTrue(routed["effort_explicit"])
            settings["effort"] = "low"
            for key, value in (("model", ""), ("effort", "invalid"), ("effort", True)):
                with self.subTest(key=key, value=value):
                    saved = settings[key]
                    settings[key] = value
                    with self.assertRaises(DelegationRouteError):
                        provider.route_task({"goal": "test"}, {})
                    settings[key] = saved
            with tempfile.TemporaryDirectory() as extra_a, tempfile.TemporaryDirectory() as extra_b:
                settings["add_dirs"] = f"{extra_a}; {extra_a}\n{extra_b}"
                route = provider.route_task({"goal": "test"}, {})
                self.assertEqual(
                    route["request_overrides"]["extra_body"]["hea_settings"]["add_dirs"],
                    [str(Path(extra_a).resolve()), str(Path(extra_b).resolve())],
                )
            settings["add_dirs"] = str(Path(workspace) / "missing-dir")
            with self.assertRaises(DelegationRouteError):
                provider.route_task({"goal": "test"}, {})
            settings["add_dirs"] = ""
            default_route = provider.route_task({"goal": "test"}, {})
            default_routed = default_route["request_overrides"]["extra_body"]["hea_settings"]
            self.assertEqual(default_routed["timeout_seconds"], 600)
            self.assertEqual(default_routed["max_output_bytes"], 1_000_000)
            self.assertEqual(default_routed["retention_days"], 14)
            self.assertEqual(default_routed["max_prompt_bytes"], 24576)
            self.assertEqual(default_routed["idle_timeout_seconds"], 0)

    def test_registered_route_is_an_explicit_nonfallback_agy_job(self):
        spec = importlib.util.spec_from_file_location("hea_backend_test", ROOT / "backend.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as workspace:
            provider = module.ExternalAgentsBackend(lambda key, default=None: {
                "workspace": workspace, "allow_external_tools": True,
                "executable": sys.executable, "model": "gemini-4-hydrogen-low",
            }.get(key, default), get_terminal_backend=lambda: "local")
            config = {"provider": "custom", "base_url": "https://must-not-inherit.invalid", "fallback_providers": ["custom"]}
            route = provider.route_task({"goal": "Read the workspace", "index": 0}, config)
            self.assertEqual(route["provider"], "external-agents-agy")
            self.assertEqual(route["model"], "agy-default")
            self.assertEqual(route["fallback_providers"], [])
            self.assertNotIn("base_url", route)
            body = route["request_overrides"]["extra_body"]
            self.assertRegex(body["hea_job"], re.compile("^[a-f0-9]{32}$"))
            self.assertEqual(body["hea_workspace"], str(Path(workspace).resolve()))
            self.assertTrue(body["hea_settings"]["allow_external_tools"])
            next_route = provider.route_task({"goal": "Another task", "index": 1}, config)
            self.assertNotEqual(body["hea_job"], next_route["request_overrides"]["extra_body"]["hea_job"])
            from agent.delegation_provider import DelegationRouteError
            provider = module.ExternalAgentsBackend(lambda key, default=None: default,
                                                    get_terminal_backend=lambda: "local")
            with self.assertRaises(DelegationRouteError):
                provider.route_task({"goal": "Task"}, {})

    def test_windows_executable_routing_rejects_cmd_and_cwd_and_expands_tilde(self):
        import os
        from unittest.mock import patch
        from agent.delegation_provider import DelegationRouteError
        spec = importlib.util.spec_from_file_location("hea_backend_win_exe_test", ROOT / "backend.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / "ws"
            workspace.mkdir()
            shim_dir = root / "shim"
            shim_dir.mkdir()
            (shim_dir / "agy.cmd").write_text("@echo off\r\n", encoding="utf-8")
            cwd_dir = root / "cwd"
            cwd_dir.mkdir()
            (cwd_dir / "agy.exe").write_bytes(b"")
            home_dir = root / "home"
            (home_dir / "bin").mkdir(parents=True)
            tilde_exe = home_dir / "bin" / "agy.exe"
            tilde_exe.write_bytes(b"")

            def make_provider(executable):
                settings = {
                    "workspace": str(workspace),
                    "allow_external_tools": True,
                    "executable": executable,
                    "model": "gemini-4-hydrogen-low",
                }
                return module.ExternalAgentsBackend(
                    lambda key, default=None: settings.get(key, default),
                    get_terminal_backend=lambda: "local",
                )

            with patch.object(module.os, "name", "nt"):
                with patch.dict(os.environ, {"PATH": str(shim_dir)}):
                    with self.assertRaisesRegex(DelegationRouteError, "executable"):
                        make_provider("agy").route_task({"goal": "test"}, {})
                    with self.assertRaisesRegex(DelegationRouteError, "executable"):
                        make_provider(str(shim_dir / "agy.cmd")).route_task({"goal": "test"}, {})

                old_cwd = os.getcwd()
                try:
                    os.chdir(cwd_dir)
                    with patch.dict(os.environ, {"PATH": f".{os.pathsep}relative_bin"}):
                        with self.assertRaisesRegex(DelegationRouteError, "executable"):
                            make_provider("agy").route_task({"goal": "test"}, {})
                finally:
                    os.chdir(old_cwd)

                with patch.dict(os.environ, {"HOME": str(home_dir), "USERPROFILE": str(home_dir)}):
                    route = make_provider("~/bin/agy").route_task({"goal": "test"}, {})
                    routed_exe = route["request_overrides"]["extra_body"]["hea_settings"]["executable"]
                    self.assertEqual(Path(routed_exe), tilde_exe.resolve())

    def test_terminal_backend_conflict_handling(self):
        import os
        from unittest.mock import patch
        spec = importlib.util.spec_from_file_location("hea_backend_term_test", ROOT / "backend.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        cases = (
            ({"terminal": {"backend": "local"}}, "local", "local"),
            ({"terminal": {"backend": "local"}}, "docker", "nonlocal"),
            ({"terminal": {"backend": "ssh"}}, "local", "nonlocal"),
            ({"terminal": "invalid"}, "local", "nonlocal"),
        )
        for cfg, env_val, expected in cases:
            with self.subTest(cfg=cfg, env_val=env_val):
                with patch("hermes_cli.config.load_config_readonly", return_value=cfg):
                    with patch.dict(os.environ, {"TERMINAL_ENV": env_val}):
                        self.assertEqual(module.ExternalAgentsBackend._terminal_backend(), expected)

    def test_refuses_images_and_toolsets(self):
        from agent.delegation_provider import DelegationRouteError
        spec = importlib.util.spec_from_file_location("hea_backend_task_test", ROOT / "backend.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as workspace:
            settings = {
                "workspace": workspace,
                "allow_external_tools": True,
                "executable": sys.executable,
                "model": "gemini-4-hydrogen-low",
            }
            provider = module.ExternalAgentsBackend(
                lambda key, default=None: settings.get(key, default),
                get_terminal_backend=lambda: "local",
            )
            for task in ({"goal": "test", "images": ["a.png"]}, {"goal": "test", "toolsets": ["terminal"]}):
                with self.subTest(task=task):
                    with self.assertRaisesRegex(DelegationRouteError, "toolsets or accept images"):
                        provider.route_task(task, {})

    def test_mode_timeout_and_max_output_bounds_including_bool_rejection(self):
        from agent.delegation_provider import DelegationRouteError
        spec = importlib.util.spec_from_file_location("hea_backend_bounds_test", ROOT / "backend.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as workspace:
            base = {
                "workspace": workspace,
                "allow_external_tools": True,
                "executable": sys.executable,
                "model": "gemini-4-hydrogen-low",
            }

            def route_with(**overrides):
                settings = dict(base, **overrides)
                provider = module.ExternalAgentsBackend(
                    lambda key, default=None: settings.get(key, default),
                    get_terminal_backend=lambda: "local",
                )
                return provider.route_task({"goal": "test"}, {})

            route_with(mode="accept-edits", timeout_seconds=1, max_output_bytes=1024)
            route_with(mode="plan", timeout_seconds=3600, max_output_bytes=16_000_000)

            invalid = (
                ("mode", "auto"),
                ("mode", None),
                ("timeout_seconds", True),
                ("timeout_seconds", False),
                ("timeout_seconds", 0),
                ("timeout_seconds", 3601),
                ("timeout_seconds", "60"),
                ("max_output_bytes", True),
                ("max_output_bytes", False),
                ("max_output_bytes", 1023),
                ("max_output_bytes", 16_000_001),
                ("max_output_bytes", 1024.5),
            )
            for key, value in invalid:
                with self.subTest(key=key, value=value):
                    with self.assertRaises(DelegationRouteError):
                        route_with(**{key: value})

    def test_handle_cli_profile_none_and_unavailable_client(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        spec = importlib.util.spec_from_file_location("hea_backend_cli_err_test", ROOT / "backend.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        args = SimpleNamespace(job="a" * 32, session="child-one")
        with patch("providers.get_provider_profile", return_value=None):
            with self.assertRaisesRegex(SystemExit, "external-agents-agy"):
                module.handle_cli(args)
        closed = []
        unavailable = SimpleNamespace(close=lambda: closed.append("closed"))
        with patch("providers.get_provider_profile", return_value=SimpleNamespace(create_client=lambda: unavailable)):
            with self.assertRaisesRegex(SystemExit, "unavailable"):
                module.handle_cli(args)
        self.assertEqual(closed, ["closed"])

    def test_route_task_uses_delegation_model_for_external_agents_agy(self):
        from agent.delegation_provider import DelegationRouteError
        spec = importlib.util.spec_from_file_location("hea_backend_delegated_model_test", ROOT / "backend.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as workspace:
            settings = {"workspace": workspace, "allow_external_tools": True, "executable": sys.executable}
            provider = module.ExternalAgentsBackend(
                lambda key, default=None: settings.get(key, default),
                get_terminal_backend=lambda: "local",
            )
            route = provider.route_task(
                {"goal": "test"},
                {"provider": "external-agents-agy", "model": "gemini-4-neon-high"},
            )
            routed = route["request_overrides"]["extra_body"]["hea_settings"]
            self.assertEqual(routed["model"], "gemini-4-neon-high")
            self.assertEqual(routed["effort"], "low")
            self.assertFalse(routed["effort_explicit"])
            for delegated_effort, expected in (("high", "high"), ("minimal", "low"), ("ultra", "max"), (False, "low")):
                with self.subTest(delegated_effort=delegated_effort):
                    effort_route = provider.route_task(
                        {"goal": "test"},
                        {"provider": "external-agents-agy", "model": "gemini-4-neon", "reasoning_effort": delegated_effort},
                    )
                    effort_routed = effort_route["request_overrides"]["extra_body"]["hea_settings"]
                    self.assertEqual(effort_routed["effort"], expected)
                    self.assertTrue(effort_routed["effort_explicit"])
            settings["model"] = "gemini-4-hydrogen-low"
            override_route = provider.route_task(
                {"goal": "test"},
                {"provider": "external-agents-agy", "model": "claude-sonnet-5-5-high"},
            )
            self.assertEqual(
                override_route["request_overrides"]["extra_body"]["hea_settings"]["model"],
                "claude-sonnet-5-5-high",
            )
            del settings["model"]
            for bad_cfg in (
                {"provider": "external-agents-agy", "model": "agy-default"},
                {"provider": "external-agents-agy", "model": "gemini 4"},
                {"provider": "external-agents-agy", "model": "gemini-4-neon", "reasoning_effort": "invalid"},
                {"provider": "external-agents-agy", "model": "gemini-4-neon", "reasoning_effort": True},
                {"provider": "other", "model": "gemini-4-neon-high"},
            ):
                with self.subTest(bad_cfg=bad_cfg):
                    with self.assertRaises(DelegationRouteError):
                        provider.route_task({"goal": "test"}, bad_cfg)

    def test_rejects_unsupported_effort_for_known_model(self):
        from unittest.mock import patch
        spec = importlib.util.spec_from_file_location("hea_backend_effort_model_test", ROOT / "backend.py")
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        provider_spec = importlib.util.spec_from_file_location(
            "hea_provider_profile_effort_test", ROOT / "provider_profile.py"
        )
        assert provider_spec and provider_spec.loader
        provider_mod = importlib.util.module_from_spec(provider_spec)
        provider_spec.loader.exec_module(provider_mod)
        profile = provider_mod.AGYProfile()
        from agent.delegation_provider import DelegationRouteError
        with tempfile.TemporaryDirectory() as workspace:
            settings = {
                "workspace": workspace,
                "allow_external_tools": True,
                "executable": sys.executable,
                "model": "gemini-4-carbon",
                "effort": "xhigh",
            }
            backend = module.ExternalAgentsBackend(
                lambda key, default=None: settings.get(key, default),
                get_terminal_backend=lambda: "local",
            )
            with patch("providers.get_provider_profile", return_value=profile):
                with self.assertRaisesRegex(DelegationRouteError, "supports reasoning efforts"):
                    backend.route_task({"goal": "test"}, {})
                settings["effort"] = "high"
                routed = backend.route_task({"goal": "test"}, {})
                self.assertEqual(routed["request_overrides"]["extra_body"]["hea_settings"]["effort"], "high")
                settings["model"] = "gemini-pro-orchestrator-neon"
                backend.route_task({"goal": "test"}, {})
                with self.assertRaisesRegex(DelegationRouteError, "does not accept reasoning effort"):
                    backend.route_task(
                        {"goal": "test"},
                        {"provider": "external-agents-agy", "model": "gemini-pro-orchestrator-neon", "reasoning_effort": "high"},
                    )
                settings["model"] = "custom-model"
                settings["effort"] = "max"
                backend.route_task({"goal": "test"}, {})

    def test_routes_optional_project_and_rejects_invalid_project(self):
        spec = importlib.util.spec_from_file_location("hea_backend_project_test", ROOT / "backend.py")
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        from agent.delegation_provider import DelegationRouteError
        with tempfile.TemporaryDirectory() as workspace:
            settings = {
                "workspace": workspace,
                "allow_external_tools": True,
                "executable": sys.executable,
                "model": "gemini-4-neon",
                "project": "  my-project  ",
            }
            backend = module.ExternalAgentsBackend(
                lambda key, default=None: settings.get(key, default),
                get_terminal_backend=lambda: "local",
            )
            routed = backend.route_task({"goal": "test"}, {})
            self.assertEqual(routed["request_overrides"]["extra_body"]["hea_settings"]["project"], "my-project")
            for bad_project in (True, "bad\nproject"):
                settings["project"] = bad_project
                with self.assertRaisesRegex(DelegationRouteError, "project"):
                    backend.route_task({"goal": "test"}, {})


if __name__ == "__main__":
    unittest.main()
