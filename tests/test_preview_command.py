import pytest
from test_recovery_contracts import plan

from auto_agents_2.errors import ControllerContractError
from auto_agents_2.models import Command, PreviewSpec
from auto_agents_2.planning import validate_plan
from auto_agents_2.preview_command import preview_argv_template


@pytest.mark.parametrize(("args", "expected"), [
    (["--port", "4173"], ["--port", "{port}"]),
    (["--port=0", "--host", "127.0.0.1"], ["--port={port}", "--host", "127.0.0.1"]),
    (["--port={port}"], ["--port={port}"]),
    (["{port}", "--bind", "127.0.0.1"], ["{port}", "--bind", "127.0.0.1"]),
])
def test_compile_preview_argv_without_rewriting_the_approved_command(args, expected):
    argv = ["server", *args]
    assert preview_argv_template(argv) == ("server", *expected)
    assert argv == ["server", *args]


@pytest.mark.parametrize("args", [[], ["--port", "65536"], ["--port"], ["--port", "4000", "--port=4001"],
                                  ["--port", "--host", "127.0.0.1"], ["--port", "several"]])
def test_plan_rejects_preview_port_that_cannot_be_compiled(args):
    draft = plan()
    draft.preview = PreviewSpec(command=Command(argv=["server", *args]))
    requirements = {value for task in draft.tasks for value in task.requirement_ids}
    with pytest.raises(ControllerContractError, match="预览命令需要"):
        validate_plan(draft, requirements)
