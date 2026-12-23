from __future__ import annotations

import json
import os
import shutil
import tomllib
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import (
    Field,
    PrivateAttr,
    ValidationError,
    field_validator,
    model_serializer,
    model_validator,
)

from .errors import ConfigurationError
from .models import Command, Record
from .util import digest, file_lock, redact, write_json

DEFAULT_BROWSER_INSTALL_TIMEOUT_SECONDS = 900
DesignChoice = Literal["auto", "reference", "sample"]

DEFAULT_EFFORTS = {
    "clarify": "deep", "coverage_review": "balanced", "provider_research": "deep",
    "prototype": "max", "design": "deep", "plan": "max", "implement": "deep",
    "review": "balanced", "verify": "balanced", "readme": "balanced",
    "recovery_diagnosis": "max", "decision": "deep",
}


class Profile(Record):
    file: str = ""
    model: str = ""
    effort: str = ""
    environment: dict[str, str | None] = {}
    extra_args: list[str] = []
    prompt_profile: str = "auto"


class ProviderConfig(Record):
    kind: str = Field(min_length=1)
    binary: str
    environment: dict[str, str | None] = {}
    profile_map: dict[str, str | Profile]
    extra_args: list[str] = []


class Execution(Record):
    max_parallel_tasks: int = Field(default=2, ge=1, le=32)
    max_rounds: int = Field(default=4, ge=1)
    max_stalled_rounds: int = Field(default=2, ge=1)
    max_stalled_replans: int = Field(default=2, ge=1)
    max_diagnosis_rounds: int = Field(default=2, ge=1)
    infra_retries: int = Field(default=3, ge=0, le=10)
    @model_validator(mode="before")
    @classmethod
    def legacy_token_budget(cls, value):
        if isinstance(value, dict):
            value = {k: v for k, v in value.items() if k != "max_tokens"}
        return value

    wait_poll_seconds: float = Field(default=1, gt=0)


class Cleanup(Record):
    interval_seconds: int = Field(default=60, ge=1)
    cache_max_bytes: int = Field(default=10 * 1024**3, ge=0)
    cache_ttl_seconds: int = Field(default=7 * 86400, ge=0)
    min_free_bytes: int = Field(default=5 * 1024**3, ge=0)


class Automation(Record):
    enabled: bool = True
    max_implementation_rounds: int = Field(default=12, ge=1)
    max_diagnosis_rounds: int = Field(default=4, ge=1)


class EnvironmentConfig(Record):
    conda: str = "conda"
    python_version: str = "3.11"
    node_version: str = "22"
    environment_file: str = ""
    requirements_file: str = ""
    playwright_browsers: list[Literal["chromium", "firefox", "webkit"]] = Field(default=["chromium"], min_length=1)


class SharedCacheConfig(Record):
    enabled: bool = False
    root: str = ""


class DeliveryConfig(Record):
    target_branch: str = ""
    max_reintegrations: int = Field(default=2, ge=0)
    max_runtime_retries: int = Field(default=3, ge=0)


class AttachmentCapture(Record):
    max_file_bytes: int = Field(default=64 * 1024**2, ge=1)
    max_total_bytes: int = Field(default=256 * 1024**2, ge=1)
    max_files: int = Field(default=256, ge=1)
    timeout_seconds: float = Field(default=120, gt=0)


class ResearchResolverConfig(Record):
    mode: Literal["https_json"]
    endpoint: str
    bootstrap_ips: list[str] = Field(min_length=1, max_length=16)

    @model_validator(mode="after")
    def validate_endpoint(self):
        import ipaddress

        import httpx

        from .network import public_address
        try:
            endpoint = httpx.URL(self.endpoint)
            if (endpoint.scheme != "https" or not endpoint.host or endpoint.username or endpoint.password
                    or endpoint.query or endpoint.fragment or endpoint.port == 0):
                raise ValueError
            if any("%" in value for value in self.bootstrap_ips):
                raise ValueError
            addresses = [str(ipaddress.ip_address(value)) for value in self.bootstrap_ips]
            if not all(public_address(value) for value in addresses):
                raise ValueError
        except (ValueError, httpx.InvalidURL):
            raise ValueError("Research resolver requires an HTTPS endpoint and approved public bootstrap IPs") from None
        self.endpoint = str(endpoint)
        self.bootstrap_ips = list(dict.fromkeys(addresses))
        return self


