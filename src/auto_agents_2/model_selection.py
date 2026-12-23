"""Reconstruct public AA2 model choices for verification only, never for a new launch."""
import json
from pathlib import Path

from .config import Config, Profile, fixed_arguments, split_model_args, validate_extra_args
from .errors import ConfigurationError
from .evidence import invocation_identity
from .faults import StateConflict
from .util import digest, redact


def _restore(args, choices):
    fixed = fixed_arguments(args)
    for index, option in choices:
        validate_extra_args(option, model_selection_only=True)
        fixed[index:index] = option
    return fixed


def choices(cfg):
    """Only project model fields. Never snapshot environment, file contents or native settings."""
    return redact({"efforts": cfg.efforts, "providers": {
        name: {"args": split_model_args(spec.extra_args)[1], "profiles": {
            level: [profile.model, profile.effort, split_model_args(profile.extra_args)[1]]
            for level, profile in spec.profile_map.items() if isinstance(profile, Profile)}}
        for name, spec in cfg.providers.items()}})


def restore(cfg, saved):
    original = cfg.model_copy(deep=True)
    try:
        original.efforts = saved["efforts"].copy()
        for name, spec in original.providers.items():
            source = saved["providers"][name]
            spec.extra_args = _restore(spec.extra_args, source["args"])
            for level, profile in spec.profile_map.items():
                if isinstance(profile, Profile):
                    profile.model, profile.effort, args = source["profiles"][level]
                    profile.extra_args = _restore(profile.extra_args, args)
        if choices(original) != saved:
            raise ValueError
    except (KeyError, TypeError, ValueError, AttributeError, ConfigurationError) as exc:
        raise StateConflict("无法核对原调用的模型配置记录。") from exc
    return original


def execution_scope(selected):
    binary = selected["binary"]
    return digest([selected["provider"], selected["kind"], binary, str(Path(binary).resolve(strict=True)),
                   selected["prompt_profile"], fixed_arguments(selected["args"])])


def fixed_config(cfg):
    """Keep stage-independent execution settings for multi-round workflows."""
    frozen = cfg.model_copy(deep=True)
    frozen.efforts = {}
    for spec in frozen.providers.values():
        spec.extra_args = fixed_arguments(spec.extra_args)
        for profile in spec.profile_map.values():
            if isinstance(profile, Profile):
                profile.model = profile.effort = ""
                profile.extra_args = fixed_arguments(profile.extra_args)
    return frozen


def progress_binding(engine, run, stage, state):
    """Keep the initial selection as provenance. Each dispatch freezes its own choice."""
    cfg = engine.config.load()
    selected = engine.config.resolve_ordinary(stage, config=cfg)
    initial = state.get("selection") if state else selected["fingerprint"]
    if not initial:
        raise StateConflict("补审进度缺少原始模型选择。")
    if state and "selection_scope" not in state:
        # Older progress only pinned the original selection. Find the corresponding
        # cleanup if available, without resolving unrelated profiles.
        if initial != selected["fingerprint"]:
            with engine.store.connect() as db:
                attempts = (engine.store.checkpoint_get_db(db, run, name) for name in state["observations"]
                            if name.startswith("provider-cleanup/"))
                attempt = next((v["attempt"] for v in attempts if v and v.get("config_hash") == initial), "")
                if not any(legacy_matches(engine.config, db, run, cfg, stage, attempt, initial)):
                    raise StateConflict("无法核对旧版补审的原模型选择。")
        return {"selection": initial}
    return {"selection": initial, "selection_scope": digest([
        stage, initial, fixed_config(cfg).model_dump(mode="json"), execution_scope(selected)])}


def legacy_configs(db, run, cfg, stage, attempt):
    """Bounded candidates for pre-upgrade calls. A candidate alone proves nothing."""
    row = db.execute("SELECT data FROM runs WHERE id=?", (run,)).fetchone()
    admitted = json.loads(row[0]).get("config") if row else None
    if admitted:
        try:
            yield restore(cfg, choices(Config.model_validate(admitted)))
        except (ValueError, StateConflict):
            pass  # A redacted admission record may not be a complete Config.
    started = db.execute("SELECT json_extract(data,'$.level') FROM events WHERE run_id=? "
                         "AND kind='agent.started' AND json_extract(data,'$.attempt')=?", (run, attempt)).fetchall()
    prior = cfg.model_copy(deep=True)
    spec = prior.providers[prior.active_provider]
    if len(started) == 1 and started[0][0] in spec.profile_map:
        prior.efforts[stage] = started[0][0]
    yield prior
    if spec.extra_args:
        spec.extra_args = fixed_arguments(spec.extra_args)
        yield prior


