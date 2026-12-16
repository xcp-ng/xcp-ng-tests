from __future__ import annotations

import pytest

import sys
from pathlib import Path

# lib.pdb_xfail relies on the internals of pytest's debugging plugin: these tests check that it still works
pytest_plugins = ["pytester"]

REPO_ROOT = Path(__file__).parents[2]

TESTS = """
import pytest

@pytest.fixture
def broken():
    raise RuntimeError("broken fixture")

def test_fails():
    assert False

def test_setup_fails(broken):
    pass
"""

def run(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, commands: str, *args: str) -> pytest.RunResult:
    monkeypatch.setenv("PYTHONPATH", str(REPO_ROOT))
    pytester.makepyfile(TESTS)
    # -v shows the result of each test as it ends
    return pytester.run(sys.executable, "-m", "pytest", "-p", "lib.pdb_xfail", "--pdb", "-rx", "-v",
                        "-p", "no:cacheprovider", *args, stdin=commands.encode())

def test_xfail_command(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
    result = run(pytester, monkeypatch, "xfail server down\nxfail\n")
    result.assert_outcomes(xfailed=2)
    assert result.ret == pytest.ExitCode.OK
    assert result.stdout.str().count("entering PDB") == 2
    result.stdout.fnmatch_lines(["*XFAIL (marked as xfail in the debugger: server down)*"])
    result.stdout.fnmatch_lines([
        "XFAIL *::test_fails - marked as xfail in the debugger: server down",
        "XFAIL at setup of *::test_setup_fails - marked as xfail in the debugger: no reason given",
    ])

def test_continue(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
    result = run(pytester, monkeypatch, "continue\ncontinue\n")
    result.assert_outcomes(failed=1, errors=1)
    assert result.ret == pytest.ExitCode.TESTS_FAILED
    # The debugger opens once per failure
    assert result.stdout.str().count("entering PDB") == 2
    result.stdout.fnmatch_lines(["*FAILED*", "*ERROR*"])

def test_quit(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
    result = run(pytester, monkeypatch, "quit\n", "--junitxml=junit.xml")
    assert result.ret == pytest.ExitCode.INTERRUPTED
    # The failure is reported before the session ends
    result.stdout.fnmatch_lines(["*FAILED*", "*Quitting debugger*"])
    junit = (pytester.path / "junit.xml").read_text()
    assert 'tests="1"' in junit and 'failures="1"' in junit
