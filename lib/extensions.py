"""
Optional extensions of xcp-ng-tests.

An extension is a directory of tests, often a git submodule, that may be absent: it is declared in EXTENSIONS,
and it is present when its directory holds an extension.py. That module may define:
- JOBS: jobs added to those of jobs.py, which select only tests of the extension;
- BROKEN_TESTS: tests added to the BROKEN_TESTS of jobs.py;
- pytest hooks (pytest_addoption, pytest_configure...): the root conftest.py loads it as a pytest plugin, so its
  options exist whatever the paths given to pytest.
An absent extension has no jobs, no options and no tests: jobs.py check skips it. The tests of a git submodule
holding an extension.py that EXTENSIONS doesn't declare (e.g. commented out) are not collected.
"""

from __future__ import annotations

import importlib
import re
from pathlib import Path

from typing import NotRequired, TypedDict

class JobData(TypedDict):
    description: str
    requirements: list[str]
    nb_pools: int
    params: dict[str, str]
    paths: list[str]
    markers: NotRequired[str]
    name_filter: NotRequired[str]

ROOT = Path(__file__).resolve().parent.parent

# Name of the extension: its directory, relative to the root of the repository.
EXTENSIONS: dict[str, str] = {
    # Template of an extension, see its README.md
    # "skeleton": "tests/skeleton",
    "blktap": "tests/storage/blktap",
}

def extension_module(name: str) -> str:
    return EXTENSIONS[name].replace("/", ".") + ".extension"

def is_present(name: str) -> bool:
    return (ROOT / EXTENSIONS[name] / "extension.py").is_file()

def present_extensions() -> list[str]:
    return [name for name in EXTENSIONS if is_present(name)]

def extension_jobs(name: str) -> dict[str, JobData]:
    return getattr(importlib.import_module(extension_module(name)), "JOBS", {})

def extension_broken_tests(name: str) -> list[str]:
    return getattr(importlib.import_module(extension_module(name)), "BROKEN_TESTS", [])

def undeclared_extension_dirs() -> list[str]:
    """Directories of the git submodules that hold an extension.py, but that EXTENSIONS doesn't declare."""
    gitmodules = ROOT / ".gitmodules"
    if not gitmodules.is_file():
        return []
    paths = re.findall(r"^\s*path\s*=\s*(\S+)\s*$", gitmodules.read_text(), re.MULTILINE)
    declared = set(EXTENSIONS.values())
    return [path for path in paths if path not in declared and (ROOT / path / "extension.py").is_file()]
