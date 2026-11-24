"""Public provider selection, independent of stored native authentication."""
from dataclasses import dataclass

from .errors import ConfigurationError, PolicyViolation


@dataclass(frozen=True)
class SelectedProvider:
    name: str
    kind: str


def select_provider(config, explicit=None):
    name = config.active_provider if explicit is None else explicit
    spec = config.providers.get(name)
    if spec is None:
        raise ConfigurationError("The selected provider is not configured")
    return SelectedProvider(name, spec.kind)


class SharedProviderUnqualified(PolicyViolation):
    code = "PROVIDER_RUNTIME_UNQUALIFIED"


def require_shared_runtime(selection, *, role, stage):
    """There is not yet a trusted ordinary issuer for either adapter."""
    raise SharedProviderUnqualified(
        f"normal_native_policy_dispatch_unqualified: {selection.kind} {role} ({stage}); "
        "no trusted shared provider runtime, no native launch or legacy fallback"
    )


def reserve_owned_attempt(store, run, operation, provider, claim, *, frozen_policy, owns):
    """Commit the existing ordinary attempt slot; this does not authorize spawn."""
    from .store import Store

    key = "infra/" + operation + "/" + provider
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")

        def get(name):
            return store.checkpoint_get_db(db, run, name)

        if (get("control/cancel") or not owns(get) or get("skills/policy") != frozen_policy
                or any(get(name) is not None for name in
                       (key, "invocation/" + operation, "provider-result/" + operation))):
            raise PolicyViolation("Ordinary provider ownership changed or its launch is occupied")
        store._put(db, run, key, claim)
    if Store(store.root.parent, readonly=True).get(run, key) != claim:
        raise PolicyViolation("Ordinary provider attempt reservation did not commit")
