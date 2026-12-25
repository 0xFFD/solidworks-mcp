"""Keeps unit tests away from SolidWorks. They must pass where it is not installed (CI runs them on hosted runners); on a
machine that has it, a test that connects would drive the session that is open there, or start one, and pass.

conftest.py is not read for a test file that lies elsewhere and takes something from here, so every unit test module
imports this one: from then on no test connects, except those that conftest.py lets through. What runs without pytest may."""

import os

import pytest

from solidworks_mcp import com

live = False  # whether the running test may connect
Refused = pytest.fail.Exception  # no Exception, so that a test fails also when the code under test puts up with errors
_connect = com.SolidWorks._connect


def _guarded(self) -> None:
    if not live and {"PYTEST_VERSION", "PYTEST_CURRENT_TEST"} & os.environ.keys():
        raise Refused("A unit test tried to connect to SolidWorks; unit tests must run without it.")
    _connect(self)


com.SolidWorks._connect = _guarded
