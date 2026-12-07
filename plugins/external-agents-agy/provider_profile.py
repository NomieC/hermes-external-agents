"""Public model-provider seam for AGY; no host internals are imported."""
from pathlib import Path
from types import SimpleNamespace
import importlib
import os
import shutil
import subprocess
import threading
import time

from hermes_constants import get_hermes_home
from providers.base import ProviderProfile

_CATALOG_TTL_SECONDS = 60.0
_MODEL_DISCOVERY_TIMEOUT_SECONDS = 5.0
_POSIX_DISCOVERY_ENV = {
    "HOME", "PATH", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
}
_FALLBACK_MODELS = (
    "gemini-4-neon-high",
    "gemini-4-neon-xhigh",
    "gemini-4-neon-medium",
    "gemini-4-neon-low",
    "gemini-4-carbon-medium",
    "gemini-4-carbon-high",
    "gemini-4-carbon-low",
    "gemini-4-hydrogen-high",
    "gemini-4-hydrogen-xhigh",
    "gemini-4-hydrogen-medium",
    "gemini-4-hydrogen-low",
    "gemini-pro-orchestrator-neon",
    "gemini-pro-orchestrator",
    "gemini-pro-orchestrator-argon",
    "claude-opus-5-5-low",
    "claude-opus-5-5-medium",
    "claude-opus-5-5-high",
    "claude-sonnet-5-5-low",
    "claude-sonnet-5-5-medium",
    "claude-sonnet-5-5-high",
)


def _load_runtime_module(submodule):
    # Installed as a package submodule; source-checkout imports support unit tests.
    name = f"{__package__}.hea_runtime.{submodule}" if __package__ else f"hea_runtime.{submodule}"
    return importlib.import_module(name)


def load_client_class():
    return _load_runtime_module("client").AGYClient


def _resolve_agy_executable(runner_mod):
    raw_command = os.environ.get("HERMES_EXTERNAL_AGENTS_AGY_COMMAND", "")
    command = raw_command if isinstance(raw_command, str) and raw_command.strip() else "agy"
    if os.name == "nt":
        return runner_mod._resolve_windows_executable(command)
    resolved = shutil.which(os.path.expanduser(command))
    if resolved is None or not os.path.isfile(resolved) or not os.access(resolved, os.X_OK):
        return None
    return os.path.abspath(resolved)


def _clean_discovery_env(runner_mod):
    allowed = runner_mod._WINDOWS_ENV if os.name == "nt" else _POSIX_DISCOVERY_ENV
    if os.name == "nt":
        return {k: v for k, v in os.environ.items() if k.upper() in allowed}
    return {k: v for k, v in os.environ.items() if k in allowed}


def _parse_agy_models(stdout):
    rows = []
    seen = set()
    for raw_line in (stdout or "").splitlines():
        if "\t" not in raw_line:
            continue
        model_id, label = raw_line.split("\t", 1)
        model_id = model_id.strip()
        label = label.strip()
        if not model_id or any(ch.isspace() for ch in model_id) or model_id in seen:
            continue
        seen.add(model_id)
        rows.append({"id": model_id, "label": label or model_id})
    return rows


def terminal_error(error, **context):
    # Keep terminal classification without mislabelling process failures as HTTP 400s.
    code = getattr(error, "code", "execution_failed")
    reason = "timeout" if code == "timeout" else "incomplete_response"
    return {"reason": reason, "retryable": False, "should_fallback": False,
            "should_rotate_credential": False, "message": "External Agents stopped; automatic replay is disabled.",
            "error_context": {"external_agent_code": code}}


class UnavailableClient:
    HERMES_SKIP_TRANSPORT_WRAP = True
    HERMES_SKIP_ASYNC_WRAP = True

    def __init__(self):
        self.api_key = "external-process"
        self.base_url = "process://hermes-external-agents"
        self.is_closed = False
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        name = f"{__package__}.hea_runtime.client" if __package__ else "hea_runtime.client"
        error_class = importlib.import_module(name).ClientError
        raise error_class("External Agents client is unavailable; no fallback or execution was attempted.")

    def cancel(self):
        pass

    def close(self):
        self.is_closed = True


class AGYProfile(ProviderProfile):
    def __init__(self):
        super().__init__(name="external-agents-agy", display_name="External Agents: AGY",
            description="AGY's own agent loop inside a Hermes child wrapper.",
            auth_type="external_process", process_command="agy",
            process_command_env_vars=("HERMES_EXTERNAL_AGENTS_AGY_COMMAND",),
            base_url="process://hermes-external-agents", supports_streaming=False,
            supports_health_check=False, supports_model_listing=True,
            fallback_models=_FALLBACK_MODELS, classify_api_error=terminal_error)
        self._catalog_lock = threading.Lock()
        self._catalog_cache = None

    def invalidate_catalog_cache(self):
        with self._catalog_lock:
            self._catalog_cache = None

    def _discover_agy_models(self, *, timeout=_MODEL_DISCOVERY_TIMEOUT_SECONDS):
        try:
            bounded_timeout = min(max(float(timeout), 0.5), _MODEL_DISCOVERY_TIMEOUT_SECONDS)
        except (TypeError, ValueError):
            bounded_timeout = _MODEL_DISCOVERY_TIMEOUT_SECONDS
        with self._catalog_lock:
            if self._catalog_cache is not None:
                expires_at, cached = self._catalog_cache
                if time.monotonic() < expires_at:
                    return [dict(row) for row in cached]
            try:
                runner_mod = _load_runtime_module("runner")
                executable = _resolve_agy_executable(runner_mod)
                if executable is None:
                    return None
                run_kwargs = {
                    "stdin": subprocess.DEVNULL,
                    "capture_output": True,
                    "text": True,
                    "encoding": "utf-8",
                    "errors": "replace",
                    "timeout": bounded_timeout,
                    "env": _clean_discovery_env(runner_mod),
                }
                if os.name == "nt":
                    run_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                result = subprocess.run([executable, "models"], **run_kwargs)
            except Exception:
                return None
            if result.returncode != 0:
                return None
            rows = _parse_agy_models(result.stdout)
            if not rows:
                return None
            self._catalog_cache = (time.monotonic() + _CATALOG_TTL_SECONDS, rows)
            return [dict(row) for row in rows]

    def discover_models(self, **kwargs):
        return self._discover_agy_models(timeout=kwargs.get("timeout", _MODEL_DISCOVERY_TIMEOUT_SECONDS))

    def fetch_models(self, *, api_key=None, base_url=None, timeout=8.0):
        rows = self._discover_agy_models(timeout=timeout)
        return [row["id"] for row in rows] if rows else None

    def build_extra_body(self, *, session_id=None, **context):
        return {"hea_session": session_id} if session_id else {}

    def create_client(self, **kwargs):
        # Do not raise into the host's factory fallback. Defer settings validation
        # and every subprocess side effect until create(), under the launch fence.
        try:
            client_class = load_client_class()
            return client_class(workspace=str(Path.cwd()),
                data_dir=get_hermes_home() / "plugin-data" / "external-agents-agy",
                settings={}, **{k: v for k, v in kwargs.items() if k not in ("workspace", "data_dir", "settings")})
        except Exception:
            return UnavailableClient()
