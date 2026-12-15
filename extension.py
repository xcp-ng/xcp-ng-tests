"""
Skeleton of an extension of xcp-ng-tests (see lib/extensions.py of xcp-ng-tests).

xcp-ng-tests loads this module when the directory of the extension is there: jobs.py reads its JOBS (and
BROKEN_TESTS), and the root conftest.py loads it as a pytest plugin, so its options exist whatever the paths
given to pytest.
"""

from __future__ import annotations

import pytest

from pathlib import Path

from lib.extensions import ROOT, JobData

# Directory of the extension in xcp-ng-tests, wherever it is
DIRECTORY = Path(__file__).resolve().parent.relative_to(ROOT).as_posix()

# Jobs added to jobs.py: they must only select tests of the extension
JOBS: dict[str, JobData] = {
    "skeleton": {
        "description": "runs the tests of the skeleton extension",
        "requirements": [
            "An XCP-ng host.",
        ],
        "nb_pools": 1,
        "params": {},
        "paths": [DIRECTORY],
    },
}

# Value of --skeleton-message, set by pytest_configure: read it as extension.message, not imported by name,
# which would keep the default.
message: str = "Hello from the skeleton extension"

def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--skeleton-message",
        default=message,
        help="Message that the test of the skeleton extension has the host echo.",
    )

def pytest_configure(config: pytest.Config) -> None:
    global message
    message = str(config.getoption("--skeleton-message"))