class ResearchDocumentAuthorization(Record):
    origin: str
    path_prefix: str

    @model_validator(mode="after")
    def validate_document_scope(self):
        from .research_destinations import normalize_document_authorization
        normalized = normalize_document_authorization(self.model_dump())
        self.origin, self.path_prefix = normalized["origin"], normalized["path_prefix"]
        return self


class Config(Record):
    schema_version: Literal[1] = 1
    config_revision: int = 0
    active_provider: str = "codex"
    _retired_dedicated_login: bool = PrivateAttr(default=False)
    providers: dict[str, ProviderConfig]
    efforts: dict[str, str] = DEFAULT_EFFORTS
    execution: Execution = Execution()
    automation: Automation = Automation()
    cleanup: Cleanup = Cleanup()
    attachment_capture: AttachmentCapture = AttachmentCapture()
    environment: EnvironmentConfig = EnvironmentConfig()
    download_proxy_url: str = ""
    design_choice: DesignChoice = "auto"
    design_reference_use_proxy: bool = Field(default=False, strict=True)
    conda_download_use_proxy: bool = Field(default=False, strict=True)
    chromium_download_use_proxy: bool = Field(default=False, strict=True)
    chromium_download_timeout_seconds: int = Field(
        default=DEFAULT_BROWSER_INSTALL_TIMEOUT_SECONDS, strict=True, ge=60, le=3600,
    )
    shared_cache: SharedCacheConfig = SharedCacheConfig()
    delivery: DeliveryConfig = DeliveryConfig()
    project_profile: Literal["auto", "python", "node", "python-node", "react", "next", "python-react", "python-next"] = "auto"
    verification: list[Command] = []
    sandbox_binary: str = "bwrap"
    sensitive_paths: list[str] = []
    prompting: dict[str, str] = {"model_adaptation": "auto"}
    research_resolver: ResearchResolverConfig | None = None
    research_document_authorizations: list[ResearchDocumentAuthorization] = []

    @model_validator(mode="wrap")
    @classmethod
    def read_retired_login_field(cls, value, handler):
        if not isinstance(value, dict) or "isolated_provider_login" not in value:
            return handler(value)
        value = dict(value)
        retired = value.pop("isolated_provider_login")
        if type(retired) is not bool:
            raise ValueError("The retired isolated_provider_login field must be boolean")
        config = handler(value)
        config._retired_dedicated_login = retired
        return config

    @property
    def retired_dedicated_login(self):
        """Historical marker only, never a launch setting or serialized field."""
        return self._retired_dedicated_login

    def require_current_provider_settings(self):
        if self.retired_dedicated_login:
            raise ConfigurationError(
                "The retired isolated_provider_login=true setting needs explicit migration; "
                "no automatic login, provider launch or config rewrite"
            )

    @model_serializer(mode="wrap")
    def omit_inactive_settings(self, handler):
        value = handler(self)
        if self.design_choice == "auto":
            value.pop("design_choice", None)
        if self.research_resolver is None:
            value.pop("research_resolver", None)
        if not self.research_document_authorizations:
            value.pop("research_document_authorizations", None)
        if not self.design_reference_use_proxy:
            value.pop("design_reference_use_proxy", None)
        if not self.conda_download_use_proxy:
            value.pop("conda_download_use_proxy", None)
        if not self.chromium_download_use_proxy:
            value.pop("chromium_download_use_proxy", None)
        if self.chromium_download_timeout_seconds == DEFAULT_BROWSER_INSTALL_TIMEOUT_SECONDS:
            value.pop("chromium_download_timeout_seconds", None)
        if not self.download_proxy_url:
            value.pop("download_proxy_url", None)
        return value

    def project_file(self, *, new_project: bool = False) -> dict:
        """Expose editable proxy settings on disk while preserving compact runtime records."""
        body = self.model_dump(mode="json")
        body.update(design_choice=self.design_choice, design_reference_use_proxy=self.design_reference_use_proxy,
                    conda_download_use_proxy=self.conda_download_use_proxy,
                    chromium_download_use_proxy=self.chromium_download_use_proxy,
                    download_proxy_url=self.download_proxy_url or ("http://proxy.example.test:8080" if new_project else ""))
        return body

    @model_validator(mode="before")
    @classmethod
    def merge_stage_defaults(cls, value):
        if isinstance(value, dict) and isinstance(value.get("efforts", {}), dict):
            value = {**value, "efforts": {**DEFAULT_EFFORTS, **value.get("efforts", {})}}
        return value

    @model_validator(mode="after")
    def validate_providers(self):
        if self.active_provider not in self.providers:
            raise ValueError("active_provider must be one of providers")
        return self

    @field_validator("download_proxy_url")
    @classmethod
    def validate_download_proxy(cls, url):
        if not url:
            return url
        try:
            proxy = urlsplit(url)
            if (proxy.scheme not in {"http", "https"} or not proxy.hostname or proxy.port == 0
                    or proxy.path not in {"", "/"} or any(c in url for c in "@?#$\\")
                    or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url)):
                raise ValueError
        except ValueError:
            raise ValueError("download_proxy_url must be a credential-free HTTP(S) proxy URL") from None
        return url


