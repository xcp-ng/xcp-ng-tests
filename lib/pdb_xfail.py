"""
Mark a failed test as xfail from the debugger opened by --pdb.

A test may fail for a reason out of our control, like an external server that doesn't answer. With --pdb, the
debugger then waits for a decision, but `continue` still counts the failure: pytest exits with an error, and a CI
pipeline stops. With this plugin, the `xfail` command of the debugger marks the failure as expected, like the xfail
marker does, and continues:

    (Pdb) xfail ftp.example.com doesn't answer

The test is then reported as XFAIL with this reason, and it doesn't count as a failure. This applies to the failures
of the setup and of the test itself. The failures of the teardown stay errors, as with the xfail marker.

pytest opens the debugger after it has counted the failure. With --pdb, this plugin opens it before, from
pytest_runtest_logreport, and replaces pytest's own handler so that the debugger doesn't open twice. This relies on
the internals of pytest's debugging plugin.
"""

from __future__ import annotations

import pytest

from pdb import Pdb

from _pytest.capture import CaptureManager
from _pytest.debugging import PdbInvoke
from _pytest.nodes import Node
from _pytest.outcomes import Exit
from _pytest.reports import BaseReport
from _pytest.runner import check_interactive_exception

from typing import Any, Generator

class PdbXfailInvoke(PdbInvoke):

    def __init__(self) -> None:
        # The item and call info of the last report made, which pytest_runtest_logreport needs
        self.item: pytest.Item | None = None
        self.call: pytest.CallInfo[Any] | None = None
        # The reason given to the xfail command while the debugger is open on a failure, None otherwise
        self.reason: str | None = None
        self.debugging = False

    def pytest_exception_interact(self, node: Node, call: pytest.CallInfo[Any], report: BaseReport) -> None:
        # The debugger was already opened from pytest_runtest_logreport
        if getattr(report, "_pdbshown", False):
            return
        super().pytest_exception_interact(node, call, report)

    def pytest_enter_pdb(self, pdb: Pdb) -> None:
        def do_xfail(arg: str) -> int | None:
            """xfail [reason]
            Mark the failed test as xfail with this reason, and continue.
            """
            if not self.debugging:
                print("*** xfail is only available in the debugger opened on a test failure")
                return None
            self.reason = arg.strip() or "no reason given"
            return pdb.do_continue("")
        # cmd.Cmd looks the commands up with getattr(), so an attribute of the instance is enough
        setattr(pdb, "do_xfail", do_xfail)

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_makereport(self, item: pytest.Item,
                                  call: pytest.CallInfo[Any]) -> Generator[None, pytest.TestReport, pytest.TestReport]:
        self.item, self.call = item, call
        return (yield)

    # A wrapper runs before all the implementations, including the one of the session, which counts the failures
    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_logreport(self, report: pytest.TestReport) -> Generator[None, None, None]:
        item, call = self.item, self.call
        self.item = self.call = None
        exit_exception: Exit | None = None
        if (item is not None and call is not None and report.when in ("setup", "call")
                and check_interactive_exception(call, report)):
            self.debugging = True
            try:
                super().pytest_exception_interact(item, call, report)
            except Exit as e:
                # Quitting the debugger ends the session. Report the failure first, as pytest does.
                exit_exception = e
            finally:
                self.debugging = False
                # Leaving the debugger resumes the capture of the output. Suspend it again, as it was before the
                # debugger opened, so that the reporting hooks show the result of the test.
                capman = item.config.pluginmanager.getplugin("capturemanager")
                if isinstance(capman, CaptureManager):
                    capman.suspend_global_capture()
            if self.reason is not None:
                report.outcome = "skipped"  # shown as XFAIL
                report.wasxfail = f"marked as xfail in the debugger: {self.reason}"
                self.reason = None
        yield
        if exit_exception is not None:
            raise exit_exception

@pytest.hookimpl(trylast=True)
def pytest_configure(config: pytest.Config) -> None:
    # pytest's debugging plugin registers its handler in its own pytest_configure, when --pdb is given
    if config.pluginmanager.has_plugin("pdbinvoke"):
        config.pluginmanager.unregister(name="pdbinvoke")
        config.pluginmanager.register(PdbXfailInvoke(), "pdbinvoke")
