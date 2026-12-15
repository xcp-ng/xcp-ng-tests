"""
Extension of xcp-ng-tests for the blktap tests (see lib/extensions.py of xcp-ng-tests).

It adds the job of the blktap benchmarks and the --blktap option. The root conftest.py loads it as a pytest
plugin, jobs.py reads its JOBS.
"""

from __future__ import annotations

import pytest

from lib.extensions import JobData
from tests.storage.blktap.extension_options import BlktapOptions, blktap_options_help, parse_blktap_options

JOBS: dict[str, JobData] = {
    "blktap-benchmarks": {
        "description": "runs the fio, application and PTS benchmarks of images served by tapdisk",
        "requirements": [
            "An XCP-ng host with blktap and tapback, and 50 GiB free in --blktap bench-image-dir (10 GiB for "
            "all but the PTS benchmark).",
            "A Debian 12 VM with internet access (cloned with up to 8 vCPUs and 4 GiB of RAM).",
        ],
        "nb_pools": 1,
        "params": {
            "--vm": "single/debian_bios_vm",
        },
        "paths": ["tests/storage/blktap/test_fio_bench.py", "tests/storage/blktap/test_app_bench.py",
                  "tests/storage/blktap/test_pts_bench.py"],
    },
}

# Values of --blktap, set by pytest_configure: read them as extension.options, not imported by name.
options = BlktapOptions()

def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--blktap",
        action="append",
        default=[],
        metavar="KEY:VALUE",
        help="Option of the blktap tests, as KEY:VALUE (repeated, or separated by commas); "
             "the key of a list option is repeated. --blktap help describes them."
    )

def pytest_cmdline_main(config: pytest.Config) -> int | None:
    items = [item.strip() for argument in config.getoption('--blktap') or [] for item in argument.split(',')]
    if 'help' in items:
        print(blktap_options_help())
        return 0
    return None

def pytest_configure(config: pytest.Config) -> None:
    global options
    try:
        options = parse_blktap_options(config.getoption('--blktap') or [])
    except ValueError as e:
        raise pytest.UsageError(str(e)) from e
