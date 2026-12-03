"""Repository-only pytest lifecycle; never imported by the application."""

import pytest

pytest.register_assert_rewrite("pytest_support")

from pytest_support import tmp_path, tmp_path_factory, tmpdir_factory  # noqa: E402, F401

pytest_plugins = ["pytest_support"]


@pytest.fixture(autouse=True)
def isolate_hermes_binding(monkeypatch):
    # Keep synthetic CLI runs and their children off the user's real Weixin account.
    monkeypatch.setenv("AA2_HERMES_HOST_FILE", "/dev/null")
