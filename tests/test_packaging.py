"""Both load lifecycles ship as self-contained generated plugin directories."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class PackagingTests(unittest.TestCase):
    def test_build_produces_two_self_contained_registrations(self):
        with tempfile.TemporaryDirectory() as temp:
            result = subprocess.run([sys.executable, str(ROOT / "scripts/build_plugins.py"), "--output", temp],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            output = Path(temp)
            backend = output / "external-agents"
            provider = output / "external-agents-agy"
            self.assertIn("kind: backend", (backend / "plugin.yaml").read_text())
            self.assertIn("config_schema:", (backend / "plugin.yaml").read_text())
            self.assertIn("register", (backend / "__init__.py").read_text())
            self.assertIn("kind: model-provider", (provider / "plugin.yaml").read_text())
            self.assertTrue((provider / "hea_runtime/client.py").is_file())
            self.assertTrue((provider / "hea_runtime/runner.py").is_file())
            self.assertTrue((provider / "hea_runtime/supervisor.py").is_file())
            self.assertFalse(any(output.rglob("__pycache__")))
            for registration in (backend, provider):
                self.assertEqual((registration / "LICENSE").read_text(), (ROOT / "LICENSE").read_text())
                manifest = (registration / "plugin.yaml").read_text()
                self.assertIn('version: 0.2.0', manifest)
                self.assertIn('requires_hermes: ">=0.22.5"', manifest)
                readme = (registration / "README.md").read_text()
                self.assertIn("Both registrations", readme)
                self.assertIn("not a security sandbox", readme)
                self.assertIn("../../README.md", readme)
            self.assertEqual((backend / "__init__.py").read_bytes(), (ROOT / "backend.py").read_bytes())
            self.assertEqual((provider / "provider_profile.py").read_bytes(), (ROOT / "provider_profile.py").read_bytes())
            for filename in ("client.py", "runner.py", "supervisor.py"):
                self.assertEqual((provider / "hea_runtime" / filename).read_bytes(),
                                 (ROOT / "hea_runtime" / filename).read_bytes())

    def test_committed_plugins_match_fresh_build(self):
        committed_root = ROOT / "plugins"
        self.assertFalse(any(committed_root.rglob("__pycache__")))
        with tempfile.TemporaryDirectory() as temp:
            result = subprocess.run([sys.executable, str(ROOT / "scripts/build_plugins.py"), "--output", temp],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            built_root = Path(temp)
            for name in ("external-agents", "external-agents-agy"):
                committed_dir = committed_root / name
                built_dir = built_root / name
                committed_files = sorted(p.relative_to(committed_dir) for p in committed_dir.rglob("*") if p.is_file())
                built_files = sorted(p.relative_to(built_dir) for p in built_dir.rglob("*") if p.is_file())
                self.assertEqual(committed_files, built_files)
                for rel_path in built_files:
                    self.assertEqual((committed_dir / rel_path).read_bytes(), (built_dir / rel_path).read_bytes(), str(rel_path))


if __name__ == "__main__":
    unittest.main()
