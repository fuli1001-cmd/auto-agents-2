"""Process-local routing for Conda environment downloads."""
from __future__ import annotations

import json
import re

from .errors import EnvironmentCommandError, RetryableInfrastructureError, ToolchainUnavailable
from .util import write_json

_PROXY_ENV = {"http_proxy", "https_proxy", "all_proxy", "no_proxy"}
_PROXY_KEY = re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*(?:://[a-zA-Z0-9_.:%\[\]-]+)?")


def _unavailable(status, action):
    return ToolchainUnavailable("Conda proxy configuration", status, action)


async def _proxy_map(command, conda, workspace, env, reads):
    try:
        raw = await command([conda, "config", "--show", "proxy_servers", "--json"],
                            workspace, env, [], reads, timeout=30, conda_config_probe=True)
        mapping = json.loads(raw)["proxy_servers"]
        if not isinstance(mapping, dict) or any(
                not _PROXY_KEY.fullmatch(key) or (value is not None and not isinstance(value, str))
                for key, value in mapping.items()):
            raise ValueError
        return mapping
    except (EnvironmentCommandError, RetryableInfrastructureError, KeyError, TypeError, ValueError):
        raise _unavailable("unverified", "Check that Conda reports its effective proxy configuration inside the AA2 sandbox.") from None


async def conda_download(manager, config, argv, workspace, env, writes, reads, **options):
    if env.get("CONDARC"):
        raise _unavailable("explicit_condarc", "Replacing explicit CONDARC could discard its settings or policy "
                           "markers. Run AA2 without an explicit CONDARC, or ask its administrator to resolve the conflict.")

    download_env = {key: value for key, value in env.items() if key.lower() not in _PROXY_ENV}
    probe_env = {**download_env, "CONDA_REPORT_ERRORS": "false"}
    probe_reads = [*reads, *writes, *options.get("cache_writes", ())]
    inherited = await _proxy_map(manager._command, argv[0], workspace, probe_env, probe_reads)
    selected = config.download_proxy_url if config.conda_download_use_proxy else ""
    override = dict.fromkeys(sorted({"http", "https", *inherited}), selected)
    # Keep inherited values only as in-memory redactions for native diagnostics.
    redactions = [value for value in inherited.values() if value]
    redactions.extend(value for key, value in env.items() if key.lower() in _PROXY_ENV)
    if selected:
        redactions.append(selected)

    with manager.resources.temporary("conda-proxy") as directory:
        directory.chmod(0o700)
        overlay = directory / "condarc"
        write_json(overlay, {"proxy_servers": override})
        download_env["CONDARC"] = str(overlay)
        effective = await _proxy_map(manager._command, argv[0], workspace,
                                     {**probe_env, "CONDARC": str(overlay)}, [*probe_reads, overlay])
        matches = effective == override if selected else not any(effective.values())
        if not matches:
            raise _unavailable("conflict", "Conda's effective proxy settings conflict with the AA2 override. "
                               "Check for a protected #!final proxy policy; ask its administrator to resolve the conflict.")
        return await manager._command(argv, workspace, download_env, writes, [*reads, overlay],
                                      log_secrets=redactions, **options)
