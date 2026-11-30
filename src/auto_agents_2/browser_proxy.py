"""Process-local proxy routing for real Playwright browser installs."""
import json

from .config import DEFAULT_BROWSER_INSTALL_TIMEOUT_SECONDS

_PROXY_KEYS = {prefix + name for prefix in ("", "npm_config_", "npm_package_config_")
               for name in ("http_proxy", "https_proxy", "all_proxy", "no_proxy", "noproxy", "proxy")}
_ROUTE_ENV = "AA2_PLAYWRIGHT_CHROMIUM_PROXY_ENV"

# Candidate recovery reserves one managed command. Keep both native installs
# in that process tree, sharing the original cache and stopping on failure.
_MIXED_INSTALL = """
const { spawnSync } = require('node:child_process');
const [cli, ...others] = process.argv.slice(1);
const ambient = { ...process.env };
const overrides = JSON.parse(ambient.AA2_PLAYWRIGHT_CHROMIUM_PROXY_ENV);
delete ambient.AA2_PLAYWRIGHT_CHROMIUM_PROXY_ENV;
const chromium = { ...ambient };
for (const [key, value] of Object.entries(overrides)) {
    if (value === null) delete chromium[key];
    else chromium[key] = value;
}
for (const [families, env] of [[['chromium'], chromium], [others, ambient]]) {
    const child = spawnSync(process.execPath, [cli, 'install', ...families], { env, stdio: 'inherit' });
    if (child.status !== 0) process.exit(child.status ?? 1);
}
""".strip()


def browser_install_timeout(config, families):
    if "chromium" in families:
        return config.chromium_download_timeout_seconds
    return DEFAULT_BROWSER_INSTALL_TIMEOUT_SECONDS


def browser_install(config, command, families, environment):
    """Return the installer argv, child environment and native log redactions."""
    argv = [*command, "install", *families]
    inherited = {key: value for key, value in environment.items() if key.lower() in _PROXY_KEYS}
    secrets = [value for key, value in inherited.items()
               if value and not key.lower().endswith(("no_proxy", "noproxy"))]
    if not config.chromium_download_use_proxy or "chromium" not in families:
        return argv, environment, secrets

    # Playwright drivers can consult lower-case and npm aliases before upper-case
    # variables. Clear them before setting an explicit proxy or forcing direct.
    proxy = config.download_proxy_url
    overrides = dict.fromkeys(inherited)
    overrides.update(HTTP_PROXY=proxy, HTTPS_PROXY=proxy, NO_PROXY="" if proxy else "*")
    if proxy:
        secrets.append(proxy)
    others = [family for family in families if family != "chromium"]
    if not others:
        return argv, {**{key: value for key, value in environment.items() if key not in inherited},
                      **{key: value for key, value in overrides.items() if value is not None}}, secrets

    node, cli = command
    # Chromium goes first so its shared ffmpeg component uses the same route.
    return ([node, "-e", _MIXED_INSTALL, "--", cli, *others],
            {**environment, _ROUTE_ENV: json.dumps(overrides)}, secrets)
