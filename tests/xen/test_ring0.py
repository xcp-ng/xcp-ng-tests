import pytest

import logging
import secrets
import time

from lib.common import InterruptShield
from lib.host import Host
from lib.vm import VM

from typing import Generator

# Requirements:
# From --hosts parameter:
# - host: XCP-ng host >= 8.2, reboots after test
# From --vm parameter:
# - A VM to import
# Only XST tests with pass/fail results, and that don't crash the host were included.


@pytest.fixture(scope="package")
def host_with_ring0_tests(
    host_with_saved_yum_state: Host,
) -> Generator[Host, None, None]:
    host = host_with_saved_yum_state
    host.yum_install(["test-ring0"])
    yield host
    # clean up the loaded test modules and test states at the end
    host.reboot(verify=True)


@pytest.fixture
def host_without_livepatch_loaded(host: Host) -> Host:
    if host.ssh_with_result("lsmod | grep -wq livepatch_tester").returncode == 0:
        pytest.fail("livepatch_tester already loaded, host needs reboot")
    return host


def do_execute_xst(host: Host, modname: str, interrupt_shield: InterruptShield, testname: str | None = None) -> None:
    if testname is None:
        testname = modname
    with interrupt_shield() as defer:
        host.ssh(f"modprobe xst_{modname}")
        defer(lambda: host.ssh(f"modprobe -r xst_{modname}", check=False))
    host.ssh(f"echo 1 > /sys/kernel/debug/xst/{testname}/run")
    host.ssh(f"grep -q 'status: pass' /sys/kernel/debug/xst/{testname}/results")