def legacy_matches(config, db, run, cfg, stage, attempt, selection):
    """Old calls have no independent scope digest. Only accept reproducible fingerprints."""
    current = config.resolve_ordinary(stage, config=cfg)
    for prior in legacy_configs(db, run, cfg, stage, attempt):
        try:
            previous = config.resolve_ordinary(stage, config=prior)
        except ConfigurationError:
            continue
        if previous["fingerprint"] == selection and execution_scope(current) == execution_scope(previous):
            yield prior


def record_selection(store, db, launch, claim, cfg, selected):
    """Same transaction as the claim. The operator's actual choices are never changed."""
    from .provider_recovery import _key

    ticket = launch.ticket
    if selected["fingerprint"] != ticket.selection or selected["provider"] != ticket.provider:
        raise StateConflict("模型选择在派发前发生变化。")
    key = _key(ticket.run, ticket.operation) + "models/" + claim["attempt"]
    record = {"owner": claim["owner"], "selection": ticket.selection, "choices": choices(cfg),
              "scope": execution_scope(selected), "settings": digest(fixed_config(cfg).model_dump(mode="json"))}
    store._put(db, ticket.run, key, record, provider_recovery=True)


def historical_config(config, cfg, db, get, claim, selection, matches, *, check_runtime=False):
    """Rebuild only model options. Callers still verify the full invocation and cleanup."""
    from .provider_recovery import _key

    if not all(isinstance(claim.get(key), str) and claim[key] for key in
               ("stage", "run", "operation", "provider", "attempt", "owner")):
        raise StateConflict("模型调用缺少完整派发记录。")
    stage, run, provider = claim["stage"], claim["run"], claim["provider"]
    prefix = _key(run, claim["operation"])
    snapshot = get(prefix + "models/" + claim["attempt"])
    if snapshot is not None:
        if (not isinstance(snapshot, dict) or snapshot.get("owner") != claim.get("owner")
                or snapshot.get("selection") != selection or not snapshot.get("choices") or not snapshot.get("scope")):
            raise StateConflict("原调用的派发、模型选择和回执不一致。")
        if check_runtime and execution_scope(config.resolve_ordinary(stage, provider, config=cfg)) != snapshot["scope"]:
            raise StateConflict("原调用的执行环境或非模型参数发生变化。")
        return restore(cfg, snapshot["choices"])
    if matches(cfg) and (not check_runtime or config.resolve_ordinary(
            stage, provider, config=cfg)["fingerprint"] == selection):
        return cfg
    for original in legacy_matches(config, db, run, cfg, stage, claim["attempt"], selection):
        if matches(original):
            return original
    if check_runtime:
        raise StateConflict("无法核对原调用的模型选择、输入和执行约束。")
    return cfg  # The caller still checks both historical identities.


def rejected_input(engine, db, get, stage, operation, context, schema, work, source):
    """Recompute the transport identity under the failed call's own selection."""
    cfg = engine.config.load()
    provider = cfg.active_provider
    claim = get(f"infra/{operation}/{provider}") or {}
    if not isinstance(claim, dict) or not claim.get("attempt"):
        raise StateConflict("原调用缺少派发记录。")
    cleanup = get("provider-cleanup/" + claim["attempt"]) or {}
    selection = cleanup.get("config_hash") if isinstance(cleanup, dict) else None
    if not selection or (claim.get("operation"), claim.get("stage"), claim.get("provider")) != (
            operation, stage, provider):
        raise StateConflict("原调用缺少对应的模型选择或清理回执。")
    execution = digest(["ordinary-shared-transport-v1", provider, selection])

    def identity(candidate):
        return invocation_identity(stage, context, schema, work, candidate, source, execution)

    original = historical_config(engine.config, cfg, db, get, claim, selection,
                                 lambda candidate: identity(candidate) == cleanup.get("input_identity"), check_runtime=True)
    return original, selection, identity(original)