def default_config(*, shared_cache: bool = False) -> Config:
    native = Path(os.environ.get("CODEX_HOME", "~/.codex")).expanduser()
    mapping = {}
    for level, effort in (("balanced", "medium"), ("deep", "high"), ("max", "max")):
        mapping[level] = level if (native / f"{level}.config.toml").is_file() else Profile(effort=effort)
    return Config(shared_cache=SharedCacheConfig(enabled=shared_cache), providers={
        "codex": ProviderConfig(kind="codex", binary="codex", environment={
            "CODEX_HOME": str(native), "CODEX_API_KEY": None, "OPENAI_API_KEY": None,
        }, profile_map=mapping),
        "antigravity": ProviderConfig(kind="antigravity", binary="agy", profile_map={
            "balanced": Profile(effort="medium"), "deep": Profile(effort="high"),
            "max": Profile(effort="high"),
        }),
    })


class ConfigStore:
    def __init__(self, project: Path):
        self.project = project.resolve()
        self.path = self.project / ".aa2/config.json"
        if self.path.parent.is_symlink():
            raise ConfigurationError("Project configuration must use a local .aa2 directory")

    def initialize(self, *, shared_cache: bool = False) -> Config:
        with file_lock(self.path.with_suffix(".lock")):
            if not self.path.exists():
                write_json(self.path, default_config(shared_cache=shared_cache).project_file(new_project=True))
        return self.load()

    def load(self) -> Config:
        try:
            return Config.model_validate_json(self.path.read_text())
        except ValidationError as exc:
            schema = Config.model_json_schema()
            known = {"agent_timeout", *schema.get("properties", {})}
            for definition in schema.get("$defs", {}).values():
                known.update(definition.get("properties", {}))
            locations = [".".join(str(part) if part in known else "<key>" for part in e["loc"])
                         for e in exc.errors(include_input=False, include_context=False)]
            raise ConfigurationError("Invalid configuration fields: " + ", ".join(locations)) from None
        except (OSError, ValueError):
            raise ConfigurationError("Cannot read or validate configuration") from None

    def select_target(self, branch: str):
        try:
            with file_lock(self.path.with_suffix(".lock")):
                cfg = self.load()
                cfg.require_current_provider_settings()
                body = cfg.project_file()
                body["delivery"]["target_branch"] = branch
                body["config_revision"] = cfg.config_revision + 1
                Config.model_validate(body)
                write_json(self.path, body)
        except (OSError, ValueError, TypeError):
            raise ConfigurationError("Cannot validate or update configuration") from None

    def activate(self, provider: str, expected_revision: int | None = None) -> tuple[str, str]:
        try:
            with file_lock(self.path.with_suffix(".lock")):
                cfg = self.load()
                cfg.require_current_provider_settings()
                if provider not in cfg.providers:
                    raise ConfigurationError(f"Provider is not configured: {provider}")
                old = cfg.active_provider
                if expected_revision is not None and cfg.config_revision != expected_revision:
                    return old, old
                # Mutate the validated snapshot, avoiding a second unvalidated read.
                body = cfg.project_file()
                body["active_provider"] = provider
                body["config_revision"] = cfg.config_revision + 1
                try:
                    write_json(self.path, body)
                except OSError:
                    raise ConfigurationError("Cannot update configuration") from None
                return old, provider
        except (OSError, ValueError, TypeError):
            raise ConfigurationError("Cannot validate or update configuration") from None

    def resolve_ordinary(self, stage: str, provider: str | None = None, *, config: Config | None = None) -> dict:
        """Resolve AA2's public launch selection; native account inputs belong to the CLI."""
        from .provider_admission import select_provider

        cfg = self.load() if config is None else config
        selected = select_provider(cfg, provider)
        spec = cfg.providers[selected.name]
        if spec.kind not in {"codex", "antigravity"}:
            raise ConfigurationError("The selected provider kind has no ordinary adapter")
        level = cfg.efforts.get(stage, cfg.efforts.get("review", "balanced"))
        if level not in spec.profile_map:
            raise ConfigurationError(f"{selected.name}: no profile for level {level}")
        profile = spec.profile_map[level]
        native_profile = ""
        if isinstance(profile, str):
            if spec.kind == "codex":
                if (not profile or Path(profile).name != profile or profile in {".", ".."}
                        or "\\" in profile or "\x00" in profile):
                    raise ConfigurationError("Native profile must be a single profile name")
                native_profile = profile
                profile = Profile()
            else:
                profile = Profile(file=profile)
        profile = self._read_aa2_profile(profile)
        extra = profile.extra_args + spec.extra_args
        if any("\x00" in arg for arg in extra):
            raise ConfigurationError("Unsupported provider argument or setting (value omitted)")
        validate_extra_args(extra, kind=spec.kind)
        model, effort = _argument_selection(profile, extra)
        # Inspect only the effective command-search path, not an inherited shell
        # snapshot. None has the same lookup semantics as an explicitly unset PATH.
        path = profile.environment.get("PATH", spec.environment.get("PATH", os.environ.get("PATH")))
        search_path = os.defpath if path is None else os.path.expanduser(path)
        command = os.path.expanduser(spec.binary)
        try:
            binary = shutil.which(command, path=search_path)
            if not binary:
                raise ConfigurationError("The selected provider executable was not found")
            binary = str(Path(binary).absolute())
            target = str(Path(binary).resolve(strict=True))
        except (OSError, RuntimeError, ValueError) as exc:
            raise ConfigurationError("Cannot resolve the selected provider executable") from exc
        public = {"provider": selected.name, "kind": selected.kind, "level": level,
                  "model": model, "effort": effort, "native_profile": native_profile,
                  "extra_args": redact(extra),
                  "prompt_profile": profile.prompt_profile}
        return {**public, "binary": binary, "args": extra, "command_path": search_path,
                "fingerprint": digest(["ordinary-provider-selection-v1", public, binary, target])}

    def _read_aa2_profile(self, profile: Profile) -> Profile:
        if not profile.file:
            return profile
        path = Path(profile.file).expanduser()
        if not path.is_absolute():
            path = self.path.parent / path
        try:
            profile = Profile.model_validate_json(path.read_bytes())
        except (OSError, ValueError):
            raise ConfigurationError("Invalid AA2 provider profile file") from None
        # Only public parsed settings feed ordinary identity. In particular, a
        # JSON profile can contain environment overrides and is not hashed raw.
        return profile

    def resolve(self, stage: str, provider: str | None = None, *, isolated_native=False) -> dict:
        cfg = self.load()
        name = provider or cfg.active_provider
        if name not in cfg.providers:
            raise ConfigurationError(f"Unknown provider: {name}")
        spec = cfg.providers[name]
        level = cfg.efforts.get(stage, cfg.efforts.get("review", "balanced"))
        if level not in spec.profile_map:
            raise ConfigurationError(f"{name}: no profile for level {level}")
        profile = spec.profile_map[level]
        if isolated_native and (not isinstance(profile, Profile) or profile.file or profile.environment
                or profile.extra_args or spec.environment or spec.extra_args or not Path(spec.binary).is_absolute()
                or Path(spec.binary).resolve() != Path(spec.binary)):
            raise ConfigurationError("Isolated provider preparation needs its exact executable and inline profile")
        environment = {} if isolated_native else dict(os.environ)
        for key, value in spec.environment.items():
            if value is None:
                environment.pop(key, None)
            else:
                environment[key] = os.path.expanduser(value)
        native_profile = ""
        model = ""
        fingerprints = []
        if isinstance(profile, str):
            if spec.kind != "codex":
                profile = Profile(file=profile)
            else:
                if Path(profile).name != profile or profile in {".", ".."} or "\\" in profile:
                    raise ConfigurationError("Native profile must be a single profile name")
                native_profile = profile
                home = Path(environment.get("CODEX_HOME", "~/.codex")).expanduser()
                file = home / f"{profile}.config.toml"
                try:
                    from .transports import native_input_bytes
                    settings = {}
                    raw_base = native_input_bytes(home / "config.toml", optional=True)
                    if raw_base:
                        settings.update(tomllib.loads(raw_base.decode()))
                        fingerprints.append(digest(raw_base))
                    raw_profile = native_input_bytes(file)
                    settings.update(tomllib.loads(raw_profile.decode()))
                    fingerprints.append(digest(raw_profile))
                except (OSError, ValueError) as exc:
                    raise ConfigurationError("Cannot read or parse native provider profile") from exc
                profile = Profile(model=str(settings.get("model", "")),
                                  effort=str(settings.get("model_reasoning_effort", "")))
        if profile.file:
            file = Path(profile.file).expanduser()
            if not file.is_absolute():
                file = self.path.parent / file
            try:
                profile = Profile.model_validate_json(file.read_text())
                fingerprints.append(digest(file.read_bytes()))
            except (OSError, ValueError) as exc:
                raise ConfigurationError(f"Invalid profile file: {file}") from exc
        for key, value in profile.environment.items():
            if value is None:
                environment.pop(key, None)
            else:
                environment[key] = os.path.expanduser(value)
        extra = profile.extra_args + spec.extra_args
        validate_extra_args(extra, kind=spec.kind)
        model, effort = _argument_selection(profile, extra)
        binary = shutil.which(os.path.expanduser(spec.binary), path=environment.get("PATH", os.defpath))
        if not binary:
            raise ConfigurationError(f"Provider executable not found: {spec.binary}")
        public = {"provider": name, "kind": spec.kind, "level": level, "model": model,
                  "effort": effort, "native_profile": native_profile,
                  "extra_args": redact(extra), "profile_hashes": fingerprints,
                  "prompt_profile": profile.prompt_profile}
        from .workspace import file_digest
        try:
            native_hash = ""
            if spec.kind == "codex" and not isolated_native:
                from .transports import native_input_bytes
                native = Path(environment.get("CODEX_HOME", "~/.codex")).expanduser() / "config.toml"
                native_hash = digest(native_input_bytes(native, optional=True))
            tag = "provider-isolated-inline-v1" if isolated_native else "provider-execution-v3"
            public["fingerprint"] = digest([tag, public, str(Path(binary).resolve()),
                file_digest(Path(binary)), environment, native_hash])
        except OSError as exc:
            raise ConfigurationError("Cannot establish provider execution identity") from exc
        return {**public, "binary": binary, "environment": environment, "args": extra}


