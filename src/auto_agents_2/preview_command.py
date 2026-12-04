"""Compile approved preview commands for an AA2-owned loopback port."""
import re

from .errors import ControllerContractError


PORT = "{port}"


def preview_argv_template(argv):
    """Accept a dynamic placeholder or one explicit long-form numeric port."""
    if argv and PORT not in argv[0]:
        flags = [i for i, value in enumerate(argv[1:], 1) if value == "--port" or value.startswith("--port=")]
        if not flags and any(PORT in part for part in argv[1:]):
            return tuple(argv)
        if len(flags) == 1:
            index, = flags
            option, equals, value = argv[index].partition("=")
            if not equals and index + 1 < len(argv):
                value = argv[index + 1]
            if value == PORT:
                return tuple(argv)
            if re.fullmatch(r"[0-9]{1,5}", value) and int(value) <= 65535:
                template = list(argv)
                if equals:
                    template[index] = option + "=" + PORT
                else:
                    template[index + 1] = PORT
                return tuple(template)
    raise ControllerContractError("preview_port_registration")
