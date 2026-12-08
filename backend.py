"""Public delegation routing only; Hermes retains child orchestration."""
from pathlib import Path
import os
import secrets
import shutil

from agent.delegation_provider import DelegationProvider, DelegationRouteError


def _resolve_windows_executable(command):
    """Resolve AGY to a native .exe without cwd or relative PATH lookup."""
    command = os.path.expanduser(command)
    if os.path.dirname(command) or os.path.splitdrive(command)[0]:
        bases = [command]
    else:
        bases = []
        for entry in os.environ.get("PATH", "").split(os.pathsep):
            entry = entry.strip().strip('"')
            if entry and os.path.isabs(entry):
                bases.append(os.path.join(entry, command))
    for base in bases:
        candidate = base if os.path.splitext(base)[1].lower() == ".exe" else base + ".exe"
        if os.path.isfile(candidate):
            return os.path.abspath(candidate)
    return None


def _resolve_executable(command):
    if not isinstance(command, str) or not command.strip():
        return None
    if os.name == "nt":
        return _resolve_windows_executable(command)
    resolved = shutil.which(os.path.expanduser(command))
    if resolved is None or not os.path.isfile(resolved) or not os.access(resolved, os.X_OK):
        return None
    return os.path.abspath(resolved)


_AGY_EFFORTS = ("low", "medium", "high", "xhigh", "max")


def _normalize_effort(value, *, from_delegation=False):
    """Validate AGY effort from plugin settings or delegation config."""
    if isinstance(value, bool):
        return "low" if (from_delegation and value is False) else None
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower()
    if normalized in _AGY_EFFORTS:
        return normalized
    if from_delegation:
        if normalized in ("none", "minimal"):
            return "low"
        if normalized == "ultra":
            return "max"
    return None


def _normalize_add_dirs(raw):
    """Validate optional extra directories passed to AGY via --add-dir."""
    if raw in (None, ""):
        return ()
    if isinstance(raw, str):
        candidates = [part.strip() for chunk in raw.splitlines() for part in chunk.split(";")]
    elif isinstance(raw, (list, tuple)) and all(isinstance(item, str) for item in raw):
        candidates = [item.strip() for item in raw]
    else:
        raise DelegationRouteError("Set add_dirs to a list or semicolon/newline-separated string of existing directories.")
    resolved = []
    seen = set()
    for item in candidates:
        if not item:
            continue
        path = Path(item).expanduser()
        if not path.is_dir():
            raise DelegationRouteError("Every add_dirs entry must be an existing directory.")
        normalized = str(path.resolve())
        if normalized not in seen:
            seen.add(normalized)
            resolved.append(normalized)
    return tuple(resolved)