def split_model_args(args: list[str]):
    """Keep every non-model option in order, including billing and routing settings."""
    fixed, choices = [], []
    index = 0
    while index < len(args):
        end = index + (1 if "=" in args[index] else 2)
        option = args[index:end]
        try:
            validate_extra_args(option, model_selection_only=True)
        except ConfigurationError:
            fixed.extend(option)
        else:
            choices.append([index, option])
        index = end
    return fixed, choices


def fixed_arguments(args):
    return split_model_args(args)[0]


def _argument_selection(profile: Profile, extra: list[str]) -> tuple[str, str]:
    model = profile.model
    effort = profile.effort
    i = 0
    while i < len(extra):
        key, separator, value = extra[i].partition("=")
        if not separator:
            i += 1
            value = extra[i]
        if key in {"-m", "--model"}:
            model = value
        elif key == "--effort":
            effort = value
        elif key in {"-c", "--config"}:
            setting, _, value = value.partition("=")
            if setting == "model":
                model = value.strip().strip("\"'")
            elif setting == "model_reasoning_effort":
                effort = value.strip().strip("\"'")
        i += 1
    return model, effort


def _antigravity_billing_settings(pairs):
    # Reject duplicate keys as well as non-billing settings before passing JSON
    # to the CLI. Strict booleans avoid JSON coercion or truthy string values.
    if len(pairs) != 1 or pairs[0][0] != "useG1Credits" or type(pairs[0][1]) is not bool:
        raise ValueError
    return dict(pairs)


