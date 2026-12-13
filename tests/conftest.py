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
        return

    def refuse(self):
        raise SwError("A unit test tried to connect to SolidWorks; unit tests must run without it.")

    monkeypatch.setattr(com.SolidWorks, "_connect", refuse)
