"""Project-only mount preparation for an already owned ordinary provider call."""

from pathlib import Path

from . import skill_projection
from .errors import PolicyViolation
from .provider_permissions import ProviderMount, canonical_path, validate_mounts
from .review_materials import ReviewMaterials
from .util import digest


def _component(value):
    if type(value) is not str or not value or value in {".", ".."} or Path(value).name != value:
        raise PolicyViolation("Ordinary provider mount path needs its exact controller identifier")
    return value


def _mount(source, purpose, permission="read", target=None):
    return ProviderMount(source=str(source), target=str(target if target is not None else source),
                         permission=permission, purpose=purpose)


def _overlaps(left, right):
    return left.is_relative_to(right) or right.is_relative_to(left)


def require_adapter_outside_project(project, mounts, *, normal_resolver=False):
    """Adapter-specific mounts cannot expose or overlay the business namespace."""
    project = canonical_path(str(project))
    for row in mounts:
        resolver_alias = False
        if normal_resolver and row.target == "/etc/resolv.conf":
            from .ordinary_native_runtime import is_linux_resolver_mount
            resolver_alias = is_linux_resolver_mount(row)
        backing = canonical_path(row.source)
        target = Path(row.target) if resolver_alias else canonical_path(row.target)
        if any(_overlaps(path, project) for path in (backing, target)):
            raise PolicyViolation("Provider adapter mount overlaps the project or controller state")


def prepare_business_policy(candidates, policy, access, *, transport_attempt, materials):
    """Build only the exact business mounts; does not authorize or launch a provider."""
    state = canonical_path(str(candidates.store.root))
    run = _component(policy.run)
    ref = access.candidate
    if (policy.version != 2 or not policy.skill_projection or policy.mounts or ref is None or ref.run != run
            or policy.access_hash != digest(access.model_dump()) or type(materials) is not ReviewMaterials):
        raise PolicyViolation("Ordinary business mounts need an owned unprojected policy and admitted materials")
    source = canonical_path(ref.source)
    if source != state / "candidates" / run / _component(ref.id) / "source":
        raise PolicyViolation("Ordinary business source differs from its exact candidate")
    git = source.parent / "public-git"
    attempt = state / "attempts" / run / _component(transport_attempt)
    scratch, output = attempt / "tmp", attempt / "out"
    if not all(canonical_path(str(path)).is_dir() for path in (source, git, scratch, output)):
        raise PolicyViolation("Ordinary business source, Git, or attempt directory is unavailable")

    required = {attempt / "schema.json", attempt / "prompt.txt"}
    artifacts, view = state / "artifacts", attempt / "artifact-view"
    admitted = {canonical_path(path): entry for path, entry in materials.files.items()}
    attachment = {path.relative_to(artifacts).as_posix(): entry for path, entry in admitted.items()
                  if path.is_relative_to(artifacts) and path != artifacts}
    expected_projection = {str(view): attachment} if attachment else {}
    if (materials.workspace != (git if policy.role == "author" else source)
            or not required.issubset(admitted) or len(admitted) != len(required) + len(attachment)
            or materials.projections != expected_projection):
        raise PolicyViolation("Ordinary business materials are not the exact attempt inputs")
    materials.verify()

    skill_rows = skill_projection.require_projection(candidates, policy, source, cwd=source)
    skills = [ProviderMount.model_validate(row) for row in skill_rows]
    for row in skills:
        backing, target = canonical_path(row.source), canonical_path(row.target)
        if (not backing.is_relative_to(state)
                or _overlaps(target, state.parent) and not target.is_relative_to(source)):
            raise PolicyViolation("Frozen skill projection overlaps the original project or controller state")
    rows = [
        _mount(source, "source", "write" if policy.role == "author" else "read"),
        _mount(git, "public_git", target=source / ".git"),
        *(_mount(path, "material") for path in sorted(required)),
        *([_mount(view, "material", target=artifacts)] if attachment else []),
        _mount(scratch, "scratch", "write"),
        _mount(output, "output", "write"),
        *skills,
    ]
    validate_mounts(rows, role=policy.role, source=source, skill_mounts=skill_rows)
    return policy.model_copy(update={"mounts": rows})