def validate_extra_args(args: list[str], *, kind: str = "", model_selection_only: bool = False) -> None:
    settings_seen = False
    permitted_values = {"--model", "-m", "--effort"}
    permitted_settings = {"model", "model_reasoning_effort"}
    if not model_selection_only:
        permitted_values.add("--print-timeout")
        permitted_settings.update({"model_provider", "service_tier"})
    i = 0
    while i < len(args):
        arg = args[i]
        key = arg.split("=", 1)[0]
        if key == "--settings" and kind == "antigravity" and not settings_seen and not model_selection_only:
            value = arg.partition("=")[2] if "=" in arg else args[i + 1] if i + 1 < len(args) else ""
            try:
                settings = json.loads(value, object_pairs_hook=_antigravity_billing_settings)
                if not isinstance(settings, dict):
                    raise ValueError
            except (ValueError, RecursionError):
                raise ConfigurationError("Unsupported Antigravity session settings") from None
            settings_seen = True
            i += 1 if "=" in arg else 2
            continue
        if key in permitted_values:
            value = arg.partition("=")[2] if "=" in arg else args[i + 1] if i + 1 < len(args) else ""
            if not value.strip() or "=" not in arg and value.startswith("-"):
                raise ConfigurationError("Unsupported provider argument or setting (value omitted)")
            i += 1 if "=" in arg else 2
            if i > len(args):
                raise ConfigurationError("Unsupported provider argument or setting (value omitted)")
            continue
        if arg in {"-c", "--config"} and i + 1 < len(args):
            setting, separator, value = args[i + 1].partition("=")
            if not separator or not value.strip().strip("\"'"):
                raise ConfigurationError("Unsupported provider argument or setting (value omitted)")
            if setting not in permitted_settings:
                raise ConfigurationError("Unsupported provider argument or setting (value omitted)")
            i += 2
            continue
        raise ConfigurationError("Unsupported provider argument or setting (value omitted)")
