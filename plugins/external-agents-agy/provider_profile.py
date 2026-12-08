"""Public model-provider seam for AGY; no host internals are imported."""
from pathlib import Path
from types import SimpleNamespace
import importlib
import os
import re
import shutil
import subprocess
import threading
import time

from hermes_constants import get_hermes_home
from providers.base import ProviderProfile

_CATALOG_TTL_SECONDS = 60.0
_MODEL_DISCOVERY_TIMEOUT_SECONDS = 5.0
_EFFORT_ORDER = ("low", "medium", "high", "xhigh", "max")
_LABEL_EFFORT_RE = re.compile(r"^(.*?)\s*\((low|medium|high|xhigh|max)\)$", re.IGNORECASE)
_POSIX_DISCOVERY_ENV = {
    "HOME", "PATH", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
}
_DEFAULT_MODEL_EFFORTS = {
    "gemini-4-neon": ("low", "medium", "high", "xhigh"),
    "gemini-4-carbon": ("low", "medium", "high"),
    "gemini-4-hydrogen": ("low", "medium", "high", "xhigh"),
    "gemini-pro-orchestrator-neon": (),
    "gemini-pro-orchestrator": (),
    "gemini-pro-orchestrator-argon": (),
    "claude-opus-5-5": ("low", "medium", "high"),
    "claude-sonnet-5-5": ("low", "medium", "high"),
}
_FALLBACK_MODELS = tuple(_DEFAULT_MODEL_EFFORTS)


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


def _strip_effort_variant(model_id, label):
    match = _LABEL_EFFORT_RE.match(label)
    if match:
        effort = match.group(2).lower()
        suffix = f"-{effort}"
        if model_id.lower().endswith(suffix) and len(model_id) > len(suffix):
            base_id = model_id[: -len(suffix)]
            base_label = match.group(1).strip() or base_id
            return base_id, base_label, effort
    return model_id, label or model_id, None


def _parse_agy_models(stdout):
    labels = {}
    efforts = {}
    order = []
    seen_ids = set()
    for raw_line in (stdout or "").splitlines():
        if "\t" not in raw_line:
            continue
        model_id, label = raw_line.split("\t", 1)
        model_id = model_id.strip()
        label = label.strip()
        if not model_id or any(ch.isspace() for ch in model_id) or model_id in seen_ids:
            continue
        seen_ids.add(model_id)
        base_id, base_label, effort = _strip_effort_variant(model_id, label)
        if base_id not in labels:
            labels[base_id] = base_label
            efforts[base_id] = set()
            order.append(base_id)
        if effort is not None:
            efforts[base_id].add(effort)
    rows = [{"id": base_id, "label": labels[base_id]} for base_id in order]
    efforts_by_model = {
        base_id: tuple(level for level in _EFFORT_ORDER if level in efforts[base_id])
        for base_id in order
    }
    return rows, efforts_by_model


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
            fallback_models=_FALLBACK_MODELS, classify_api_error=terminal_error,
            setup_reasoning_efforts=self._setup_reasoning_efforts)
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
                expires_at, cached_rows, _efforts = self._catalog_cache
                if time.monotonic() < expires_at:
                    return [dict(row) for row in cached_rows]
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
            rows, efforts_by_model = _parse_agy_models(result.stdout)
            if not rows:
                return None
            self._catalog_cache = (time.monotonic() + _CATALOG_TTL_SECONDS, rows, efforts_by_model)
            return [dict(row) for row in rows]

    def discover_models(self, **kwargs):
        return self._discover_agy_models(timeout=kwargs.get("timeout", _MODEL_DISCOVERY_TIMEOUT_SECONDS))

    def fetch_models(self, *, api_key=None, base_url=None, timeout=8.0):
        rows = self._discover_agy_models(timeout=timeout)
        return [row["id"] for row in rows] if rows else None

    def supported_reasoning_efforts(self, model):
        key = (model or "").strip().lower()
        if not key:
            return None
        with self._catalog_lock:
            cached = self._catalog_cache
        efforts_map = cached[2] if cached is not None and time.monotonic() < cached[0] else _DEFAULT_MODEL_EFFORTS
        if key in efforts_map:
            return efforts_map[key]
        for suffix in _EFFORT_ORDER:
            if key.endswith(f"-{suffix}"):
                base_key = key[: -(len(suffix) + 1)]
                if base_key in efforts_map:
                    return efforts_map[base_key]
        return None

    def _setup_reasoning_efforts(self, model):
        return self.supported_reasoning_efforts(model)

    def build_extra_body(self, *, session_id=None, reasoning_config=None, **context):
        body = {"hea_session": session_id} if session_id else {}
        if isinstance(reasoning_config, dict):
            enabled = reasoning_config.get("enabled", True)
            effort = str(reasoning_config.get("effort") or "").strip().lower()
            if enabled is False or effort == "none":
                body["hea_reasoning_effort"] = "none"
            elif effort:
                body["hea_reasoning_effort"] = effort
        return body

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
