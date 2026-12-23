"""Public provider selection, independent of stored native authentication."""
import sys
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



def require_supported_ordinary_selection(selection):
    """Public startup guard, without provider state, profile or login inspection."""
    if sys.platform != "linux" or selection.kind not in {"codex", "antigravity"}:
        raise SharedProviderUnqualified("Ordinary provider startup requires a supported Linux adapter")

def reserve_owned_attempt(store, run, operation, provider, claim, *, frozen_policy, owns=None, owns_db=None,
                          launch=None):
    """Commit the existing ordinary attempt slot; this does not authorize spawn."""
    from .store import Store

    if (owns is None) == (owns_db is None):
        raise ValueError("An ordinary reservation needs exactly one controller owner check")
    prefix = "infra/" + operation + "/"
    key = prefix + provider
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")

        def get(name):
            return store.checkpoint_get_db(db, run, name)

        def another_provider_occupied():
            for name in store.checkpoint_keys_db(db, run, prefix=prefix):
                if name == key:
                    continue
                retained = get(name)
                # Legacy simple-name slots own this operation. A slash-bearing
                # alias may look like a nested operation, so require its explicit
                # ordinary operation binding rather than blocking child calls.
                if retained is not None and ("/" not in name[len(prefix):]
                        or isinstance(retained, dict) and retained.get("kind") == "ordinary_shared_provider"
                        and retained.get("operation") == operation):
                    return True
            return False

        from .provider_recovery import current, replacing
        recovery = current(store, run, operation) if launch else None
        occupied = get(key)
        if (get("control/cancel") or get("skills/policy") != frozen_policy
                or (occupied is not None and not (recovery and replacing(store, run, operation, occupied)))
                or any(get(name) is not None for name in ("invocation/" + operation, "provider-result/" + operation))
                or another_provider_occupied()
                or not (owns_db(db) if owns_db is not None else owns(get))):
            raise PolicyViolation("Ordinary provider ownership changed or its launch is occupied")
        if launch is not None:
            from .model_selection import record_selection
            cfg = launch.router.config.load()
            selected = launch.router.config.resolve_ordinary(launch.ticket.stage, config=cfg)
            record_selection(store, db, launch, claim, cfg, selected)
            if recovery:
                recovery.reserve(db, launch, claim, cfg, selected)
        store._put(db, run, key, claim)
    if Store(store.root.parent, readonly=True).get(run, key) != claim:
        raise PolicyViolation("Ordinary provider attempt reservation did not commit")
