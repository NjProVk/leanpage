"""Make `leanpage` importable from a plain checkout, and keep its profiles in a private dir."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for entry in (ROOT / "src", ROOT / "tests"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

import pytest  # noqa: E402

import helpers  # noqa: E402,F401  (configures the temporary directory before any test runs)


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "child: starts a separate Python process (not for runs where pytest is PID 1)"
    )


@pytest.fixture(autouse=True)
def nothing_left_behind():
    """Every test must end with no engine, no worker thread and no profile directory."""
    yield
    helpers.assert_idle()


def pytest_sessionfinish(session, exitstatus):
    helpers.remove_temp()
