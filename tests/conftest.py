"""Shared test setup."""

import pytest

from solidworks_mcp import com
from solidworks_mcp.errors import SwError


@pytest.fixture(autouse=True)
def no_solidworks_in_unit_tests(request, monkeypatch):
    """Unit tests must pass where SolidWorks is not installed (CI runs them on hosted runners). On a machine that
    has it, a unit test that connects would start SolidWorks and pass, so the connection is refused: the test then
    fails here as it does there. Integration tests drive SolidWorks from the server process and are left alone."""
    if request.node.get_closest_marker("integration"):
        yield
        return

    def refuse(self):
        raise SwError("A unit test tried to connect to SolidWorks; unit tests must run without it.")

    monkeypatch.setattr(com.SolidWorks, "_connect", refuse)
    yield
    monkeypatch.undo()
    # a method patched on the instance comes back as an attribute of the instance, which would hide a later patch of the class
    for name in [n for n in vars(com.SW) if hasattr(com.SolidWorks, n)]:
        delattr(com.SW, name)