@pytest.mark.reboot  # host_with_ring0_tests
@pytest.mark.usefixtures("host_with_ring0_tests")
class TestRing0Tests:
    def test_privcmd_restrict(self, host: Host) -> None:
        host.ssh("/usr/bin/privcmd-restrict_test")

    @pytest.mark.xfail_on_xcpng_9_0("TBD /sys/kernel/debug/xst/ is missing")
    def test_xst_alloc_balloon(self, host: Host, interrupt_shield: InterruptShield) -> None:
        do_execute_xst(host, "alloc_balloon", interrupt_shield)

    @pytest.mark.xfail_on_xcpng_9_0("TBD /sys/kernel/debug/xst/ is missing")
    def test_xst_big_module(self, host: Host, interrupt_shield: InterruptShield) -> None:
        do_execute_xst(host, "big_module", interrupt_shield)

    @pytest.mark.skip("may hang system with fifo evtchn")
    def test_xst_evtchn_latency(self, host: Host, interrupt_shield: InterruptShield) -> None:
        do_execute_xst(host, "evtchn_latency", interrupt_shield, testname="evtchn_lat")

    @pytest.mark.skip("only makes sense for 2l evtchn")
    def test_xst_evtchn_limit(self, host: Host, interrupt_shield: InterruptShield) -> None:
        do_execute_xst(host, "evtchn_limit", interrupt_shield)

    @pytest.mark.xfail_on_xcpng_9_0("TBD /sys/kernel/debug/xst/ is missing")
    def test_xst_evtchn_stress(self, host: Host, interrupt_shield: InterruptShield) -> None:
        do_execute_xst(host, "evtchn_stress", interrupt_shield)

    @pytest.mark.skip("leaks event channels infinitely")
    def test_xst_evtchn_unbind(self, host: Host, interrupt_shield: InterruptShield) -> None:
        do_execute_xst(host, "evtchn_unbind", interrupt_shield)

    @pytest.mark.xfail_on_xcpng_9_0("TBD test-ring0 modules are built for another kernel version")
    def test_xst_get_user_pages(self, host: Host, interrupt_shield: InterruptShield) -> None:
        with interrupt_shield() as defer:
            host.ssh("modprobe xst_get_user_pages")
            defer(lambda: host.ssh("modprobe -r xst_get_user_pages", check=False))
        host.ssh("/usr/bin/gup_test")

    @pytest.mark.xfail_on_xcpng_9_0("TBD /sys/kernel/debug/xst/ is missing")
    def test_xst_grant_copy_perf(self, host: Host, interrupt_shield: InterruptShield) -> None:
        do_execute_xst(host, "grant_copy_perf", interrupt_shield, testname="gntcpy_perf")

    @pytest.mark.xfail_on_xcpng_9_0("TBD /sys/kernel/debug/xst/ is missing")
    @pytest.mark.small_vm
    def test_xst_ioemu_msi(self, host: Host, running_unix_vm: VM, interrupt_shield: InterruptShield) -> None:
        # TODO: validate MSI reception in guest
        vm = running_unix_vm
        domid = vm.param_get("dom-id")
        with interrupt_shield() as defer:
            host.ssh("modprobe xst_ioemu_msi")
            defer(lambda: host.ssh("modprobe -r xst_ioemu_msi", check=False))
        host.ssh(f"echo {domid} > /sys/kernel/debug/xst/ioemu_msi/domid")
        host.ssh("echo 1 > /sys/kernel/debug/xst/ioemu_msi/data")
        host.ssh("echo 1 > /sys/kernel/debug/xst/ioemu_msi/run")
        host.ssh("grep -q 'status: pass' /sys/kernel/debug/xst/ioemu_msi/results")

    @pytest.mark.xfail_on_xcpng_9_0("TBD test-ring0 modules are built for another kernel version")
    @pytest.mark.usefixtures("host_at_least_8_3")
    def test_xst_livepatch(self, host_without_livepatch_loaded: Host, interrupt_shield: InterruptShield) -> None:
        """
        This test loads a `livepatch_testee` module, and triggers the test
        function `test_function_default` by writing to
        `/proc/livepatch_testee/cmd`. This function is then updated by loading
        `livepatch_tester` and retested. Distinguish between unpatched and
        patched functions using printk output, delimited by a random marker.

        Strangely enough, the patch in `livepatch_tester` causes the patched
        `test_function_crash` to crash the host (instead of the other way
        around). So don't test that.
        """
        host = host_without_livepatch_loaded
        with interrupt_shield() as defer:
            host.ssh("modprobe livepatch_testee")
            defer(lambda: host.ssh("modprobe -r livepatch_testee", check=False))

        marker = secrets.token_hex()
        logging.debug(f"using pre-patch marker {marker}")
        host.ssh(f"echo {marker} > /dev/kmsg")
        host.ssh("echo 1 > /proc/livepatch_testee/cmd")
        host.ssh(f"dmesg | grep -A 9999 {marker} | grep -q test_function_default_old")

        host.ssh("modprobe livepatch_tester")

        marker = secrets.token_hex()
        logging.debug(f"using post-patch marker {marker}")
        host.ssh(f"echo {marker} > /dev/kmsg")
        host.ssh("echo 1 > /proc/livepatch_testee/cmd")
        host.ssh(f"dmesg | grep -A 9999 {marker} | grep -q test_function_default_new")

    def test_xst_memory_leak(self, host: Host, interrupt_shield: InterruptShield) -> None:
        if not host.file_exists("/sys/kernel/debug/kmemleak"):
            pytest.skip("CONFIG_DEBUG_KMEMLEAK is not set")

        with interrupt_shield() as defer:
            host.ssh("modprobe xst_memory_leak")
            defer(lambda: host.ssh("modprobe -r xst_memory_leak", check=False))

        host.ssh("echo clear > /sys/kernel/debug/kmemleak")
        host.ssh("echo 1 > /sys/kernel/debug/xst/memleak/run")
        host.ssh("modprobe -r xst_memory_leak")
        host.ssh("echo scan > /sys/kernel/debug/kmemleak")
        # scan twice with a delay inbetween, otherwise the leak may not show up
        time.sleep(5)
        host.ssh("echo scan > /sys/kernel/debug/kmemleak")
        host.ssh("grep -q unreferenced /sys/kernel/debug/kmemleak")

    @pytest.mark.xfail_on_xcpng_9_0("TBD /sys/kernel/debug/xst/ is missing")
    def test_xst_pte_set_clear_flags(self, host: Host, interrupt_shield: InterruptShield) -> None:
        do_execute_xst(host, "pte_set_clear_flags", interrupt_shield)

    @pytest.mark.xfail_on_xcpng_9_0("TBD /sys/kernel/debug/xst/ is missing")
    def test_xst_ptwr_xchg(self, host: Host, interrupt_shield: InterruptShield) -> None:
        do_execute_xst(host, "ptwr_xchg", interrupt_shield)

    @pytest.mark.xfail_on_xcpng_9_0("TBD /sys/kernel/debug/xst/ is missing")
    def test_xst_set_memory_uc(self, host: Host, interrupt_shield: InterruptShield) -> None:
        do_execute_xst(host, "set_memory_uc", interrupt_shield)

    @pytest.mark.skip("crashes the host, disabled by default")
    def test_xst_soft_lockup(self, host: Host, interrupt_shield: InterruptShield) -> None:
        do_execute_xst(host, "soft_lockup", interrupt_shield)
