"""Shared test setup."""

import guard
import pytest

from solidworks_mcp import com


@pytest.fixture(autouse=True)
def no_solidworks_in_unit_tests(request, monkeypatch):
    """Integration tests drive SolidWorks, from the server process and some from here as well; guard.py stops all others."""
    if request.node.get_closest_marker("integration"):
        monkeypatch.setattr(guard, "live", True)
        yield
        return
    monkeypatch.setattr(com, "memory_left", lambda: None)  # what this computer has left is no matter of a unit test
    yield
    monkeypatch.undo()
    # a method patched on the instance comes back as an attribute of the instance, which would hide a later patch of the class
    for name in [n for n in vars(com.SW) if hasattr(com.SolidWorks, n)]:
        delattr(com.SW, name)
