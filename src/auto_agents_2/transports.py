"""Provider-specific CLI syntax. Routing and workflow code depend on CLITransport."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Protocol


def native_input_bytes(path, *, optional=False):
    """Do not turn a selected input into access to a linked, different target."""
    from .errors import ConfigurationError, PolicyViolation
    from .safe_files import directory_fd, regular_file
    try:
        with directory_fd(path.parent) as parent, regular_file(parent, path.name) as stream:
            info = os.fstat(stream.fileno())
            limit = 32 * 1024**2
            if info.st_nlink != 1 or info.st_size > limit:
                raise ValueError("Selected native input is linked or too large")
            raw = stream.read(limit + 1)
            if len(raw) > limit:
                raise ValueError("Selected native input is too large")
            return raw
    except FileNotFoundError as error:
        if optional:
            return b""
        raise ConfigurationError("Selected native input is missing") from error
    except (OSError, ValueError) as error:
        raise PolicyViolation("Selected native input must be an unlinked regular file") from error


class CLITransport(Protocol):
    stdin_prompt: bool
    auth_patterns: tuple[str, ...]
    max_prompt_characters: int | None

    def native_home(self, environment: dict) -> Path: ...
    def encode_prompt(self, prompt: str) -> bytes: ...
    def argv(self, effective: dict, workspace: Path, schema: Path, output: Path,
             prompt: str, previous: str | None, images: list[Path], context_files=(), *, access=None) -> list[str]: ...


def ordinary_cli_options(selected):
    """Emit the resolved model and effort once, leaving the selection receipt intact."""
    from .config import fixed_arguments
    from .errors import ConfigurationError

    args = fixed_arguments(selected["args"])
    model, effort = selected["model"], selected["effort"]
    if model.startswith("-") or effort.startswith("-"):
        raise ConfigurationError("Invalid model or reasoning option")
    if selected["native_profile"]:
        # A native profile is issued with -p. Explicit overrides must still reach Codex.
        if model:
            args.extend(["--model", model])
        if effort:
            args.extend(["-c", "model_reasoning_effort=" + effort])
    return {**selected, "args": args}


class CodexTransport:
    stdin_prompt = True
    auth_patterns = ("*.toml", "auth.json", "*.config.toml")
    # Codex turn/start rejects longer inputs before the model is invoked.
    max_prompt_characters = 1048576

    def native_home(self, environment):
        return Path(environment.get("CODEX_HOME", "~/.codex")).expanduser()

    def display_profile_settings(self, effective, environment):
        """Best-effort display of public settings, without changing the launch."""
        import tomllib

        from .errors import ConfigurationError, PolicyViolation

        name = effective.get("native_profile") or ""
        if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}", name):
            return {}
        try:
            path = self.native_home(environment) / (name + ".config.toml")
            settings = tomllib.loads(native_input_bytes(path, optional=True).decode())
        except (ConfigurationError, PolicyViolation, ValueError, OSError):
            return {}
        model, effort = settings.get("model"), settings.get("model_reasoning_effort")
        result = {}
        if not effective.get("model") and isinstance(model, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}", model):
            result["display_model"] = model
        if not effective.get("effort") and isinstance(effort, str) and effort in {
            "none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra",
        }:
            result["display_effort"] = effort
        return result

    def input_files(self, effective):
        # The ordinary CLI needs its base settings, credentials and selected profile,
        # not every unrelated profile or historical native-home file.
        native = self.native_home(effective["environment"])
        names = ["config.toml", "auth.json"]
        profile = effective["native_profile"]
        if profile:
            from .errors import ConfigurationError
            if Path(profile).name != profile or profile in {".", ".."} or "\\" in profile:
                raise ConfigurationError("Native profile must be a single profile name")
            names.append(profile + ".config.toml")
        from .errors import PolicyViolation
        from .safe_files import directory_fd, regular_exists
        try:
            with directory_fd(native) as parent:
                selected = []
                for name in names:
                    if regular_exists(parent, name):
                        if os.stat(name, dir_fd=parent, follow_symlinks=False).st_nlink != 1:
                            raise ValueError("Selected native input has another hard link")
                        selected.append(native / name)
                return tuple(selected)
        except FileNotFoundError:
            return ()
        except (OSError, ValueError) as error:
            raise PolicyViolation("Selected native inputs must be unlinked regular files") from error

    def encode_prompt(self, prompt):
        return prompt.encode()

    def policy_layer(self, native, policy, tool_environment):
        """Compile a private invocation layer; this is not a capability receipt.

        The caller must keep this credential-bearing configuration private,
        preserve its original identity, and verify native resolution before use.
        Unsupported inherited permission schemes fail rather than being erased.
        """
        import copy

        from .errors import PolicyViolation
        from .util import digest
        if (policy.kind != 'codex' or digest(native) != policy.constraints_hash
                or digest(tool_environment) != policy.tool_environment_hash):
            raise PolicyViolation('Codex policy compiler inputs do not match the frozen invocation')
        known = {'model', 'model_provider', 'model_providers', 'model_reasoning_effort', 'service_tier',
                 'approval_policy', 'sandbox_mode', 'features', 'mcp_servers', 'default_permissions',
                 'permissions', 'sandbox_workspace_write', 'sandbox_read_only', 'profiles', 'hooks', 'executors'}
        if set(native) - known:
            raise PolicyViolation('Codex native configuration contains unclassified capability inputs')
        if (native.get('default_permissions') or native.get('permissions')
                or native.get('sandbox_workspace_write') or native.get('sandbox_read_only')
                or native.get('profiles') or native.get('hooks') or native.get('executors')):
            raise PolicyViolation('Codex inherited constraints require explicit intersection before author admission')
        mode = native.get('sandbox_mode', 'read-only')
        if mode not in {'read-only', 'workspace-write'} or policy.role == 'author' and mode != 'workspace-write':
            raise PolicyViolation('Codex selected sandbox constraints do not admit this role')
        if native.get('approval_policy', 'on-request') not in {'on-request', 'never'}:
            raise PolicyViolation('Codex selected approval constraints require an explicit supported intersection')
        # Native Linux root reconstruction needs its minimal loader aliases.
        # This layer is valid only inside provider_command's empty-root view;
        # :minimal can see only the explicitly projected runtime there.
        filesystem = {':minimal': 'read'}
        source_roots = []
        for row in policy.mounts:
            filesystem[row.target] = ('deny' if row.purpose in {'native_private', 'native_settings', 'output'}
                                      else row.permission)
            if row.purpose == 'source':
                source_roots.append(row.target)
                for name in ('.git', '.aws'):
                    filesystem[str(Path(row.target) / name)] = 'read'
                for name in ('.codex', '.agents'):
                    filesystem[str(Path(row.target) / name)] = row.permission
        for link, destination in policy.runtime_links.items():
            filesystem[link] = 'read'
        # The outer projection supplies the complete visible runtime; do not add
        # :root or implicit host-read coverage to the native tool profile.
        result = copy.deepcopy(native)
        result.pop('sandbox_mode', None)
        result['default_permissions'] = 'aa2-invocation'
        # Freeze the native temporary scaffold as well as mounted inputs. This
        # inherited read view is limited to provider_command's empty outer root;
        # private CLI inputs remain explicit deny entries below that root.
        result['permissions'] = {'aa2-invocation': {'extends': ':read-only',
            'filesystem': filesystem, 'network': {'enabled': False}}}
        result['approval_policy'] = 'never' if policy.role == 'author' else native.get('approval_policy', 'on-request')
        if len(source_roots) != 1:
            raise PolicyViolation('Codex invocation policy requires one exact candidate cwd')
        result['projects'] = {source_roots[0]: {'trust_level': 'untrusted'}}
        result['shell_environment_policy'] = {'inherit': 'none', 'set': dict(tool_environment),
            'experimental_use_profile': False, 'ignore_default_excludes': False}
        result['web_search'] = 'disabled'
        disabled = ('apps', 'browser_use', 'browser_use_external', 'browser_use_full_cdp_access',
            'browser_annotation_api', 'computer_use', 'in_app_browser', 'in_app_local_automation',
            'hooks', 'multi_agent', 'multi_agent_v2', 'plugins', 'remote_plugin', 'plugin_sharing',
            'plugin_discovery_prefetch', 'skill_mcp_dependency_install', 'shell_snapshot',
            'code_mode', 'code_mode_host', 'daemon_auto_start', 'image_generation', 'skill_search', 'tool_suggest')
        features = native.get('features', {})
        if (not isinstance(features, dict) or set(features) - set(disabled)
                or any(type(value) is not bool for value in features.values())):
            raise PolicyViolation('Codex native feature configuration requires explicit capability classification')
        if features.get('plugins') is not False:
            raise PolicyViolation('Codex enabled or unknown plugin state remains unqualified; existing plugins and skills must not be disabled for admission')
        # False must already be an input of this selected shape. Native effective
        # resolution still needs independent proof; this compiler cannot create it.
        result['features'] = {**features, **dict.fromkeys((name for name in disabled if name != 'plugins'), False)}
        # This narrows host discovery only. Observed repo skills can still be
        # discovered, so dynamic_configuration remains an independent failed/
        # unknown capability until the native runtime boundary is demonstrated.
        if policy.version == 1:
            result['features']['skip_host_skill_discovery'] = True
        for entry in result.get('mcp_servers', {}).values():
            entry['enabled'] = False
        return result

    def argv(self, effective, workspace, schema, output, prompt, previous, images, context_files=(), *, access=None):
        writable = access is not None and access.mode == "candidate_write"
        if writable:
            self.require_candidate_capability(effective)
        return self._argv(effective, workspace, schema, output, previous, images,
                          sandbox_mode="workspace-write" if writable else "read-only")

    def ordinary_argv(self, effective, workspace, schema, output, images):
        """The outer role binds writes without replacing any saved native policy."""
        return self._argv(effective, workspace, schema, output, None, images, sandbox_mode=None)

    def _argv(self, effective, workspace, schema, output, previous, images, *, sandbox_mode):
        args = [effective["binary"], "exec"]
        if effective["native_profile"]:
            args += ["-p", effective["native_profile"]]
        else:
            if effective["model"]:
                args += ["--model" if sandbox_mode is None else "-m", effective["model"]]
            if effective["effort"]:
                args += ["-c", f"model_reasoning_effort={effective['effort']}"]
        if sandbox_mode is not None:
            args += ["-s", sandbox_mode]
        args += ["-C", str(workspace)]
        for asset in images:
            args += ["-i", str(asset)]
        args += effective["args"] + ["--json", "--output-schema", str(schema), "-o", str(output)]
        if previous:
            args += ["resume", previous]
        return args + ["-"]

    def require_candidate_capability(self, effective):
        """Do not override an explicitly stricter selected native sandbox policy."""
        import tomllib

        from .errors import PolicyViolation
        for path in self.input_files(effective):
            if path.suffix != ".toml":
                continue
            try:
                body = tomllib.loads(native_input_bytes(path).decode())
            except (ValueError, UnicodeError):
                raise PolicyViolation("Selected native candidate policy cannot be inspected") from None
            policies = [body]
            profile = effective.get("native_profile")
            if profile:
                policies.append(body.get("profiles", {}).get(profile, {}))
            if any(policy.get("sandbox_mode") == "read-only" for policy in policies):
                raise PolicyViolation("Selected native policy forbids candidate writes; explicit configuration required")
        if any(arg in {"-s", "--sandbox", "--full-auto", "--dangerously-bypass-approvals-and-sandbox"}
               or "sandbox_mode" in arg or arg.startswith("--sandbox=") for arg in effective["args"]):
            raise PolicyViolation("Native args conflict with the explicit candidate access contract")


class AntigravityTransport:
    stdin_prompt = True
    auth_patterns = ("*.json", "antigravity-cli/settings.json", "antigravity-cli/antigravity-oauth-token", "config/*.json")
    max_prompt_characters = None

    def native_home(self, environment):
        return Path("~/.gemini").expanduser()

    def input_files(self, effective):
        # Versioned print-transport input selection. Extra JSON files do not
        # become credentials, settings or enabled tools merely by appearing.
        # Settings and MCP constraints are retained for policy intersection;
        # selecting them does not authorize loading their tools.
        from .errors import PolicyViolation
        from .safe_files import directory_fd, regular_exists
        native = self.native_home(effective['environment'])
        selected = []
        for name in ('settings.json', 'antigravity-cli/settings.json',
                     'antigravity-cli/antigravity-oauth-token', 'config/mcp_config.json'):
            path = native / name
            try:
                with directory_fd(path.parent) as parent:
                    if regular_exists(parent, path.name):
                        if os.stat(path.name, dir_fd=parent, follow_symlinks=False).st_nlink != 1:
                            raise ValueError('Selected native input has another hard link')
                        selected.append(path)
            except FileNotFoundError:
                continue
            except (OSError, ValueError) as error:
                raise PolicyViolation('Selected native inputs must be unlinked regular files') from error
        return tuple(selected)

    def encode_prompt(self, prompt):
        return (json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n").encode()

    def policy_settings(self, native, policy, *, sandboxed_reviewer=False):
        """Prepare only a per-invocation settings layer, pending native proof."""
        import copy

        from .errors import PolicyViolation
        from .util import digest
        if policy.kind != 'antigravity' or digest(native) != policy.constraints_hash:
            raise PolicyViolation('Antigravity settings do not match the frozen native input')
        known = {'model', 'effort', 'toolPermission', 'agentMode', 'permissions', 'enableTerminalSandbox',
                 'allowNonWorkspaceAccess', 'disableSlashCommands', 'useG1Credits', 'colorScheme',
                 'altScreenMode', 'notifications', 'showTips', 'showFeedbackSurvey', 'editorMode'}
        if set(native) - known:
            raise PolicyViolation('Antigravity native settings contain unclassified capability inputs')
        if native.get('toolPermission') == 'strict' or native.get('agentMode') not in {None, '', 'default'}:
            raise PolicyViolation('Antigravity selected mode requires an explicit supported intersection')
        old = native.get('permissions', {})
        if (not isinstance(old, dict) or set(old) - {'allow', 'ask', 'deny'}
                or any(not isinstance(rows, list) or any(not isinstance(row, str) for row in rows)
                       for rows in old.values())):
            raise PolicyViolation('Antigravity native permission constraints are not understood')
        allow, deny = [], list(old.get('deny', []))
        if sandboxed_reviewer:
            from .agy_keyring import MARKERS

            protected = [row for row in policy.mounts if row.purpose == 'source' or row.purpose.startswith('skill_')]
            if (policy.version != 2 or policy.role != 'read_only' or not policy.skill_projection
                    or not MARKERS <= policy.native_identity.keys()
                    or sum(row.purpose == 'source' for row in protected) != 1
                    or any(row.permission != 'read' for row in protected)):
                raise PolicyViolation('Antigravity sandboxed reviewer requires its exact read-only source and skill projection')
            if native.get('toolPermission') not in (None, 'proceed-in-sandbox'):
                raise PolicyViolation('Antigravity sandboxed reviewer cannot override an inherited terminal permission')
        if (policy.version == 2 and any(row.purpose == 'skill_source' for row in policy.mounts)
                and (old.get('deny') or old.get('ask'))):
            raise PolicyViolation('Antigravity skill aliases require proven native deny/ask intersection')
        # unsandboxed rules are account-dependent and are not an independent
        # escape barrier. No command allow rule is emitted; native sandbox/ask
        # behavior must still be proven for the selected account before dispatch.
        deny += ['mcp(*)', 'read_url(*)', 'execute_url(*)']
        for row in policy.mounts:
            path = row.target
            if any(c in path for c in '()*\n\r\x00'):
                raise PolicyViolation('Antigravity permission path cannot be represented exactly')
            if row.purpose in {'native_private', 'native_settings', 'output'}:
                deny.append('read_file(' + path + ')')
            else:
                allow.append('read_file(' + path + ')')
                if row.permission == 'write':
                    allow.append('write_file(' + path + ')')
                else:
                    deny.append('write_file(' + path + ')')
        result = copy.deepcopy(native)
        # The verified ordinary reviewer may run only sandbox-contained commands.
        # Its source/skills are still kernel read-only; never auto-approve outside commands.
        permission = 'proceed-in-sandbox' if policy.role == 'author' or sandboxed_reviewer else 'request-review'
        result.update(agentMode='', enableTerminalSandbox=True, allowNonWorkspaceAccess=False,
            disableSlashCommands=True, toolPermission=permission,
            permissions={'allow': sorted(set(allow)), 'ask': list(old.get('ask', [])), 'deny': sorted(set(deny))})
        return result

    def policy_arguments(self, effective, native, policy, *, sandboxed_reviewer=False):
        """Preserve public billing selection in one canonical private settings argument."""
        from .config import validate_extra_args
        from .errors import PolicyViolation
        validate_extra_args(effective['args'], kind='antigravity')
        args, billing = [], None
        index = 0
        while index < len(effective['args']):
            arg = effective['args'][index]
            if arg.split('=', 1)[0] == '--settings':
                if '=' in arg:
                    raw = arg.split('=', 1)[1]
                else:
                    index += 1
                    raw = effective['args'][index]
                billing = json.loads(raw)['useG1Credits']
            else:
                args.append(arg)
            index += 1
        settings = self.policy_settings(native, policy, sandboxed_reviewer=sandboxed_reviewer)
        if 'useG1Credits' in settings and type(settings['useG1Credits']) is not bool:
            raise PolicyViolation('Antigravity native billing setting is not a strict boolean')
        if billing is not None:
            settings['useG1Credits'] = billing
        return [*args, '--sandbox', '--disable-slash-commands', '--settings',
                json.dumps(settings, sort_keys=True, separators=(',', ':'))]

    def argv(self, effective, workspace, schema, output, prompt, previous, images, context_files=(), *, access=None):
        args = [effective["binary"], "--input-format", "stream-json", "--output-format", "stream-json", "--json-schema", str(schema), "--print-timeout", "0"]
        for directory in sorted({str(p.parent) for p in [*images, *context_files]}):
            args += ["--add-dir", directory]
        if effective["model"]:
            args += ["--model", effective["model"]]
        if effective["effort"]:
            args += ["--effort", effective["effort"]]
        if previous:
            args += ["--conversation", previous]
        return args + effective["args"]


    def ordinary_argv(self, effective, workspace, schema, prompt, images, context_files):
        args = self.argv(effective, workspace, schema, None, prompt, None, images, context_files)
        return [*args, "--sandbox"]


BUILTIN_TRANSPORTS: dict[str, CLITransport] = {"codex": CodexTransport(), "antigravity": AntigravityTransport()}
