import pytest

import logging
import re
import shlex

from lib.common import wait_for
from lib.host import Host

# Requirements:
# - an XCP-ng host (--hosts) >= 8.2

# Units of the storage manager, which logs to /var/log/SMlog rather than to the journal
SM_UNIT = re.compile(r"(SMGC@.+|sr_health_check)\.service")
# Print the lines of a file from the first to the last line containing tag
SPAN_OF_TAG = ("NR == FNR { if (index($0, tag)) { if (!first) first = FNR; last = FNR } next } "
               "FNR >= first && FNR <= last")

def test_failed_units(host: Host) -> None:
    failed_services = host.ssh('systemctl --state=failed --full --all --no-pager --no-legend')
    if failed_services:
        # Log why the units failed, as the host may not outlive the test
        units = [line.lstrip("● ").split()[0] for line in failed_services.splitlines()]
        host.ssh(f"systemctl status --full --no-pager --lines=50 {shlex.join(units)}", check=False)
        for unit in filter(SM_UNIT.fullmatch, units):
            pid = host.ssh(f"systemctl show --property=ExecMainPID {shlex.quote(unit)}").removeprefix("ExecMainPID=")
            if pid != "0":
                # SMlog tags each line with the PID of its process: log the lines of the last run of the unit, from
                # its first to its last line, to include the processes it forked, such as the coalesce of the GC
                host.ssh(f"awk -v tag={shlex.quote(f'[{pid}]')} {shlex.quote(SPAN_OF_TAG)} "
                         "/var/log/SMlog /var/log/SMlog | tail -n 300", check=False)
        pytest.fail(failed_services)

white_list_issues = [
    "Cannot add dependency job for unit getty@tty1.service, ignoring: Unit is masked.",
    "Cannot add dependency job for unit display-manager.service, ignoring: Unit not found.",
    "Cannot add dependency job for unit qemuback.service, ignoring: Unit not found.",
    "Cannot add dependency job for unit sr_health_check.timer, ignoring: Unit not found.",
]

def test_verify_default_target(host: Host) -> None:
    def analyse_default_target() -> bool:
        # systemd-analyze is sometimes reporting "Out of memory.". These two command are there
        # to help understand what is using memory when it happens.
        # TODO: remove this line once the issue is fixed
        host.ssh('ps -eo pid,ppid,%mem,rss,args ww --sort=-rss | head -n 11')
        host.ssh('free')

        analyse = host.ssh('systemd-analyze verify default.target')
        polkit_msg = "Cannot add dependency job for unit polkit.service, ignoring: Unit not found."
        out_of_memory = False
        err = False
        for line in analyse.splitlines():
            if line == polkit_msg:
                pytest.xfail(f"drbd-reactor package must be fixed to remove dep to polkit: {polkit_msg}")
            if line == "Out of memory.":
                out_of_memory = True
                logging.warning(f"{line}")
                continue
            if line not in white_list_issues:
                logging.error(f"{line}")
                err = True
        assert not err
        return not out_of_memory

    wait_for(analyse_default_target, "Wait for systemd-analyze verify default.target to be clean")