class ExternalAgentsBackend(DelegationProvider):
    @property
    def name(self):
        return "external-agents"

    @property
    def display_name(self):
        return "External Agents"

    @property
    def summary(self):
        return "AGY runs the task inside a native Hermes child wrapper."

    def __init__(self, get_setting, get_terminal_backend=None):
        self.get_setting = get_setting
        self.get_terminal_backend = get_terminal_backend or self._terminal_backend

    @staticmethod
    def _terminal_backend():
        from hermes_cli.config import load_config_readonly
        terminal = load_config_readonly().get("terminal", {})
        configured = terminal.get("backend", "local") if isinstance(terminal, dict) else "unknown"
        inherited = os.environ.get("TERMINAL_ENV", "local")
        # Refuse ambiguous or conflicting policy rather than escaping a remote sandbox.
        return "local" if configured == inherited == "local" else "nonlocal"

    def description(self, config):
        return ("External Agents uses AGY's own tools and permissions, not Hermes toolset filtering. "
                "Text-only tasks; no live steering or resume. A failed job is never automatically replayed.")

    def route_task(self, task, config):
        if self.get_terminal_backend() != "local":
            raise DelegationRouteError("External Agents requires an explicit local terminal policy; remote/container policies are unsupported.")
        if task.get("images") or task.get("toolsets"):
            raise DelegationRouteError("External Agents cannot enforce per-task toolsets or accept images.")
        if self.get_setting("allow_external_tools", False) is not True:
            raise DelegationRouteError("Accept AGY's separate tool boundary in External Agents plugin settings first.")
        workspace = self.get_setting("workspace", "")
        if not isinstance(workspace, str) or not workspace or not Path(workspace).expanduser().is_dir():
            raise DelegationRouteError("Set an existing, explicit workspace in External Agents plugin settings.")
        add_dirs = _normalize_add_dirs(self.get_setting("add_dirs", ""))
        raw_project = self.get_setting("project", "")
        if not isinstance(raw_project, str) or any(ch in raw_project for ch in ("\r", "\n", "\x00")):
            raise DelegationRouteError("Set project to a valid AGY project ID or name.")
        project = raw_project.strip()
        executable = _resolve_executable(self.get_setting("executable", "agy"))
        if executable is None:
            raise DelegationRouteError("Install AGY and set its executable in External Agents settings.")
        mode = self.get_setting("mode", "plan")
        timeout = self.get_setting("timeout_seconds", 600)
        idle_timeout = self.get_setting("idle_timeout_seconds", 0)
        max_prompt_bytes = self.get_setting("max_prompt_bytes", 24576)
        cap = self.get_setting("max_output_bytes", 1_000_000)
        retention_days = self.get_setting("retention_days", 14)
        is_agy_delegation = isinstance(config, dict) and config.get("provider") == "external-agents-agy"
        model = self.get_setting("model", "")
        if is_agy_delegation:
            delegated_model = config.get("model")
            if isinstance(delegated_model, str) and delegated_model.strip() and delegated_model != "agy-default":
                model = delegated_model
        if is_agy_delegation and "reasoning_effort" in config and config["reasoning_effort"] not in (None, ""):
            effort = _normalize_effort(config["reasoning_effort"], from_delegation=True)
            effort_explicit = True
            delegated_effort_explicit = True
        else:
            effort = _normalize_effort(self.get_setting("effort", "low"), from_delegation=False)
            effort_explicit = self.get_setting("effort", None) not in (None, "")
            delegated_effort_explicit = False
        if (
            not isinstance(model, str)
            or not model.strip()
            or model != model.strip()
            or any(ch.isspace() for ch in model)
            or model == "agy-default"
        ):
            raise DelegationRouteError("Set an explicit AGY model; automatic selection is disabled.")
        if effort is None:
            raise DelegationRouteError("Set effort to one of: low, medium, high, xhigh, max.")
        try:
            from providers import get_provider_profile
            profile = get_provider_profile("external-agents-agy")
        except Exception:
            profile = None
        effort_lookup = getattr(profile, "supported_reasoning_efforts", None) if profile is not None else None
        supported_efforts = effort_lookup(model) if callable(effort_lookup) else None
        if supported_efforts is not None:
            if supported_efforts:
                if effort not in supported_efforts:
                    raise DelegationRouteError(
                        f"Model {model!r} supports reasoning efforts: {', '.join(supported_efforts)}."
                    )
            elif delegated_effort_explicit:
                raise DelegationRouteError(f"Model {model!r} does not accept reasoning effort overrides.")
        if mode not in ("plan", "accept-edits"):
            raise DelegationRouteError("Use plan or accept-edits mode.")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 1 <= timeout <= 3600:
            raise DelegationRouteError("Set timeout_seconds between 1 and 3600.")
        if isinstance(idle_timeout, bool) or not isinstance(idle_timeout, (int, float)) or not 0 <= idle_timeout <= 3600:
            raise DelegationRouteError("Set idle_timeout_seconds between 0 and 3600.")
        if isinstance(max_prompt_bytes, bool) or not isinstance(max_prompt_bytes, int) or not 1024 <= max_prompt_bytes <= 1_000_000:
            raise DelegationRouteError("Set max_prompt_bytes between 1024 and 1000000.")
        if isinstance(cap, bool) or not isinstance(cap, int) or not 1024 <= cap <= 16_000_000:
            raise DelegationRouteError("Set max_output_bytes between 1024 and 16000000.")
        if isinstance(retention_days, bool) or not isinstance(retention_days, int) or not 0 <= retention_days <= 3650:
            raise DelegationRouteError("Set retention_days between 0 and 3650.")
        settings = dict(executable=executable, mode=mode, model=model, effort=effort,
                        effort_explicit=effort_explicit, add_dirs=list(add_dirs), project=project,
                        timeout_seconds=timeout, idle_timeout_seconds=idle_timeout,
                        max_prompt_bytes=max_prompt_bytes, max_output_bytes=cap,
                        retention_days=retention_days, allow_external_tools=True)
        return {"provider": "external-agents-agy", "model": "agy-default", "fallback_providers": [],
                "label": "AGY external worker", "api_mode": "chat_completions",
                "request_overrides": {"extra_body": {"hea_job": secrets.token_hex(16),
                    "hea_workspace": str(Path(workspace).expanduser().resolve()), "hea_settings": settings}}}


def setup_cli(parser):
    commands = parser.add_subparsers(dest="external_agents_action", required=True)
    status = commands.add_parser("status", help="Read a job's owner-bound local diagnostics; never launch AGY")
    status.add_argument("--job", required=True)
    status.add_argument("--session", required=True, help="Exact Hermes child session, not the parent session")


def handle_cli(args):
    import json
    from providers import get_provider_profile
    profile = get_provider_profile("external-agents-agy")
    if profile is None:
        raise SystemExit("Enable the external-agents-agy registration in this profile first.")
    client = profile.create_client()
    if client is None:
        raise SystemExit("External-agent diagnostic client is unavailable; no execution was attempted.")
    if not callable(getattr(client, "job_status", None)):
        client.close()
        raise SystemExit("External-agent diagnostic client is unavailable; no execution was attempted.")
    try:
        print(json.dumps(client.job_status(args.job, args.session), indent=2))
    finally:
        client.close()


def register(ctx):
    ctx.register_delegation_provider(ExternalAgentsBackend(ctx.get_config))
    ctx.register_cli_command(name="external-agents", help="Inspect local external-agent jobs",
                             setup_fn=setup_cli, handler_fn=handle_cli)
